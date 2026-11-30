// BATCHED SKILLS: the skills of the combiner's servers, loaded into Pi as each
// server comes up, the way tools are (design: "Pi: combiner skills load in
// batches with their servers", mcp-combiner design graph).
//
// Pi fixes its own skill list at startup (resources_discover), so instead:
//   - as servers arrive (the connection's list_changed / reconnect hook), each
//     skill the combiner serves THIS chat — skill://<server>/<name>/SKILL.md,
//     /_manifest and its files — is read over the chat's own connection
//     (per-chat filtering applies), checked against the manifest's sha256 and
//     sizes, and written to a content-addressed cache directory;
//   - before every turn, applySkills() lists the ready skills to the model
//     (systemPromptOptions.skills, a diffed prompt section);
//   - each skill gets a /skill:<name> command (registered as it arrives, so it
//     autocompletes); the handler refuses a skill that's no longer served,
//     since Pi has no unregisterCommand.
// A skill Pi already loaded from disk under the same name wins (skipped here),
// unless that copy is one the combiner installed (.installed-by owner
// mcp-combiner): then the live one replaces it, and clearStaleInstalls()
// removes such copies from ~/.agents/skills (where nothing installs any more).
// piLoadsMcpSkills() is the switch for a future Pi that loads MCP skills
// itself (2026 revision + the skills extension): then this stands down.

import { createHash } from "node:crypto"
import {
    existsSync,
    mkdirSync,
    readdirSync,
    readFileSync,
    renameSync,
    rmSync,
    statSync,
    utimesSync,
    writeFileSync,
} from "node:fs"
import { homedir } from "node:os"
import { join, posix } from "node:path"
import type { ResourceSummary } from "../client/types.js"

const SCHEME = "skill://"
const NAME = /^(?!-)(?!.*--)[a-z0-9-]{1,64}(?<!-)$/
/** Unused cached versions are removed after this long. */
const CACHE_TTL_MS = 14 * 24 * 3600 * 1000

/** Does Pi itself load skills from MCP servers? Then batched skills stand down.
 *  Pi's MCP client (@earendil-works/pi-mcp 1.6) speaks up to 2025-11-25 and has no
 *  skills extension, so today: never. Change HERE when Pi ships it. */
export function piLoadsMcpSkills(): boolean {
    return false
}

/** A skill entry in Pi's shape (what systemPromptOptions.skills holds). */
export type PiSkill = {
    name: string
    description: string
    filePath: string
    baseDir: string
    source?: string
    disableModelInvocation?: boolean
    [key: string]: unknown
}

export type BatchedSkill = PiSkill & { server: string; digest: string }

/** What a refresh needs from the connection. */
export type SkillSource = {
    listResources(force?: boolean): Promise<ResourceSummary[]>
    readResource(uri: string): Promise<unknown>
}

type LogFn = (level: "info" | "warn" | "error", message: string) => void

/** (server, name) for every skill://<server>/<name>/SKILL.md listed. */
export function skillRoots(uris: string[]): Array<{ server: string; name: string }> {
    const seen = new Set<string>()
    const out: Array<{ server: string; name: string }> = []
    for (const uri of uris) {
        if (!uri.startsWith(SCHEME)) continue
        const parts = uri.slice(SCHEME.length).split("/")
        if (parts.length !== 3 || parts[2] !== "SKILL.md" || !parts[0] || !NAME.test(parts[1])) continue
        const key = `${parts[0]}/${parts[1]}`
        if (seen.has(key)) continue
        seen.add(key)
        out.push({ server: parts[0], name: parts[1] })
    }
    return out.sort((a, b) => (a.server + a.name).localeCompare(b.server + b.name))
}

/** The bytes of a resources/read result's first content item. */
export function contentBytes(result: unknown): Buffer {
    const contents = (result as { contents?: Array<{ text?: unknown; blob?: unknown }> } | undefined)?.contents
    const first = contents?.[0]
    if (first && typeof first.text === "string") return Buffer.from(first.text, "utf8")
    if (first && typeof first.blob === "string") return Buffer.from(first.blob, "base64")
    throw new Error("resource has no text or blob content")
}

/** The scalar fields of a SKILL.md frontmatter block: plain, quoted, and block
 *  (`>`, `>-`, `|`, `|-`) values. Enough for name / description / flags. */
