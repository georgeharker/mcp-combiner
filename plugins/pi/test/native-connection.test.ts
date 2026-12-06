// NativeCombinerConnection retry/race semantics — the review's three regression cases
// (docs/reviews/2026-10-05-dev-native-mcp-review.md items 1–3), driven over pi-mcp's
// in-memory transport pair instead of HTTP:
//
//   1. a stale session (typed McpSessionExpiredError) retries ONCE and succeeds
//   2. a tool isError result containing "not found" must NOT retry (no destructive
//      re-run: the tool already executed server-side)
//   3. a reset() during an in-flight connect must not publish the laggard client
//
// HARNESS NOTE: InMemoryTransport.close() closes the server PEER too (the pair is
// one logical session), and a combiner bounce = a dead session — so the fake
// combiner mints a FRESH pair per connect (`FakeCombiner.attach()`), the same way
// the real server would accept a new HTTP session. Call counters live at the
// FakeCombiner level and therefore survive across re-connects.
import { describe, expect, it, vi } from "vitest"
import { McpSessionExpiredError, type JsonRpcMessage, type McpTransport } from "@earendil-works/pi-mcp"
import { createInMemoryTransportPair, InMemoryTransport } from "@earendil-works/pi-mcp/testing"
import { NativeCombinerConnection, type ResolvedConnection } from "../src/native/combiner-connection.js"
import type { LogFn } from "../src/client/types.js"

type RpcEnvelope = { id?: unknown; method?: string; params?: unknown }
type RpcResponse = { result?: unknown; error?: { code: number; message: string } }

class FakeCombiner {
    /** Every tools/call the fake server actually received (across re-connects). */
    received = new Set<string>()

    constructor(private respond: (method: string, params: unknown) => RpcResponse) {}

    /** Mint one connect's transport: a fresh pair with this fake server on it. */
    attach(): InMemoryTransport {
        const pair = createInMemoryTransportPair()
        const server = pair.server
        server.onMessage((raw) => this.handle(server, raw as RpcEnvelope))
        void server.start()
        return pair.client
    }

    private handle(server: InMemoryTransport, msg: RpcEnvelope): void {
        if (typeof msg.id !== "number" || typeof msg.method !== "string") return
        if (msg.method.endsWith("initialized")) return
        if (msg.method === "initialize") {
            // SAFETY: initialize response must be wrapped in a `result` field — a bare
            // envelope leaves the client's pending initialize unsettled forever.
            void server.send({
                jsonrpc: "2.0",
                id: msg.id,
                result: {
                    // Echo the client's requested protocol version (it is in the
                    // supported list).
                    protocolVersion: (msg.params as { protocolVersion?: string } | undefined)?.protocolVersion,
                    capabilities: {},
                    serverInfo: { name: "fake-combiner", version: "0" },
                },
            } as unknown as JsonRpcMessage)
            return
        }
        if (msg.method === "tools/call") {
            this.received.add(String((msg.params as { name?: string } | undefined)?.name))
        }
        const r = this.respond(msg.method, msg.params)
        void server.send(
            { jsonrpc: "2.0", id: msg.id, ...(r.error ? { error: r.error } : { result: r.result }) } as unknown as JsonRpcMessage,
        )
    }
}

/** Wraps one pair's client leg; optionally fails the FIRST send of a given method
 *  with a typed stale error — the HTTP-404-with-session-id simulation (the real
 *  McpSessionExpiredError is raised by StreamableHttpTransport, which the in-memory
 *  pair cannot stand in for). The one-shot flag is test-level so a RETRY's fresh
 *  transport delivers instead of failing forever. */
class ScriptedTransport implements McpTransport {
    constructor(
        private readonly clientLeg: InMemoryTransport,
        private readonly failNext?: (method: string) => boolean,
    ) {}

    start(): Promise<void> {
        return this.clientLeg.start()
    }
    send(message: JsonRpcMessage): Promise<void> {
        const method = (message as unknown as RpcEnvelope).method
        if (method && this.failNext?.(method)) {
            return Promise.reject(new McpSessionExpiredError())
        }
        return this.clientLeg.send(message)
    }
    close(): Promise<void> {
        return this.clientLeg.close()
    }
    onMessage(l: Parameters<InMemoryTransport["onMessage"]>[0]) {
        return this.clientLeg.onMessage(l)
    }
    onError(l: Parameters<InMemoryTransport["onError"]>[0]) {
        return this.clientLeg.onError(l)
    }
    onClose(l: Parameters<InMemoryTransport["onClose"]>[0]) {
        return this.clientLeg.onClose(l)
    }
}

