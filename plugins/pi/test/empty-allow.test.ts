// An empty allow list means every server off (the project-file rule), and an
// allow list plus disables is the allowed servers minus the disabled ones; every
// place the extension reads a filter agrees (found by the review of 8241a6a).
import { afterEach, describe, expect, it, vi } from "vitest"

import { filterTools } from "../src/client/proxy-tool.js"
import { NativeCombinerConnection } from "../src/native/combiner-connection.js"

const tools = [{ name: "github_search" }, { name: "jina_read" }, { name: "todoist_add" }].map((t) => ({
    ...t,
    description: "",
}))

describe("server filters", () => {
    afterEach(() => vi.unstubAllGlobals())

    it("an empty allow list hides every tool", () => {
        expect(filterTools(tools, { allow: [] })).toEqual([])
    })

    it("an allow list minus disables", () => {
        expect(filterTools(tools, { allow: ["github", "jina"], deny: ["jina"] }).map((t) => t.name)).toEqual([
            "github_search",
        ])
    })

    it("no allow list: only the disables", () => {
        expect(filterTools(tools, { deny: ["jina"] }).map((t) => t.name)).toEqual(["github_search", "todoist_add"])
    })

    it("applyFilter sends an empty allow list as every server off", async () => {
        const bodies: unknown[] = []
        vi.stubGlobal(
            "fetch",
            vi.fn(async (_url: string, init?: { body?: string }) => {
                bodies.push(JSON.parse(init?.body ?? "{}"))
                return new Response("{}", { status: 200 })
            }),
        )
        const conn = new NativeCombinerConnection({ baseUrl: "http://127.0.0.1:9741/mcp" }, () => undefined)
        conn.setToken("chat")
        await conn.applyFilter({ allow: [] })
        expect(bodies).toEqual([{ allowed_servers: [] }])
    })
})
