// Shared-MCP-config reading for the combiner entry — the `.pi/mcp.json` interplay.
//
// The extension READS the standard MCP files (pi-mcp-adapter's ladder, mirrored here)
// but never writes them. It recognizes "its" entry (`mcp-combiner` by name,
// `x-combiner: true`, or a url whose origin matches the resolved combiner origin) and
// honors:
//   - `url` (incl. an explicit path token like /mcp/pi-<name>, which wins over our
//     minted per-session token)
//   - `auth`/`bearerTokenEnv` (compat keys; we only ever send a static bearer)
//   - a namespaced `combiner` block for per-project exposure knobs:
//       { "servers": { "allow": [...] | "deny": [...] }, "exposeResources": bool, "prompts": bool }
//     Unknown keys pass through pi-mcp-adapter's lenient validator untouched, so this
//     file stays valid for both readers simultaneously.
//
// Later files win (adapter precedence order). Server DEFINITIONS stay global in the
// combiner's servers.json — the ladder only shapes connection + exposure.

import { existsSync, readFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"
import { agentDir } from "./settings.js"
import type { DirectToolsSpec } from "./tool-matching.js"

export type ServerFilter = { allow?: string[]; deny?: string[] }

export type CombinerBlock = {
    servers?: ServerFilter
    exposeResources?: boolean
    prompts?: boolean
    /** Direct tool promotion: glob allowlist over combined tool names (e.g.
     *  ["combiner__status", "github_search_*"]), or "search" to register tools as
     *  first-class Pi tools the first time mcp({search}) matches them. */
    directTools?: string[] | "search"
}

/** Which MCP revision the extension speaks to the combiner: "auto" (default:
 *  both: the stateless 2026-07-28 revision when the combiner offers it, else
 *  the stateful handshake, and the handshake if a stateless connect fails),
 *  "stateless" (only 2026-07-28; no fallback), or "stateful" (only the
 *  initialize handshake). "2026-07-28" is accepted for "stateless". */
export type CombinerProtocol = "auto" | "stateful" | "stateless"

export function asProtocol(value: unknown): CombinerProtocol | undefined {
    if (typeof value !== "string") return undefined
    const v = value.trim().toLowerCase()
    if (v === "auto" || v === "stateful" || v === "stateless") return v
    if (v === "2026-07-28") return "stateless"
    return undefined
}

export type CombinerEntry = {
    url?: string
    bearerTokenEnv?: string
    /** The mcp.json entry's `protocol` (pi-mcp's shared config field). */
    protocol?: CombinerProtocol
    combiner?: CombinerBlock
}

export type LadderResult = {
    /** Merged combiner entry (later files win). Empty object when absent everywhere. */
    entry: CombinerEntry
    /** Non-combiner server names seen in the ladder — reported (not connected) in v1. */
    otherServers: string[]
    /** Files that existed and were read, in ladder order. */
    sources: string[]
    /** Layers that tried to point at a different combiner than an earlier layer
     *  (ignored: the earlier url stays), as human-readable warnings. */
    conflicts: string[]
}

/** The ladder, lowest precedence first. Mirrors pi-mcp-adapter's documented order. */
export function ladderPaths(cwd: string): string[] {
    return [
        join(homedir(), ".config", "mcp", "mcp.json"),
        join(homedir(), ".agents", "mcp.json"),
        join(homedir(), ".agents", "mcp", "mcp.json"),
        join(agentDir(), "mcp.json"),
        join(cwd, ".mcp.json"),
        join(cwd, ".pi", "mcp.json"),
    ]
}

/** Origin (scheme://host:port) of a URL string, or undefined when unparseable. */
function origin(url: string): string | undefined {
    try {
        return new URL(url).origin
    } catch {
        return undefined
    }
}

function isRecord(v: unknown): v is Record<string, unknown> {
    return typeof v === "object" && v !== null && !Array.isArray(v)
}

function stringArray(v: unknown): string[] | undefined {
    return Array.isArray(v) && v.every((x) => typeof x === "string") ? (v as string[]) : undefined
}

/** Recognize "our" entry: explicit name, explicit marker, or url origin match. */
export function isCombinerEntry(
    name: string,
    entry: Record<string, unknown>,
    combinerOrigin: string | undefined,
): boolean {
    if (name === "mcp-combiner") return true
    if (entry["x-combiner"] === true) return true
    const url = typeof entry.url === "string" ? entry.url : undefined
    if (url && combinerOrigin && origin(url) === combinerOrigin) return true
    return false
}

/** Parse one file's contribution: the combiner entry (if recognized), merged onto
 *  *inherited* (what earlier ladder layers set), plus the other server names. */
function readOne(
    path: string,
    combinerOrigin: string | undefined,
    inherited: CombinerEntry | undefined,
    conflicts: string[] = [],
): { entry?: CombinerEntry; others: string[] } {
    let doc: unknown
    try {
        doc = JSON.parse(readFileSync(path, "utf8"))
    } catch {
        return { others: [] } // absent or malformed → contributes nothing
    }
    if (!isRecord(doc)) return { others: [] }
    const servers = doc.mcpServers ?? doc["mcp-servers"]
    if (!isRecord(servers)) return { others: [] }

    let entry: CombinerEntry | undefined
    const others: string[] = []
    for (const [name, raw] of Object.entries(servers)) {
        if (!isRecord(raw)) continue
        if (isCombinerEntry(name, raw, combinerOrigin)) {
            // A later layer (a later file, or a later entry in this one) overrides
            // only what it sets and inherits the rest, like pi's own project
            // entries: a project or worktree file can just switch servers off.
            // Deny lists add up (a layer can only disable more); an allow list
            // replaces the inherited one (it is a complete statement, and merging
            // two would widen it).
            const prev = entry ?? inherited
            const block: CombinerBlock = { ...(prev?.combiner ?? {}) }
            const rawBlock = isRecord(raw.combiner) ? raw.combiner : undefined
            if (rawBlock) {
                const serversBlock = isRecord(rawBlock.servers) ? rawBlock.servers : undefined
                if (serversBlock) {
                    const deny = stringArray(serversBlock.deny)
                    const inheritedDeny = block.servers?.deny
                    block.servers = {
                        allow: stringArray(serversBlock.allow) ?? block.servers?.allow,
                        deny: deny
                            ? [...new Set([...(inheritedDeny ?? []), ...deny])]
                            : inheritedDeny,
                    }
                }
                if (typeof rawBlock.exposeResources === "boolean") block.exposeResources = rawBlock.exposeResources
                if (typeof rawBlock.prompts === "boolean") block.prompts = rawBlock.prompts
                if (rawBlock.directTools === "search") block.directTools = "search"
                else if (stringArray(rawBlock.directTools)?.length)
                    block.directTools = stringArray(rawBlock.directTools)
            }
            // Which combiner to use is not a per-layer choice: a later layer that
            // names a different one is ignored (reported), never followed.
            let url = prev?.url
            const rawUrl = typeof raw.url === "string" && raw.url ? raw.url : undefined
            if (rawUrl) {
                if (url && stripUrlToken(rawUrl) !== stripUrlToken(url)) {
                    conflicts.push(`${path}: '${name}' url ${rawUrl} differs from ${url} set earlier; keeping ${url}`)
                } else {
                    url = rawUrl
                }
            }
            entry = {
                url,
                bearerTokenEnv:
                    typeof raw.bearerTokenEnv === "string" && raw.bearerTokenEnv
                        ? raw.bearerTokenEnv
                        : prev?.bearerTokenEnv,
                protocol: asProtocol(raw.protocol) ?? prev?.protocol,
                combiner: Object.keys(block).length ? block : prev?.combiner,
            }
        } else {
            others.push(name)
        }
    }
    return { entry, others }
}

/** Walk the ladder (cwd-relative project files included) and merge. */
export function readLadder(cwd: string, combinerOrigin: string | undefined): LadderResult {
    return readLadderFrom(ladderPaths(cwd), combinerOrigin)
}

/** Merge the given ladder files, earliest first: each file's combiner entry
 *  overrides what it sets and inherits the rest (see readOne). */
export function readLadderFrom(paths: string[], combinerOrigin: string | undefined): LadderResult {
    const out: LadderResult = { entry: {}, otherServers: [], sources: [], conflicts: [] }
    let merged: CombinerEntry | undefined
    for (const path of paths) {
        if (!existsSync(path)) continue
        out.sources.push(path)
        const { entry, others } = readOne(path, combinerOrigin, merged, out.conflicts)
        if (entry) {
            merged = entry
            out.entry = entry
        }
        for (const name of others) if (!out.otherServers.includes(name)) out.otherServers.push(name)
    }
    return out
}

// ── session config resolution ──────────────────────────────────────
// The per-session view of everything the ladder shapes, resolved against a session
// cwd (NOT process.cwd()): worktree subagents and project switches get their own
// project layers (.mcp.json / .pi/mcp.json), while the global layers and env are
// cwd-independent. Computed at factory time as a pre-session default, re-resolved
// at every session_start with ctx.cwd.

export type SessionConfig = {
    /** Token-stripped base URL incl. /mcp. */
    baseUrl: string
    bearerTokenEnv: string | undefined
    /** Explicit token from the configured URL path (user override), if any. */
    urlToken: string | undefined
    serverFilter: ServerFilter | undefined
    directSpec: DirectToolsSpec | undefined
    /** The MCP revision to speak to the combiner (env > settings > mcp.json > auto). */
    protocol: CombinerProtocol
    entry: CombinerEntry
    otherServers: string[]
    sources: string[]
    conflicts: string[]
}

export type ResolveSessionConfigOptions = {
    /** Session working directory (project layers read from here). */
    cwd: string
    /** Explicit env URL (host-owned or PI_MCP_COMBINER_URL), highest precedence. */
    envUrl: string | undefined
    /** Settings-file URL, next precedence. */
    settingsUrl: string | undefined
    /** PI_MCP_COMBINER_PROTOCOL, highest precedence for the protocol. */
    envProtocol?: CombinerProtocol
    /** The settings file's `protocol`, next. */
    settingsProtocol?: CombinerProtocol
    /** Serve-side default (host:port/mcp) for origin matching and the fallback. */
    defaultUrl: string
}

/** Extract an explicit /mcp/<token> path token from a URL, if present. */
export function urlTokenOf(url: string): string | undefined {
    const m = url.match(/\/mcp\/([^/?#]+)/)
    return m?.[1]
}

/** Normalize a URL back to bare /mcp (strip any token path). */
export function stripUrlToken(url: string): string {
    return url.replace(/(\/mcp)\/[^/?#]+/, "$1")
}

function originOf(url: string): string | undefined {
    try {
        return new URL(url).origin
    } catch {
        return undefined
    }
}

/** Resolve the full per-session config. Pure — no env or settings reads inside. */
export function resolveSessionConfig(opts: ResolveSessionConfigOptions): SessionConfig {
    const ladder = readLadder(opts.cwd, originOf(opts.defaultUrl))
    const url = opts.envUrl ?? opts.settingsUrl ?? ladder.entry.url ?? opts.defaultUrl
    return {
        baseUrl: stripUrlToken(url),
        bearerTokenEnv: ladder.entry.bearerTokenEnv,
        urlToken: urlTokenOf(url),
        serverFilter: ladder.entry.combiner?.servers,
        directSpec: ladder.entry.combiner?.directTools,
        protocol: opts.envProtocol ?? opts.settingsProtocol ?? ladder.entry.protocol ?? "auto",
        entry: ladder.entry,
        otherServers: ladder.otherServers,
        sources: ladder.sources,
        conflicts: ladder.conflicts,
    }
}
