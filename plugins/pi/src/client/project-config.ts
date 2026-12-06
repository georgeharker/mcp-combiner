// A chat's project settings for the combiner: files named by the combiner's
// "projectFiles" (default `.mcp-combiner.json`), walked up from the session's
// folder and merged outermost first (design 01M94FE369TJT705K0TFEJJHRE).
//
// A project file is shaped like the combiner's servers.json:
//
//   {
//     "servers": { "jina": { "disabled": true } },  // disables add up across layers
//     "onlyServers": ["github", "cribsheet"],        // allow list: replaces an inherited one
//     "sampling": "no",                              // yes | ask | no, or {mode, context}: narrows
//     "clients": { "pi": { ... same keys ... } }     // per-client overrides, applied after
//   }
//
// A project can only narrow: disables add up, sampling only goes yes -> ask ->
// no and context only on -> off. The combiner applies the result per chat and
// narrows it again by its own root policy. Full server definitions in a
// project file (extra upstreams) aren't supported yet and are reported.
//
// `.mcp-companion.json` (the Neovim plugin's old name, keys allowed_servers /
// disabled_servers / adapters) is still read, with a warning to rename it.

import { readFileSync, statSync } from "node:fs"
import { dirname, join, parse } from "node:path"

export type SamplingMode = "yes" | "ask" | "no"
const MODES: SamplingMode[] = ["no", "ask", "yes"] // narrow -> wide

export type ProjectSampling = { mode: SamplingMode; context: boolean }

export type ProjectConfig = {
    /** Servers switched off for this chat (union over layers). */
    disable: string[]
    /** Allow list, when a layer set one (the innermost wins). */
    only?: string[]
    /** The project's sampling setting, when any layer set one (narrowed). */
    sampling?: ProjectSampling
    /** Files read, outermost first. */
    sources: string[]
    /** Problems worth telling the user (legacy names, unsupported keys, bad JSON). */
    warnings: string[]
}

export const DEFAULT_PROJECT_FILES = [".mcp-combiner.json"]
export const LEGACY_PROJECT_FILE = ".mcp-companion.json"

function isRecord(v: unknown): v is Record<string, unknown> {
    return typeof v === "object" && v !== null && !Array.isArray(v)
}

function stringList(v: unknown): string[] | undefined {
    return Array.isArray(v) && v.every((s) => typeof s === "string" && s !== "") ? (v as string[]) : undefined
}

function isFile(path: string): boolean {
    try {
        return statSync(path).isFile()
    } catch {
        return false
    }
}

/** A layer's sampling value, strictly. One that can't be read fails CLOSED
 *  ("no"): an unreadable value must never widen what the project allows. */
function asSampling(v: unknown, where: string, warnings: string[]): ProjectSampling {
    const raw = typeof v === "string" ? { mode: v } : v
    const context = isRecord(raw) ? (raw.context ?? false) : false
    if (!isRecord(raw) || !MODES.includes(raw.mode as SamplingMode) || typeof context !== "boolean") {
        warnings.push(`${where}: sampling must be "yes", "ask", "no" or {mode, context}; treated as "no"`)
        return { mode: "no", context: false }
    }
    return { mode: raw.mode as SamplingMode, context }
}

function narrow(a: ProjectSampling | undefined, b: ProjectSampling | undefined): ProjectSampling | undefined {
    if (!a) return b
    if (!b) return a
    const mode = MODES[Math.min(MODES.indexOf(a.mode), MODES.indexOf(b.mode))]
    return { mode, context: a.context && b.context }
}

/** The project files for *cwd*, outermost first: every ancestor's (and its
 *  own) files named in *names*, plus the legacy name. */
export function findProjectFiles(cwd: string, names: string[]): { path: string; legacy: boolean }[] {
    const found: { path: string; legacy: boolean }[] = []
    let dir = cwd
    const { root } = parse(cwd)
    for (;;) {
        const here: { path: string; legacy: boolean }[] = []
        for (const name of names) {
            const path = join(dir, name)
            if (isFile(path)) here.push({ path, legacy: false })
        }
        const legacy = join(dir, LEGACY_PROJECT_FILE)
        if (!names.includes(LEGACY_PROJECT_FILE) && isFile(legacy)) here.push({ path: legacy, legacy: true })
        found.unshift(...here)
        if (dir === root) break
        const parent = dirname(dir)
        if (parent === dir) break
        dir = parent
    }
    return found
}

/** One layer's keys (top level, or a `clients.<client>` section). */
function applyKeys(
    out: ProjectConfig,
    doc: Record<string, unknown>,
    where: string,
    legacy: boolean,
): void {
    const servers = isRecord(doc.servers) ? doc.servers : isRecord(doc.mcpServers) ? doc.mcpServers : undefined
    if (servers) {
        for (const [name, entry] of Object.entries(servers)) {
            if (!isRecord(entry)) continue
            if (entry.disabled === true && !out.disable.includes(name)) out.disable.push(name)
            if ("command" in entry || "url" in entry) {
                out.warnings.push(
                    `${where}: server '${name}' is a full definition; extra upstreams per project aren't supported yet (ignored)`,
                )
            }
        }
    }
    const only = stringList(doc.onlyServers) ?? (legacy ? stringList(doc.allowed_servers) : undefined)
    if ("onlyServers" in doc && !stringList(doc.onlyServers)) {
        out.warnings.push(`${where}: onlyServers must be a list of server names; ignored`)
    }
    if (only) out.only = only
    if (legacy) {
        for (const name of stringList(doc.disabled_servers) ?? []) if (!out.disable.includes(name)) out.disable.push(name)
    }
    if ("sampling" in doc) out.sampling = narrow(out.sampling, asSampling(doc.sampling, where, out.warnings))
}

/** Read and merge the project files for *cwd*, for the client *client*
 *  ("pi"): each file's top level, then its `clients.<client>` section (or, in
 *  a legacy file, `adapters.<client>`). */
export function readProjectConfig(cwd: string, names: string[], client: string): ProjectConfig {
    const out: ProjectConfig = { disable: [], sources: [], warnings: [] }
    for (const { path, legacy } of findProjectFiles(cwd, names)) {
        let doc: unknown
        try {
            doc = JSON.parse(readFileSync(path, "utf8"))
        } catch (e) {
            out.warnings.push(`${path}: not valid JSON (${e instanceof Error ? e.message : String(e)}); ignored`)
            continue
        }
        if (!isRecord(doc)) continue
        out.sources.push(path)
        if (legacy) {
            out.warnings.push(`${path}: ${LEGACY_PROJECT_FILE} is retired; rename it to ${names[0] ?? DEFAULT_PROJECT_FILES[0]}`)
        }
        applyKeys(out, doc, path, legacy)
        const sections = legacy ? doc.adapters : doc.clients
        if (isRecord(sections) && isRecord(sections[client])) {
            applyKeys(out, sections[client] as Record<string, unknown>, `${path} (${client})`, legacy)
        }
    }
    return out
}
