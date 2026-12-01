import { createHash } from "node:crypto"
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { describe, expect, it } from "vitest"
import {
    CombinerSkills,
    expandSkill,
    parseFrontmatter,
    skillRoots,
    type PiSkill,
} from "../src/native/skills.js"

const sha = (s: string) => "sha256:" + createHash("sha256").update(s).digest("hex")

function skillMd(name: string, description = "Use it for things.\n  Second line."): string {
    return `---\nname: ${name}\ndescription: >-\n  ${description}\n---\n# ${name}\n\nSee refs/a.md.\n`
}

/** A fake combiner serving skills: server -> name -> files. */
function fakeSource(served: Record<string, Record<string, Record<string, string>>>) {
    const reads: string[] = []
    const files = new Map<string, string>()
    for (const [server, skills] of Object.entries(served)) {
        for (const [name, contents] of Object.entries(skills)) {
            const base = `skill://${server}/${name}`
            const manifest = JSON.stringify({
                skill: name,
                files: Object.entries(contents).map(([path, text]) => ({
                    path,
                    size: Buffer.byteLength(text),
                    hash: sha(text),
                })),
            })
            files.set(`${base}/_manifest`, manifest)
            for (const [path, text] of Object.entries(contents)) files.set(`${base}/${path}`, text)
        }
    }
    return {
        reads,
        files,
        prefixRequests: [] as string[][],
        async listResourcesByPrefix(prefixes: string[]) {
            this.prefixRequests.push(prefixes)
            return [...files.keys()]
                .filter((u) => !u.includes("/refs/") && prefixes.some((p) => u.startsWith(p)))
                .map((uri) => ({ uri }))
        },
        async readResource(uri: string) {
            reads.push(uri)
            const text = files.get(uri)
            if (text === undefined) throw new Error(`no ${uri}`)
            return { contents: [{ uri, text }] }
        },
    }
}

function setup(served: Parameters<typeof fakeSource>[0]) {
    const source = fakeSource(served)
    const commands: string[] = []
    let changes = 0
    const skills = new CombinerSkills({
        source,
        log: () => undefined,
        cacheRoot: mkdtempSync(join(tmpdir(), "pi-skills-")),
        registerCommand: (command) => commands.push(command),
        onChange: () => changes++,
    })
    return { source, skills, commands, changes: () => changes }
}

function event(skills: PiSkill[] = [], forceSystemPrompt?: string) {
    return { systemPrompt: forceSystemPrompt ?? "base", systemPromptOptions: { skills, forceSystemPrompt } }
}

describe("skillRoots / parseFrontmatter", () => {
    it("finds only skill://<server>/<name>/SKILL.md", () => {
        expect(
            skillRoots([
                "skill://svg-mcp/svg-authoring/SKILL.md",
                "skill://svg-mcp/svg-authoring/_manifest",
                "skill://svg-authoring/SKILL.md",
                "skill://x/Bad_Name/SKILL.md",
                "file:///x/y/SKILL.md",
            ]),
        ).toEqual([{ server: "svg-mcp", name: "svg-authoring" }])
    })
    it("reads folded, literal and quoted values", () => {
        const fm = parseFrontmatter(
            '---\nname: a\ndescription: >-\n  one\n  two\nother: |\n  x\n  y\nq: "a: b"\n---\nbody',
        )
        expect(fm).toEqual({ name: "a", description: "one two", other: "x\ny", q: "a: b" })
    })
})

