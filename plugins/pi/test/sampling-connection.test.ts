// The connection declares sampling per the settings and answers the combiner's
// sampling/createMessage (here asked mid tools/call, as on the handshake),
// naming the upstream from the combiner's _meta tag.
import { describe, expect, it } from "vitest"
import type { JsonRpcMessage } from "@earendil-works/pi-mcp"
import { createInMemoryTransportPair, type InMemoryTransport } from "@earendil-works/pi-mcp/testing"
import { NativeCombinerConnection } from "../src/native/combiner-connection.js"
import type { SamplingSettings } from "../src/client/sampling.js"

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

function connection(combiner: SamplingCombiner, settings: SamplingSettings, asked: string[]): NativeCombinerConnection {
    const conn = new NativeCombinerConnection({ baseUrl: "http://127.0.0.1:9741/mcp" }, () => undefined, {
        transportFactory: () => combiner.attach(),
    })
    conn.configureSampling(settings)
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
        const conn = connection(combiner, { approval: "ask", context: false }, asked)
        const answer = await sampled(conn)
        expect(combiner.clientCapabilities.sampling).toEqual({ tools: {} })
        expect(answer).toMatchObject({ role: "assistant", content: { type: "text", text: "hi!" } })
        expect(asked[0]).toBe("Sampling request from 'cribsheet'")
        await conn.reset("test end")
    })

    it("declares context only when allowed", async () => {
        const combiner = new SamplingCombiner()
        const conn = connection(combiner, { approval: "auto", context: true }, [])
        await sampled(conn)
        expect(combiner.clientCapabilities.sampling).toEqual({ context: {}, tools: {} })
        await conn.reset("test end")
    })

    it("off: not declared", async () => {
        const combiner = new SamplingCombiner()
        const conn = connection(combiner, { approval: "off", context: false }, [])
        await conn.callTool("cribsheet_note_read", {}).catch(() => undefined)
        expect(combiner.clientCapabilities.sampling).toBeUndefined()
        await conn.reset("test end")
    })
})