export function parseFrontmatter(md: string): Record<string, string> {
    const lines = md.split(/\r?\n/)
    if (lines[0]?.trim() !== "---") throw new Error("SKILL.md has no frontmatter")
    const end = lines.indexOf("---", 1)
    if (end < 0) throw new Error("SKILL.md frontmatter is not closed")
    const out: Record<string, string> = {}
    for (let i = 1; i < end; i++) {
        const m = /^([A-Za-z0-9_-]+):\s*(.*)$/.exec(lines[i])
        if (!m) continue
        const [, key, rawValue] = m
        const raw = rawValue.trim()
        if (/^[>|][-+]?$/.test(raw)) {
            const block: string[] = []
            while (i + 1 < end && (lines[i + 1].startsWith(" ") || lines[i + 1].trim() === "")) {
                block.push(lines[++i].trim())
            }
            out[key] = raw.startsWith(">") ? block.filter((l) => l).join(" ") : block.join("\n").trim()
        } else if (/^".*"$/.test(raw)) {
            try {
                out[key] = JSON.parse(raw) as string
            } catch {
                out[key] = raw.slice(1, -1)
            }
        } else if (/^'.*'$/.test(raw)) {
            out[key] = raw.slice(1, -1).replace(/''/g, "'")
        } else {
            out[key] = raw
        }
    }
    return out
}

function sha256(data: Buffer | string): string {
    return "sha256:" + createHash("sha256").update(data).digest("hex")
}

function safeRel(path: string): string {
    const norm = posix.normalize(path)
    if (!path || posix.isAbsolute(path) || norm.startsWith("..") || norm.split("/").some((p) => p === ".." || p === ""))
        throw new Error(`unsafe path in skill manifest: ${JSON.stringify(path)}`)
    return norm
}

/** Was the skill in *dir* installed by the combiner (its .installed-by marker)? */
export function combinerInstalled(dir: string): boolean {
    try {
        const marker = JSON.parse(readFileSync(join(dir, ".installed-by"), "utf8")) as { owner?: unknown }
        return marker.owner === "mcp-combiner"
    } catch {
        return false
    }
}

/** Remove the combiner-installed skill copies from *root* (default
 *  ~/.agents/skills): only directories whose marker says mcp-combiner. Returns
 *  the names removed. Earlier releases synced there; Pi now loads the
 *  combiner's skills live, and a copy there would shadow them. */
export function clearStaleInstalls(root = join(homedir(), ".agents", "skills")): string[] {
    const removed: string[] = []
    let entries: string[]
    try {
        entries = readdirSync(root)
    } catch {
        return removed
    }
    for (const entry of entries) {
        const dir = join(root, entry)
        if (entry.startsWith(".") || !combinerInstalled(dir)) continue
        try {
            const gone = join(root, `.${entry}.old-${process.pid}`)
            renameSync(dir, gone)
            rmSync(gone, { recursive: true, force: true })
            removed.push(entry)
        } catch {
            // best effort: leave it; it's superseded per turn anyway
        }
    }
    return removed
}

export function defaultCacheRoot(): string {
    return join(process.env.XDG_CACHE_HOME || join(homedir(), ".cache"), "mcp-combiner", "pi-skills")
}

export type SkillsStatus = {
    ready: BatchedSkill[]
    /** Names served but left to the copy Pi loaded from disk. */
    onDisk: string[]
    /** server/name -> why it isn't loaded. */
    failed: Record<string, string>
    standingDown: boolean
}

export class CombinerSkills {
    private ready = new Map<string, BatchedSkill>()
    private failed = new Map<string, string>()
    private onDisk = new Set<string>()
    private commands = new Set<string>()
    private inflight: Promise<void> | undefined
    private again = false

    constructor(
        private readonly opts: {
            source: SkillSource
            log: LogFn
            cacheRoot?: string
            /** Register /skill:<name> (pi.registerCommand). */
            registerCommand?: (name: string, skillName: string) => void
            /** Called after a refresh changed the set of ready skills. */
            onChange?: () => void
        },
    ) {}

    get cacheRoot(): string {
        return this.opts.cacheRoot ?? defaultCacheRoot()
    }