describe("CombinerSkills", () => {
    it("loads, verifies and caches each skill; registers /skill:<name> once", async () => {
        const { source, skills, commands, changes } = setup({
            svg: { "svg-authoring": { "SKILL.md": skillMd("svg-authoring"), "refs/a.md": "ref" } },
        })
        await skills.refresh()
        const s = skills.get("svg-authoring")!
        expect(s.server).toBe("svg")
        expect(s.description).toBe("Use it for things. Second line.")
        expect(readFileSync(join(s.baseDir, "refs", "a.md"), "utf8")).toBe("ref")
        expect(commands).toEqual(["skill:svg-authoring"])
        expect(changes()).toBe(1)
        // Only skill:// entries are asked for (filtered combiner-side).
        expect(source.prefixRequests).toEqual([["skill://"]])

        source.reads.length = 0
        await skills.refresh()
        // Cached by digest: only the manifest is re-read.
        expect(source.reads).toEqual(["skill://svg/svg-authoring/_manifest"])
        expect(commands).toEqual(["skill:svg-authoring"])
        expect(changes()).toBe(1)
    })

    it("rejects a file that doesn't match the manifest", async () => {
        const { source, skills } = setup({ svg: { "svg-authoring": { "SKILL.md": skillMd("svg-authoring") } } })
        source.files.set("skill://svg/svg-authoring/SKILL.md", skillMd("svg-authoring", "tampered"))
        await skills.refresh()
        expect(skills.get("svg-authoring")).toBeUndefined()
        expect(Object.values(skills.status().failed)[0]).toMatch(/does not match the manifest/)
    })

    it("rejects a SKILL.md whose name disagrees with its URI", async () => {
        const { skills } = setup({ svg: { "svg-authoring": { "SKILL.md": skillMd("other") } } })
        await skills.refresh()
        expect(skills.get("svg-authoring")).toBeUndefined()
    })

    it("drops a skill the chat no longer sees", async () => {
        const { source, skills } = setup({ svg: { "svg-authoring": { "SKILL.md": skillMd("svg-authoring") } } })
        await skills.refresh()
        source.files.clear()
        await skills.refresh()
        expect(skills.get("svg-authoring")).toBeUndefined()
    })

    it("lists ready skills to the model, and defers to Pi's copy from disk", async () => {
        const { skills } = setup({
            svg: { "svg-authoring": { "SKILL.md": skillMd("svg-authoring") } },
            crib: { "crib-memory": { "SKILL.md": skillMd("crib-memory") } },
        })
        await skills.refresh()
        const disk: PiSkill = { name: "crib-memory", description: "d", filePath: "/disk/SKILL.md", baseDir: "/disk" }
        const ev = event([disk])
        expect(skills.apply(ev)).toBeUndefined()
        expect(ev.systemPromptOptions.skills.map((s) => [s.name, s.source])).toEqual([
            ["crib-memory", undefined],
            ["svg-authoring", "mcp-combiner"],
        ])
        expect(skills.status().onDisk).toEqual(["crib-memory"])
        // A second turn on the same options doesn't duplicate ours.
        skills.apply(ev)
        expect(ev.systemPromptOptions.skills).toHaveLength(2)
    })

    it("appends the list when an earlier handler forced the prompt", async () => {
        const { skills } = setup({ svg: { "svg-authoring": { "SKILL.md": skillMd("svg-authoring") } } })
        await skills.refresh()
        const out = skills.apply(event([], "FORCED"))
        expect(out?.systemPrompt).toMatch(/^FORCED\n\n.*<available_skills>[\s\S]*<name>svg-authoring<\/name>/s)
    })

    it("expands /skill:<name> like Pi: content without frontmatter, then the request", async () => {
        const { skills } = setup({ svg: { "svg-authoring": { "SKILL.md": skillMd("svg-authoring") } } })
        await skills.refresh()
        const text = expandSkill(skills.get("svg-authoring")!, "draw a box")
        expect(text).toMatch(/^<skill name="svg-authoring" location=".*SKILL.md">/)
        expect(text).not.toContain("description:")
        expect(text).toContain("# svg-authoring")
        expect(text.endsWith("</skill>\n\ndraw a box")).toBe(true)
    })

    it("coalesces overlapping refreshes", async () => {
        const { source, skills } = setup({ svg: { "svg-authoring": { "SKILL.md": skillMd("svg-authoring") } } })
        await Promise.all([skills.refresh(), skills.refresh(), skills.refresh()])
        const manifestReads = source.reads.filter((u) => u.endsWith("_manifest")).length
        expect(manifestReads).toBeLessThanOrEqual(2)
        expect(readdirSync(join(skills.cacheRoot, "svg", "svg-authoring"))).toHaveLength(1)
    })
})

function diskSkill(root: string, name: string, marker?: Record<string, string>): PiSkill {
    const dir = join(root, name)
    mkdirSync(dir, { recursive: true })
    writeFileSync(join(dir, "SKILL.md"), skillMd(name))
    if (marker) writeFileSync(join(dir, ".installed-by"), JSON.stringify(marker))
    return { name, description: "d", filePath: join(dir, "SKILL.md"), baseDir: dir }
}

describe("copies the combiner installed on disk", () => {
    it("are superseded by the live skill; others still win", async () => {
        const { skills } = setup({
            svg: { "svg-authoring": { "SKILL.md": skillMd("svg-authoring") } },
            crib: { "crib-memory": { "SKILL.md": skillMd("crib-memory") } },
        })
        await skills.refresh()
        const root = mkdtempSync(join(tmpdir(), "agents-skills-"))
        const ours = diskSkill(root, "svg-authoring", { owner: "mcp-combiner", source: "svg-mcp" })
        const standalone = diskSkill(root, "crib-memory", { owner: "standalone", source: "cribsheet" })
        const ev = event([ours, standalone])
        skills.apply(ev)
        expect(ev.systemPromptOptions.skills.map((s) => [s.name, s.source ?? "disk"])).toEqual([
            ["crib-memory", "disk"],
            ["svg-authoring", "mcp-combiner"],
        ])
        expect(skills.status().onDisk).toEqual(["crib-memory"])
    })

    it("are left on disk (another client may read that directory)", async () => {
        const { skills } = setup({ svg: { "svg-authoring": { "SKILL.md": skillMd("svg-authoring") } } })
        await skills.refresh()
        const root = mkdtempSync(join(tmpdir(), "agents-skills-"))
        const ours = diskSkill(root, "svg-authoring", { owner: "mcp-combiner", source: "svg-mcp" })
        skills.apply(event([ours]))
        expect(existsSync(join(root, "svg-authoring", "SKILL.md"))).toBe(true)
        expect(skills.status().superseded).toEqual(["svg-authoring"])
    })
})
