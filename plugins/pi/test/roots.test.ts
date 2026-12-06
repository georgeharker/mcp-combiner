// The extension offers the Pi session's working folder as the chat's root: a
// server that reads roots (cribsheet picks its project from them) needn't ask.
// Driven over pi-mcp's in-memory pair: the fake combiner asks roots/list in the
// middle of a tools/call, as a handshake server does, and echoes the answer.
import { pathToFileURL } from "node:url"
import { describe, expect, it } from "vitest"
import type { JsonRpcMessage } from "@earendil-works/pi-mcp"
import { createInMemoryTransportPair, type InMemoryTransport } from "@earendil-works/pi-mcp/testing"
import { NativeCombinerConnection } from "../src/native/combiner-connection.js"

type Envelope = { id?: unknown; method?: string; params?: unknown; result?: unknown }

class RootsAskingCombiner {
    clientCapabilities: Record<string, unknown> = {}
    notifications: string[] = []
    private asks = 0

    attach(): InMemoryTransport {
        const pair = createInMemoryTransportPair()
        const server = pair.server
        const pending = new Map<string, (result: unknown) => void>()
        server.onMessage((raw) => {
            const msg = raw as Envelope
            if (typeof msg.id === "string" && pending.has(msg.id) && msg.method === undefined) {
                pending.get(msg.id)?.(msg.result)
                pending.delete(msg.id)
                return
            }
            if (typeof msg.method === "string" && msg.id === undefined) {
                this.notifications.push(msg.method)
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
                const id = `roots-${++this.asks}`
                pending.set(id, (result) => reply({ content: [{ type: "text", text: JSON.stringify(result) }] }))
                void server.send({ jsonrpc: "2.0", id, method: "roots/list" } as unknown as JsonRpcMessage)
                return
            }
            reply({})
        })
        void server.start()
        return pair.client
    }
}

async function rootsSeen(conn: NativeCombinerConnection): Promise<{ roots: { uri: string; name: string }[] }> {
    const result = (await conn.callTool("cribsheet_note_read", {})) as { content: { text: string }[] }
    return JSON.parse(result.content[0]?.text ?? "{}")
}

describe("the session folder as the chat's root", () => {
    it("is declared, answered, and a change is announced", async () => {
        const combiner = new RootsAskingCombiner()
        const conn = new NativeCombinerConnection({ baseUrl: "http://127.0.0.1:9741/mcp" }, () => undefined, {
            transportFactory: () => combiner.attach(),
        })
        conn.bindUi({ hasUI: false })
        conn.setToken("tok-roots")
        conn.setRoot("/work/project-a")

        const first = await rootsSeen(conn)
        expect(combiner.clientCapabilities.roots).toEqual({ listChanged: true })
        expect(first.roots).toEqual([{ uri: pathToFileURL("/work/project-a").href, name: "project-a" }])

        conn.setRoot("/work/project-b")
        const second = await rootsSeen(conn)
        expect(second.roots[0]?.name).toBe("project-b")
        expect(combiner.notifications).toContain("notifications/roots/list_changed")

        // The same folder again is not a change.
        const before = combiner.notifications.length
        conn.setRoot("/work/project-b")
        expect(combiner.notifications.length).toBe(before)
        await conn.reset("test end")
    })
})