    /** Re-read what the combiner serves this chat (coalesced: a call during a
     *  refresh schedules exactly one more). */
    refresh(): Promise<void> {
        if (piLoadsMcpSkills()) return Promise.resolve()
        if (this.inflight) {
            this.again = true
            return this.inflight
        }
        this.inflight = (async () => {
            try {
                do {
                    this.again = false
                    await this.refreshOnce()
                } while (this.again)
            } finally {
                this.inflight = undefined
            }
        })()
        return this.inflight
    }

    private async refreshOnce(): Promise<void> {
        let resources: ResourceSummary[]
        try {
            resources = await this.opts.source.listResources(true)
        } catch (e) {
            this.opts.log("warn", `skills: listing failed (${e instanceof Error ? e.message : String(e)})`)
            return
        }
        const roots = skillRoots(resources.map((r) => r.uri))
        const next = new Map<string, BatchedSkill>()
        const failed = new Map<string, string>()
        await Promise.all(
            roots.map(async ({ server, name }) => {
                try {
                    const skill = await this.load(server, name)
                    if (next.has(name)) {
                        failed.set(`${server}/${name}`, `another server also publishes "${name}"`)
                        return
                    }
                    next.set(name, skill)
                } catch (e) {
                    failed.set(`${server}/${name}`, e instanceof Error ? e.message : String(e))
                }
            }),
        )
        const before = [...this.ready.keys()].sort().join(",")
        this.ready = next
        for (const [key, why] of failed) {
            if (this.failed.get(key) !== why) this.opts.log("warn", `skills: ${key} not loaded (${why})`)
        }
        this.failed = failed
        for (const name of next.keys()) {
            if (!this.commands.has(name) && this.opts.registerCommand) {
                this.commands.add(name)
                this.opts.registerCommand(`skill:${name}`, name)
            }
        }
        if ([...next.keys()].sort().join(",") !== before) {
            this.opts.log("info", `skills: ${next.size} loaded (${[...next.keys()].sort().join(", ") || "none"})`)
            this.opts.onChange?.()
        }
    }

    /** One skill: its manifest, then (unless already cached) every file, verified. */
    private async load(server: string, name: string): Promise<BatchedSkill> {
        const base = `${SCHEME}${server}/${name}`
        const manifestText = contentBytes(await this.opts.source.readResource(`${base}/_manifest`)).toString("utf8")
        const digest = sha256(manifestText)
        const manifest = JSON.parse(manifestText) as { skill?: string; files?: Array<{ path: string; size: number; hash: string }> }
        if (manifest.skill !== name) throw new Error(`manifest names skill ${JSON.stringify(manifest.skill)}`)
        const files = manifest.files ?? []
        if (!files.some((f) => f.path === "SKILL.md")) throw new Error("manifest lists no SKILL.md")
        const dir = join(this.cacheRoot, server, name, digest.slice("sha256:".length, "sha256:".length + 16))
        if (!existsSync(join(dir, "SKILL.md"))) {
            const staging = `${dir}.tmp-${process.pid}-${Math.random().toString(36).slice(2, 8)}`
            mkdirSync(staging, { recursive: true })
            try {
                for (const f of files) {
                    const rel = safeRel(f.path)
                    const data = contentBytes(await this.opts.source.readResource(`${base}/${rel}`))
                    if (data.length !== f.size || sha256(data) !== f.hash) throw new Error(`${rel} does not match the manifest`)
                    const target = join(staging, ...rel.split("/"))
                    mkdirSync(join(target, ".."), { recursive: true })
                    writeFileSync(target, data)
                }
                try {
                    renameSync(staging, dir)
                } catch (e) {
                    // Another session cached the same version first: theirs is identical.
                    if (!existsSync(join(dir, "SKILL.md"))) throw e
                }
            } finally {
                rmSync(staging, { recursive: true, force: true })
            }
        }
        this.touch(dir)
        const fm = parseFrontmatter(readFileSync(join(dir, "SKILL.md"), "utf8"))
        if (fm.name !== name) throw new Error(`SKILL.md names the skill ${JSON.stringify(fm.name)}`)
        if (!fm.description) throw new Error("SKILL.md has no description")
        return {
            server,
            digest,
            name,
            description: fm.description,
            filePath: join(dir, "SKILL.md"),
            baseDir: dir,
            source: "mcp-combiner",
            disableModelInvocation: fm["disable-model-invocation"] === "true",
        }
    }

