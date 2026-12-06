import { mkdtempSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { describe, expect, it } from "vitest"
import { readLadderFrom } from "../src/client/config-ladder.js"
import { applyServerFilter } from "../src/client/tool-matching.js"

const ORIGIN = "http://127.0.0.1:9741"

/** Write each layer as its own mcp.json (earliest first) and return the paths. */
function layers(...entries: Record<string, unknown>[]): string[] {
    const dir = mkdtempSync(join(tmpdir(), "ladder-"))
    return entries.map((entry, i) => {
        const path = join(dir, `layer-${i}.json`)
        writeFileSync(path, JSON.stringify({ mcpServers: { "mcp-combiner": entry } }))
        return path
    })
}

describe("ladder layers inherit", () => {
    it("a project layer that only disables keeps the user layer's settings", () => {
        const ladder = readLadderFrom(
            layers(
                {
                    url: `${ORIGIN}/mcp`,
                    protocol: "stateless",
                    combiner: { directTools: ["combiner__status"], servers: { deny: ["jina"] } },
                },
                { combiner: { servers: { deny: ["github"] } } },
            ),
            ORIGIN,
        )
        expect(ladder.entry.url).toBe(`${ORIGIN}/mcp`)
        expect(ladder.entry.protocol).toBe("stateless")
        expect(ladder.entry.combiner?.directTools).toEqual(["combiner__status"])
        // Deny lists add up: a layer can only switch more servers off.
        expect(ladder.entry.combiner?.servers?.deny).toEqual(["jina", "github"])
        expect(ladder.conflicts).toEqual([])
    })

    it("an allow list replaces the inherited one; disables still add up", () => {
        const ladder = readLadderFrom(
            layers(
                { url: `${ORIGIN}/mcp`, combiner: { servers: { allow: ["github", "todoist", "jina"] } } },
                { combiner: { servers: { allow: ["github", "todoist"], deny: ["todoist"] } } },
            ),
            ORIGIN,
        )
        expect(ladder.entry.combiner?.servers).toEqual({ allow: ["github", "todoist"], deny: ["todoist"] })
    })

    it("a later layer naming a different combiner is ignored and reported", () => {
        const ladder = readLadderFrom(
            layers({ url: `${ORIGIN}/mcp` }, { url: "http://127.0.0.1:9999/mcp", protocol: "stateful" }),
            ORIGIN,
        )
        expect(ladder.entry.url).toBe(`${ORIGIN}/mcp`)
        // Other fields from that layer still apply; only the combiner is fixed.
        expect(ladder.entry.protocol).toBe("stateful")
        expect(ladder.conflicts).toHaveLength(1)
        expect(ladder.conflicts[0]).toContain("9999")
    })

    it("the same combiner (another chat token in the path) is not a conflict", () => {
        const ladder = readLadderFrom(layers({ url: `${ORIGIN}/mcp` }, { url: `${ORIGIN}/mcp/some-token` }), ORIGIN)
        expect(ladder.conflicts).toEqual([])
        expect(ladder.entry.url).toBe(`${ORIGIN}/mcp/some-token`)
    })

    it("the first layer to name a combiner sets it", () => {
        const ladder = readLadderFrom(layers({ combiner: { prompts: false } }, { url: `${ORIGIN}/mcp` }), ORIGIN)
        expect(ladder.entry.url).toBe(`${ORIGIN}/mcp`)
        expect(ladder.entry.combiner?.prompts).toBe(false)
        expect(ladder.conflicts).toEqual([])
    })
})

describe("server filter with both lists", () => {
    const tools = ["github_search", "todoist_find", "jina_read"].map((name) => ({ name, description: "" }))

    it("a server must be allowed and not denied", () => {
        const shown = applyServerFilter(tools, { allow: ["github", "todoist"], deny: ["todoist"] })
        expect(shown.map((t) => t.name)).toEqual(["github_search"])
    })

    it("deny alone still hides only the denied servers", () => {
        const shown = applyServerFilter(tools, { deny: ["jina"] })
        expect(shown.map((t) => t.name)).toEqual(["github_search", "todoist_find"])
    })
})
