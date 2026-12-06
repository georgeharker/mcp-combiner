// The connection declares sampling per the settings and answers the combiner's
// sampling/createMessage (here asked mid tools/call, as on the handshake),
// naming the upstream from the combiner's _meta tag.
import { afterEach, describe, expect, it, vi } from "vitest"
import type { JsonRpcMessage } from "@earendil-works/pi-mcp"
import { createInMemoryTransportPair, type InMemoryTransport } from "@earendil-works/pi-mcp/testing"
import { NativeCombinerConnection } from "../src/native/combiner-connection.js"

type Envelope = { id?: unknown; method?: string; params?: unknown; result?: unknown; error?: unknown }

class SamplingCombiner {
    clientCapabilities: Record<string, unknown> = {}

    attach(): InMemoryTransport {
        const pair = createInMemoryTransportPair()
        const server = pair.server
        const pending = new Map<string, (msg: Envelope) => void>()
        server.onMessage((raw) => {
            const msg = raw as Envelope
            if (typeof msg.id === "string" && pending.has(msg.id) && msg.method === undefined) {
                pending.get(msg.id)?.(msg)
                pending.delete(msg.id)
                return
            }
            if (typeof msg.id !== "number" || typeof msg.method !== "string") return
            const reply = (result: unknown) =>
                void server.send({ jsonrpc: "2.0", id: msg.id, result } as unknown as JsonRpcMessage)
            if (msg.method === "initialize") {
                const params = msg.params as { protocolVersion?: string; capabilities?: Record<string, unknown> }
                this.clientCapabilities = params.capabilities ?? {}
                reply({
                    protocolVersion: params.protocolVersion,
                    capabilities: { tools: {} },
                    serverInfo: { name: "fake-combiner", version: "0" },
                })
                return
            }
            if (msg.method === "tools/call") {
                pending.set("s1", (answer) =>
                    reply({ content: [{ type: "text", text: JSON.stringify(answer.result ?? answer.error) }] }),
                )
                void server.send({
                    jsonrpc: "2.0",
                    id: "s1",
                    method: "sampling/createMessage",
                    params: {
                        _meta: { "com.georgeharker.mcp-combiner/server": "cribsheet" },
                        messages: [{ role: "user", content: { type: "text", text: "say hi" } }],
                        maxTokens: 20,
                    },
                } as unknown as JsonRpcMessage)
                return
            }
            reply({})
        })
        void server.start()
        return pair.client
    }
}

type Policy = { mode: "yes" | "ask" | "no"; context: boolean }

function connection(combiner: SamplingCombiner, policy: Policy, asked: string[]): NativeCombinerConnection {
    const conn = new NativeCombinerConnection({ baseUrl: "http://127.0.0.1:9741/mcp" }, () => undefined, {
        transportFactory: () => combiner.attach(),
    })
    conn.setSamplingPolicy(policy)
    conn.bindUi({ hasUI: false })
    conn.bindSampling({
        model: () => ({ provider: "anthropic", id: "claude-x" }),
        complete: async () => ({ content: [{ type: "text", text: "hi!" }], stopReason: "stop" }),
        transcript: () => undefined,
        confirm: async (title) => {
            asked.push(title)
            return true
        },
        log: () => undefined,
    })
    conn.setToken("tok-sampling")
    return conn
}

async function sampled(conn: NativeCombinerConnection): Promise<Record<string, unknown>> {
    const result = (await conn.callTool("cribsheet_note_read", {})) as { content: { text: string }[] }
    return JSON.parse(result.content[0]?.text ?? "{}")
}

