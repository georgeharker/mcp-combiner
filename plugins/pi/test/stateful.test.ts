// protocol "stateful" is the handshake only. pi-mcp's "auto" (which the
// extension uses for it) falls back to the stateless revision when initialize
// is refused, so against a combiner that speaks only 2026-07-28 the extension
// must refuse the result instead of quietly speaking 2026.
import { describe, expect, it } from "vitest"
import type { JsonRpcMessage } from "@earendil-works/pi-mcp"
import { createInMemoryTransportPair, type InMemoryTransport } from "@earendil-works/pi-mcp/testing"
import { NativeCombinerConnection } from "../src/native/combiner-connection.js"

type Envelope = { id?: unknown; method?: string; params?: unknown }

/** A combiner with clientProtocol "stateless": initialize is refused with a
 *  stateless error code; server/discover lists only 2026-07-28. */
function statelessCombiner(): InMemoryTransport {
    const pair = createInMemoryTransportPair()
    const server = pair.server
    server.onMessage((raw) => {
        const msg = raw as Envelope
        if (msg.id === undefined || typeof msg.method !== "string") return
        const send = (body: Record<string, unknown>) =>
            void server.send({ jsonrpc: "2.0", id: msg.id, ...body } as unknown as JsonRpcMessage)
        if (msg.method === "initialize") {
            send({ error: { code: -32021, message: "this combiner speaks only the stateless MCP revision" } })
        } else if (msg.method === "server/discover") {
            send({ result: { supportedVersions: ["2026-07-28"], capabilities: { tools: {} } } })
        } else {
            send({ result: {} })
        }
    })
    void server.start()
    return pair.client
}

function connect(protocol: "stateful" | "auto"): Promise<unknown> {
    const conn = new NativeCombinerConnection(
        { baseUrl: "http://127.0.0.1:9741/mcp", protocol },
        () => undefined,
        { transportFactory: () => statelessCombiner() },
    )
    conn.bindUi({ hasUI: false })
    conn.setToken("tok-stateful")
    return conn.ensureConnected().finally(() => conn.reset("test end"))
}

describe('protocol "stateful"', () => {
    it("refuses a combiner that speaks only the stateless revision", async () => {
        await expect(connect("stateful")).rejects.toThrow(/handshake only.*clientProtocol "stateless"/)
    })

    it("auto still connects to it (on 2026-07-28)", async () => {
        await expect(connect("auto")).resolves.toBeDefined()
    })
})
