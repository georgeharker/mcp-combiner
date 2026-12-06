import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { describe, expect, it } from "vitest"
import { DEFAULT_PROJECT_FILES, findProjectFiles, readProjectConfig } from "../src/client/project-config.js"

const NAMES = [...DEFAULT_PROJECT_FILES]

/** A tree root/outer/inner with the given files; returns [root, inner]. */
function tree(files: Record<string, unknown>): [string, string] {
    const root = mkdtempSync(join(tmpdir(), "proj-"))
    const inner = join(root, "outer", "inner")
    mkdirSync(inner, { recursive: true })
    for (const [rel, content] of Object.entries(files)) {
        writeFileSync(join(root, rel), typeof content === "string" ? content : JSON.stringify(content))
    }
    return [root, inner]
}

describe("project files", () => {
    it("are found walking up, outermost first", () => {
        const [root, inner] = tree({
            ".mcp-combiner.json": {},
            "outer/inner/.mcp-combiner.json": {},
        })
        const found = findProjectFiles(inner, NAMES).map((f) => f.path)
        expect(found).toEqual([join(root, ".mcp-combiner.json"), join(inner, ".mcp-combiner.json")])
    })

    it("disables add up; an allow list replaces; sampling only narrows", () => {
        const [, inner] = tree({
            ".mcp-combiner.json": {
                servers: { jina: { disabled: true } },
                onlyServers: ["github", "jina", "todoist"],
                sampling: { mode: "ask", context: true },
            },
            "outer/inner/.mcp-combiner.json": {
                servers: { todoist: { disabled: true } },
                onlyServers: ["github", "todoist"],
                sampling: "yes", // can't widen past the outer "ask"
            },
        })
        const project = readProjectConfig(inner, NAMES, "pi")
        expect(project.disable).toEqual(["jina", "todoist"])
        expect(project.only).toEqual(["github", "todoist"])
        expect(project.sampling).toEqual({ mode: "ask", context: false })
        expect(project.warnings).toEqual([])
    })

    it("applies the client's own section after the file's top level", () => {
        const [, inner] = tree({
            "outer/inner/.mcp-combiner.json": {
                sampling: "yes",
                clients: { pi: { sampling: "no", servers: { github: { disabled: true } } }, neovim: { sampling: "ask" } },
            },
        })
        const project = readProjectConfig(inner, NAMES, "pi")
        expect(project.sampling?.mode).toBe("no")
        expect(project.disable).toEqual(["github"])
    })

    it("reads the retired .mcp-companion.json with a warning, mapping its keys", () => {
        const [root, inner] = tree({
            ".mcp-companion.json": { disabled_servers: ["jina"], adapters: { pi: { allowed_servers: ["github"] } } },
        })
        const project = readProjectConfig(inner, NAMES, "pi")
        expect(project.disable).toEqual(["jina"])
        expect(project.only).toEqual(["github"])
        expect(project.warnings).toEqual([
            `${join(root, ".mcp-companion.json")}: .mcp-companion.json is retired; rename it to .mcp-combiner.json`,
        ])
    })

    it("reports what it can't use, and goes on", () => {
        const [, inner] = tree({
            ".mcp-combiner.json": "{ not json",
            "outer/inner/.mcp-combiner.json": {
                servers: { extra: { command: "npx", args: ["x"] } },
                sampling: "maybe",
            },
        })
        const project = readProjectConfig(inner, NAMES, "pi")
        // An unreadable sampling value fails closed: it never widens.
        expect(project.sampling).toEqual({ mode: "no", context: false })
        expect(project.disable).toEqual([])
        expect(project.warnings).toHaveLength(3)
        expect(project.warnings.join("\n")).toMatch(/not valid JSON[\s\S]*full definition[\s\S]*sampling must be/)
    })

    it("honours the combiner's file names", () => {
        const [, inner] = tree({ "outer/.team-mcp.json": { servers: { jina: { disabled: true } } } })
        expect(readProjectConfig(inner, NAMES, "pi").disable).toEqual([])
        expect(readProjectConfig(inner, [".team-mcp.json"], "pi").disable).toEqual(["jina"])
    })
})