describe("sampling over the connection", () => {
    it("is declared, answered, and names the upstream the combiner tagged", async () => {
        const combiner = new SamplingCombiner()
        const asked: string[] = []
        const conn = connection(combiner, { mode: "ask", context: false }, asked)
        const answer = await sampled(conn)
        // Always declared: the combiner's policy decides per chat.
        expect(combiner.clientCapabilities.sampling).toEqual({ context: {}, tools: {} })
        expect(answer).toMatchObject({ role: "assistant", content: { type: "text", text: "hi!" } })
        expect(asked[0]).toBe("Sampling request from 'cribsheet'")
        await conn.reset("test end")
    })

    it("yes: answered without a dialog", async () => {
        const combiner = new SamplingCombiner()
        const asked: string[] = []
        const conn = connection(combiner, { mode: "yes", context: false }, asked)
        const answer = await sampled(conn)
        expect(answer).toMatchObject({ role: "assistant" })
        expect(asked).toEqual([])
        await conn.reset("test end")
    })

    it("no: refused by the client too (the combiner refuses first)", async () => {
        const combiner = new SamplingCombiner()
        const asked: string[] = []
        const conn = connection(combiner, { mode: "no", context: false }, asked)
        const answer = await sampled(conn)
        expect(JSON.stringify(answer)).toContain("turned off")
        expect(asked).toEqual([])
        await conn.reset("test end")
    })
})

describe("applyProject", () => {
    afterEach(() => vi.unstubAllGlobals())

    it("sends the project's servers and sampling, and follows the effective policy", async () => {
        const sent: Record<string, unknown>[] = []
        vi.stubGlobal(
            "fetch",
            vi.fn(async (_url: string, init: { body: string }) => {
                sent.push(JSON.parse(init.body))
                return new Response(JSON.stringify({ sampling: { mode: "no", context: false } }), { status: 200 })
            }),
        )
        const combiner = new SamplingCombiner()
        const asked: string[] = []
        const conn = connection(combiner, { mode: "yes", context: false }, asked)
        await conn.applyProject({ deny: ["jina"] }, { mode: "no", context: false })
        expect(sent).toEqual([{ sampling: { mode: "no", context: false }, disabled_servers: ["jina"] }])
        // The effective "no" now governs the client side as well.
        vi.unstubAllGlobals()
        const answer = await sampled(conn)
        expect(JSON.stringify(answer)).toContain("turned off")
        await conn.reset("test end")
    })

    it("a chat whose token the URL carries follows the combiner's policy for it, posting nothing", async () => {
        const calls: { url: string; method: string }[] = []
        vi.stubGlobal(
            "fetch",
            vi.fn(async (url: string, init?: { method?: string }) => {
                calls.push({ url, method: init?.method ?? "GET" })
                return new Response(JSON.stringify({ sampling: { mode: "no", context: false } }), { status: 200 })
            }),
        )
        const conn = new NativeCombinerConnection(
            { baseUrl: "http://127.0.0.1:9741/mcp", urlToken: "host-chat" },
            () => undefined,
            { transportFactory: () => new SamplingCombiner().attach() },
        )
        conn.setSamplingPolicy({ mode: "yes", context: false })
        await conn.followSamplingPolicy()
        expect(calls).toEqual([{ url: "http://127.0.0.1:9741/sessions/token/host-chat/filter", method: "GET" }])
        vi.unstubAllGlobals()
        conn.bindUi({ hasUI: false })
        conn.bindSampling({
            model: () => ({ provider: "anthropic", id: "claude-x" }),
            complete: async () => ({ content: [{ type: "text", text: "hi!" }], stopReason: "stop" }),
            transcript: () => undefined,
            log: () => undefined,
        })
        conn.setToken("own-token")
        const answer = await sampled(conn)
        expect(JSON.stringify(answer)).toContain("turned off") // the host chat's "no"
        await conn.reset("test end")
    })

    it("no project sampling clears it (null), keeping the root", async () => {
        const sent: Record<string, unknown>[] = []
        vi.stubGlobal(
            "fetch",
            vi.fn(async (_url: string, init: { body: string }) => {
                sent.push(JSON.parse(init.body))
                return new Response(JSON.stringify({ sampling: { mode: "ask", context: false } }), { status: 200 })
            }),
        )
        const conn = connection(new SamplingCombiner(), { mode: "ask", context: false }, [])
        await conn.applyProject({}, undefined)
        expect(sent).toEqual([{ sampling: null }])
    })
})