    /** Mark a cached version used now; prune this skill's versions unused for long. */
    private touch(dir: string): void {
        try {
            const now = new Date()
            utimesSync(dir, now, now)
        } catch {
            // best effort
        }
        try {
            const parent = join(dir, "..")
            for (const entry of readdirSync(parent)) {
                const p = join(parent, entry)
                if (p === dir) continue
                if (Date.now() - statSync(p).mtimeMs > CACHE_TTL_MS) rmSync(p, { recursive: true, force: true })
            }
        } catch {
            // best effort
        }
    }

    /** The ready skill named *name*, if this chat is still served it. */
    get(name: string): BatchedSkill | undefined {
        return this.ready.get(name)
    }

    /** Add the ready skills to a turn's prompt options (before_agent_start).
     *  Returns a replacement systemPrompt only when an EARLIER handler already
     *  forced the prompt (then the list is appended to that text). */
    apply(event: { systemPrompt: string; systemPromptOptions?: { skills?: PiSkill[]; forceSystemPrompt?: string } }):
        | { systemPrompt: string }
        | undefined {
        const opts = event.systemPromptOptions
        if (!opts || piLoadsMcpSkills()) return undefined
        const skills = (opts.skills ??= [])
        const ours = (s: PiSkill) => s.source === "mcp-combiner"
        // A disk copy the combiner installed is superseded by the live one.
        for (let i = skills.length - 1; i >= 0; i--) {
            const s = skills[i]
            if (!ours(s) && this.ready.has(s.name) && this.installedByCombiner(s.baseDir)) skills.splice(i, 1)
        }
        const fromDisk = new Set(skills.filter((s) => !ours(s)).map((s) => s.name))
        this.onDisk = new Set([...this.ready.keys()].filter((n) => fromDisk.has(n)))
        const add = [...this.ready.values()].filter((s) => !fromDisk.has(s.name))
        // Rewrite our entries in place (base options persist across turns in some hosts).
        for (let i = skills.length - 1; i >= 0; i--) if (ours(skills[i])) skills.splice(i, 1)
        skills.push(...add.map(({ server: _s, digest: _d, ...skill }) => skill))
        if (opts.forceSystemPrompt !== undefined && add.length > 0) {
            const visible = add.filter((s) => !s.disableModelInvocation)
            if (visible.length === 0) return undefined
            if (opts.forceSystemPrompt.includes(visible[0].filePath)) return undefined
            return { systemPrompt: `${event.systemPrompt}\n\n${formatSkillsBlock(visible)}` }
        }
        return undefined
    }

    private markerCache = new Map<string, boolean>()
    private installedByCombiner(dir: string): boolean {
        let v = this.markerCache.get(dir)
        if (v === undefined) {
            v = combinerInstalled(dir)
            this.markerCache.set(dir, v)
        }
        return v
    }

    status(): SkillsStatus {
        return {
            ready: [...this.ready.values()],
            onDisk: [...this.onDisk],
            failed: Object.fromEntries(this.failed),
            standingDown: piLoadsMcpSkills(),
        }
    }
}

function escapeXml(s: string): string {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&apos;")
}

/** Pi's <available_skills> block (same shape as its formatSkillsForPrompt). */
export function formatSkillsBlock(skills: PiSkill[]): string {
    const lines = [
        "The following skills provide specialized instructions for specific tasks.",
        "Use the read tool to load a skill's file when the task matches its description.",
        "Resolve relative paths against the skill's directory (parent of SKILL.md). Use absolute paths in tool calls.",
        "",
        "<available_skills>",
    ]
    for (const s of skills) {
        lines.push("  <skill>", `    <name>${escapeXml(s.name)}</name>`, `    <description>${escapeXml(s.description)}</description>`, `    <location>${escapeXml(s.filePath)}</location>`, "  </skill>")
    }
    lines.push("</available_skills>")
    return lines.join("\n")
}

/** What /skill:<name> sends: the skill's content as Pi expands its own skills,
 *  then the user's request. */
export function expandSkill(skill: PiSkill, args: string): string {
    const body = readFileSync(skill.filePath, "utf8").replace(/^---\r?\n[\s\S]*?\r?\n---\r?\n?/, "")
    const head = `<skill name="${escapeXml(skill.name)}" location="${escapeXml(skill.filePath)}">\nReferences are relative to ${skill.baseDir}.\n\n${body.trim()}\n</skill>`
    return args.trim() ? `${head}\n\n${args.trim()}` : head
}