const connInputs: ResolvedConnection = { baseUrl: "http://127.0.0.1:9741/mcp" }
const quietLog: LogFn = () => undefined

function makeConnection(
    server: FakeCombiner,
    wrap?: (leg: InMemoryTransport) => McpTransport,
): NativeCombinerConnection {
    return new NativeCombinerConnection(connInputs, quietLog, {
        transportFactory: () => (wrap ? wrap(server.attach()) : server.attach()),
    })
}

const toolResult = { content: [{ type: "text", text: "ok" }], isError: false }

describe("NativeCombinerConnection retry semantics (review regression cases)", () => {
    it("retries ONCE on a typed stale-session error and succeeds", async () => {
        const server = new FakeCombiner((method) => (method === "tools/call" ? { result: toolResult } : { result: {} }))
        let staleFires = 1 // ONE stale failure, test-wide
        const conn = makeConnection(server, (leg) => new ScriptedTransport(leg, (m) => m === "tools/call" && staleFires-- > 0))
        conn.bindUi({ hasUI: false })
        conn.setToken("tok-stale")
        const result = (await conn.callTool("mock_echo", { message: "hi" })) as { content: Array<{ text: string }> }
        expect(result.content[0]?.text).toBe("ok")
        // The first attempt died in the transport BEFORE reaching the server; the
        // retry delivered exactly once.
        expect(server.received.size).toBe(1)
        expect(conn.state).toBe("connected")
        await conn.reset("test end")
    })

    it("does NOT retry a tool isError result containing stale-ish text", async () => {
        const server = new FakeCombiner((method) =>
            method === "tools/call"
                ? {
                      result: {
                          content: [{ type: "text", text: "widget not found (session scoped)" }],
                          isError: true,
                      },
                  }
                : { result: {} },
        )
        const conn = makeConnection(server)
        conn.bindUi({ hasUI: false })
        conn.setToken("tok-err")
        await expect(conn.callTool("mock_widget", {})).rejects.toThrow(/combiner tool error \(mock_widget\): widget not found/)
        // The tool executed EXACTLY once — its error text must never look like
        // transport staleness (a re-run would repeat a destructive action).
        expect(server.received.size).toBe(1)
        await conn.reset("test end")
    })

    it("does not publish a client whose connect was superseded by a reset", async () => {
        let release!: () => void
        const released = new Promise<void>((r) => {
            release = r
        })
        const server = new FakeCombiner((method) => (method === "tools/call" ? { result: toolResult } : { result: {} }))
        let starts = 0
        const conn = makeConnection(server, (leg) => {
            const t = new ScriptedTransport(leg)
            const orig = t.start.bind(t)
            t.start = async () => {
                starts++
                if (starts === 1) await released // gate the FIRST connect mid-flight
                return orig()
            }
            return t
        })
        conn.setToken("tok-race-first")
        const pending = conn.ensureConnected()
        // Token change mid-connect → reset() bumps the generation.
        conn.setToken("tok-race-second")
        release()
        await expect(pending).rejects.toThrow(/superseded/)
        // The laggard client from the OLD token was never published.
        expect((conn as unknown as { client?: unknown }).client).toBeUndefined()
        // A fresh connect on the new token works.
        await conn.ensureConnected()
        expect(conn.state).toBe("connected")
        await conn.reset("test end")
    })
})
describe("NativeCombinerConnection timers", () => {
    it("leaves no connect-timeout timer behind after a successful connect", async () => {
        // The connect timeout used to be created but never stored, so `finally`
        // couldn't clear it: an 8s timer outlived every connect and held pi's
        // process open after shutdown.
        vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] })
        try {
            const server = new FakeCombiner(() => ({ result: {} }))
            const conn = makeConnection(server)
            conn.bindUi({ hasUI: false })
            conn.setToken("tok-timer")
            await conn.ensureConnected()
            expect(vi.getTimerCount()).toBe(0)
            await conn.reset("test end")
        } finally {
            vi.useRealTimers()
        }
    })
})

describe("NativeCombinerConnection resource listing (issue #23)", () => {
    it("concurrent and forced listings share one request until the list changes", async () => {
        let listings = 0
        const server = new FakeCombiner((method) => {
            if (method === "resources/list") {
                listings++
                return { result: { resources: [{ uri: "skill://s/x/SKILL.md", name: "x" }] } }
            }
            return { result: {} }
        })
        const conn = makeConnection(server)
        conn.bindUi({ hasUI: false })
        conn.setToken("tok-res")
        const [a, b] = await Promise.all([conn.listResources(true), conn.listResources(true)])
        expect(a).toHaveLength(1)
        expect(b).toHaveLength(1)
        await conn.listResources(true)
        expect(listings).toBe(1)
        await conn.reset("list changed: reconnect")
        await conn.listResources(true)
        expect(listings).toBe(2)
        await conn.reset("test end")
    })
})

describe("logMessageText (widget URL announcements)", () => {
    it("reads a plain string or fastmcp's {msg} object", async () => {
        const { logMessageText } = await import("../src/native/combiner-connection.js")
        expect(logMessageText({ level: "info", data: "Interactive UI ready: http://x/ui" })).toBe(
            "Interactive UI ready: http://x/ui",
        )
        expect(logMessageText({ level: "info", data: { msg: "Interactive UI ready: http://y", extra: null } })).toBe(
            "Interactive UI ready: http://y",
        )
        expect(logMessageText({ level: "info", data: { other: 1 } })).toBeUndefined()
        expect(logMessageText(undefined)).toBeUndefined()
    })
})

describe("offers2026 (the extension's auto protocol)", () => {
    it("is true only when server/discover lists 2026-07-28", async () => {
        const { createServer } = await import("node:http")
        type Req = import("node:http").IncomingMessage
        type Res = import("node:http").ServerResponse
        const { offers2026 } = await import("../src/native/combiner-connection.js")
        let versions: string[] = ["2026-07-28"]
        let sawEnvelope = false
        const server = createServer((req: Req, res: Res) => {
            let body = ""
            req.on("data", (c: Buffer) => (body += c))
            req.on("end", () => {
                const msg = JSON.parse(body)
                sawEnvelope = Boolean(msg.params?._meta?.["io.modelcontextprotocol/protocolVersion"])
                res.setHeader("content-type", "application/json")
                res.end(JSON.stringify({ jsonrpc: "2.0", id: msg.id, result: { supportedVersions: versions } }))
            })
        })
        await new Promise<void>((r) => server.listen(0, "127.0.0.1", r))
        const port = (server.address() as { port: number }).port
        const url = new URL(`http://127.0.0.1:${port}/mcp/t`)
        try {
            expect(await offers2026(url, undefined)).toBe(true)
            expect(sawEnvelope).toBe(true)
            versions = []
            expect(await offers2026(url, undefined)).toBe(false)
        } finally {
            server.close()
        }
        // Nothing listening: no answer, not "no" (the caller asks again later).
        expect(await offers2026(new URL("http://127.0.0.1:1/mcp/x"), undefined, 500)).toBeUndefined()
    })

    it("tells a refusal (definite) from a failure (ask again)", async () => {
        const { createServer } = await import("node:http")
        type Req = import("node:http").IncomingMessage
        type Res = import("node:http").ServerResponse
        const { offers2026 } = await import("../src/native/combiner-connection.js")
        let status = 503
        const server = createServer((req: Req, res: Res) => {
            req.resume()
            req.on("end", () => {
                res.statusCode = status
                res.end("")
            })
        })
        await new Promise<void>((r) => server.listen(0, "127.0.0.1", r))
        const url = new URL(`http://127.0.0.1:${(server.address() as { port: number }).port}/mcp/t`)
        try {
            expect(await offers2026(url, undefined)).toBeUndefined() // 503
            status = 401
            expect(await offers2026(url, undefined)).toBeUndefined()
            status = 404 // an old combiner: discover isn't there
            expect(await offers2026(url, undefined)).toBe(false)
        } finally {
            server.close()
        }
    })

    it("every new connection asks again (reconnects re-probe)", async () => {
        const conn = makeConnection(new FakeCombiner(() => ({ result: {} })))
        let probes = 0
        conn.probe = async () => {
            probes++
            return false // handshake: what the in-memory fake speaks
        }
        conn.bindUi({ hasUI: false })
        conn.setToken("tok-reprobe")
        await conn.ensureConnected()
        await conn.reset("combiner restarted")
        await conn.ensureConnected()
        expect(probes).toBe(2)
        await conn.reset("test end")
    })

    it("pickProtocol remembers only a definite answer", async () => {
        const conn = makeConnection(new FakeCombiner(() => ({ result: {} })))
        const answers: (boolean | undefined)[] = [undefined, true]
        let probes = 0
        conn.probe = async () => {
            probes++
            return answers.shift()
        }
        const pick = (conn as unknown as { pickProtocol(u: URL, b?: string): Promise<string> }).pickProtocol.bind(conn)
        const url = new URL("http://127.0.0.1:9741/mcp/t")
        expect(await pick(url)).toBe("auto") // not listening yet: handshake for now
        expect(await pick(url)).toBe("2026-07-28") // asked again: it offers 2026
        expect(await pick(url)).toBe("2026-07-28") // remembered
        expect(probes).toBe(2)
    })
})
