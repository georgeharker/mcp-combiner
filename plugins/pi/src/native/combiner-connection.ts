// NATIVE CONNECTION : the combiner MCP client rebuilt
// on @earendil-works/pi-mcp (peer dependency on pi's own published MCP package) so the
// connection is OURS and therefore the elicitation capability is OURS to declare:
//
//     capabilities: { elicitation: {} }          // advertised, because we CAN answer
//     client.setRequestHandler("elicitation/create", …)   // elicitation.ts bridge
//
// Everything else falls through to pi-mcp: transports, reconnection of dropped SSE
// streams, protocol negotiation, tool/resource listing with pagination, roots. We add
// only what the combiner needs on top: the per-Pi-session grouping token in the URL
// path, the optional inbound bearer, tools/prompts/resources caches, one stale-session
// retry, and the widget log-notification tap.
//
// CONTRACT: this class implements client/types.ts's CombinerConnection interface, so
// every surface (prompts.ts, resources.ts, footer.ts, panel.ts, control.ts) types
// against the interface, not against this file. The model-facing difference in native
// mode is registration: see native/tool-surface.ts — tools are declared to pi NATIVELY
// (pi.registerTool with exposure/namespace/annotations), and the mcp() router
// (createMcpTool in index.ts) ALSO rides this same connection — there is no script tool.
//
// Why instantiate instead of wrapping: pi's built-in MCP extension owns its client
// instances privately; no hook reaches them (verified 0.99→1.0). Owning the connection
// is the only sanctioned way to advertise elicitation today. The two-switch upstream
// design (per-server config + handler-availability negotiation) remains the ecosystem
// endgame; this class is what the extension ships until and after that lands.

import { AsyncLocalStorage } from "node:async_hooks"
import { appendFileSync } from "node:fs"
import { basename } from "node:path"
import { pathToFileURL } from "node:url"
import {
    McpClient,
    McpConnectionClosedError,
    McpSessionExpiredError,
    McpTimeoutError,
    StreamableHttpTransport,
    type CallToolResult,
    type McpRequestOptions,
    type McpTransport,
} from "@earendil-works/pi-mcp"
import { handleElicitation, type ElicitResponse, type ElicitUi } from "../client/elicitation.js"
import { DEFAULT_SAMPLING, handleSampling, type SamplingDeps, type SamplingSettings } from "../client/sampling.js"
import { DEFAULT_PROJECT_FILES } from "../client/project-config.js"

/** The tool a request is running for: a stateless-revision input request
 *  (sampling, say) is answered inside its call, so the dialog can name it. */
const runningTool = new AsyncLocalStorage<string>()
const SAMPLING_ORDER = ["no", "ask", "yes"] as const

/** The narrower of two sampling policies (mode and context). */
function narrowSampling(
    a: { mode: "yes" | "ask" | "no"; context: boolean },
    b: { mode: "yes" | "ask" | "no"; context: boolean },
): { mode: "yes" | "ask" | "no"; context: boolean } {
    const mode = SAMPLING_ORDER[Math.min(SAMPLING_ORDER.indexOf(a.mode), SAMPLING_ORDER.indexOf(b.mode))]
    return { mode, context: a.context && b.context }
}

/** _meta key the combiner names the asking upstream under (handshake asks). */
const SERVER_META_KEY = "com.georgeharker.mcp-combiner/server"
import type { CombinerConnection } from "../client/types.js"
import type { ServerFilter } from "../client/config-ladder.js"

// ── shared contracts (kept aligned with client/connection.ts by the callers) ────────

export type LogFn = (level: "info" | "warn" | "error", message: string) => void

export type ResolvedConnection = {
    /** Base URL including /mcp, WITHOUT any token path (e.g. http://127.0.0.1:9741/mcp). */
    baseUrl: string
    /** Env var holding the inbound bearer token (read at connect time), if any. */
    bearerTokenEnv?: string
    /** Explicit token already present in the configured URL path (user override). */
    urlToken?: string
    /** MCP revision: "auto" (2026-07-28 if the combiner offers it, else the
     *  handshake), "stateless" (2026-07-28 only), or "stateful" (the handshake
     *  only). Default "auto". */
    protocol?: "auto" | "stateful" | "stateless"
}

export type ConnectionState = "disconnected" | "connecting" | "connected" | "failed"

export type ToolSummary = {
    name: string
    description?: string
    inputSchema?: unknown
    /** JSON Schema of the tool's structured content, carried straight to pi ≥ 1.2's
     *  registerTool(outputSchema) so codemode scripts resolve the structured value.
     *  Optional so 0.99.x hosts and schema-less upstreams leave it undefined. */
    outputSchema?: unknown
    /** MCP tool annotations, carried straight through to pi.registerTool so pi's
     *  permission extensions can classify calls. */
    annotations?: ToolAnnotationsSummary
}
export type ToolAnnotationsSummary = {
    readOnlyHint?: boolean
    destructiveHint?: boolean
    idempotentHint?: boolean
    openWorldHint?: boolean
}

export type PromptArgument = { name: string; description?: string; required?: boolean }
export type PromptSummary = { name: string; title?: string; description?: string; arguments?: PromptArgument[] }
export type ResourceSummary = {
    uri: string
    name?: string
    description?: string
    mimeType?: string
    _meta?: Record<string, unknown>
}

export type ConnectionHooks = {
    onToolsChanged?: () => void
    onStateChange?: (state: ConnectionState) => void
    onWidgetUrl?: (url: string) => void
}

// pi-mcp doesn't (yet) export an ElicitResult type — shapes are protocol-stable:
// accept/decline/cancel with an optional content record. Tracked as a tiny upstream
// export PR candidate.
export type ElicitResult = ElicitResponse


// Debug logging is OPT-IN (env PI_MCP_COMBINER_NC_DBG=1): it writes tool names, session
// ids and error text to /tmp/pi-combiner-dbg.log. Ships disabled — never on by default.
const ncDbgEnabled = process.env.PI_MCP_COMBINER_NC_DBG === "1"
function ncDbg(s: string): void {
    if (!ncDbgEnabled) return
    try {
        appendFileSync("/tmp/pi-combiner-dbg.log", `${new Date().toISOString()} ${s}\n`)
    } catch {
        // debug only
    }
}

// Keep in sync with plugins/pi/package.json "version": scripts/bump-version.sh stamps
// this line alongside the package files (the string is what this client declares).
const CLIENT_INFO = { name: "pi-mcp-combiner", version: "0.28.1-dev.1" }
const CONNECT_TIMEOUT_MS = 8_000

/** Retry schedule for a REFUSED connect (nothing listening on the port yet). The
 *  combiner's launcher, `sharedserver use`, returns once the process is launched,
 *  not once it listens, and a combiner another client launched a moment ago may
 *  still be booting. So a refused connect right after an attach is expected, and
 *  this retry is what waits for the port. Backoff doubles from `firstMs` to `maxMs`
 *  within `budgetMs` until the first successful connect; after that, a refused
 *  connect means the combiner went away (a restart, or it's down), so callers (tool
 *  calls, footer refreshes) wait `reconnectBudgetMs`: long enough to ride out a
 *  restart (a combiner mounts every server before it listens, which can take
 *  several seconds), so a restart doesn't surface as a failure. A call made while
 *  the combiner is really down therefore waits that long before failing. Other
 *  errors (timeouts, HTTP errors) are not retried here. */
export type ConnectRetry = { budgetMs: number; reconnectBudgetMs: number; firstMs: number; maxMs: number }
const DEFAULT_CONNECT_RETRY: ConnectRetry = { budgetMs: 15_000, reconnectBudgetMs: 15_000, firstMs: 100, maxMs: 1_000 }

/** Staying connected on its own (setAutoReconnect): after a dropped connection,
 *  reconnect after `dropMs`, doubling to `dropMaxMs` while connections keep dropping
 *  within `stableMs` of connecting (a combiner that accepts and then closes must not
 *  be hammered). After a failed connect, try again in the background after
 *  `failMs`, doubling to `failMaxMs`, until it succeeds or the connection is closed. */
export type AutoReconnect = { dropMs: number; dropMaxMs: number; stableMs: number; failMs: number; failMaxMs: number }
const DEFAULT_AUTO_RECONNECT: AutoReconnect = {
    dropMs: 500,
    dropMaxMs: 30_000,
    stableMs: 10_000,
    failMs: 1_000,
    failMaxMs: 10_000,
}

/** The liveness check's answer (NativeCombinerConnection.setLivenessCheck). */
export type Liveness = "alive" | "gone" | "relaunched"

/** True for a connect refused at the socket (Node's fetch: TypeError "fetch failed"
 *  whose cause chain carries code ECONNREFUSED). */
export function isConnectionRefused(e: unknown): boolean {
    let cur: unknown = e
    for (let depth = 0; depth < 5 && typeof cur === "object" && cur !== null; depth++) {
        if ((cur as { code?: unknown }).code === "ECONNREFUSED") return true
        cur = (cur as { cause?: unknown }).cause
    }
    return false
}

/** setTimeout as a promise, unref'd so a pending retry never holds pi open. */
function sleep(ms: number): Promise<void> {
    return new Promise((resolve) => {
        const t = setTimeout(resolve, ms)
        t.unref?.()
    })
}
const LIST_CACHE_MS = 5_000

function isRecord(v: unknown): v is Record<string, unknown> {
    return typeof v === "object" && v !== null && !Array.isArray(v)
}

/** Build the tokened endpoint URL: <origin>/mcp/<token> (identical to client/connection.ts). */
/** The text of a `notifications/message` log: its `data` as a string, or the
 *  `msg` of the `{msg, extra}` object fastmcp 4's `ctx.info()` sends. */
export function logMessageText(params: unknown): string | undefined {
    const data = isRecord(params) ? params.data : undefined
    if (typeof data === "string") return data
    if (isRecord(data) && typeof data.msg === "string") return data.msg
    return undefined
}

/** Whether the MCP server at *url* offers the 2026-07-28 revision: one
 *  `server/discover` POST, bounded by *timeoutMs*. A definite answer only when the
 *  server answered: true when it lists 2026-07-28, false when it refuses discover
 *  (4xx other than 401/403/408/429) or lists only the handshake. `undefined` when
 *  it couldn't say (not listening yet, a timeout, auth, a 5xx, an unreadable
 *  body): the caller asks again later instead of remembering "no". */
export async function offers2026(
    url: URL,
    bearer: string | undefined,
    timeoutMs = 3_000,
): Promise<boolean | undefined> {
    try {
        const r = await fetch(url, {
            method: "POST",
            headers: {
                "content-type": "application/json",
                accept: "application/json, text/event-stream",
                "mcp-protocol-version": "2026-07-28",
                "mcp-method": "server/discover",
                ...(bearer ? { authorization: `Bearer ${bearer}` } : {}),
            },
            // 2026-07-28 requests carry the client's envelope in params._meta.
            body: JSON.stringify({
                jsonrpc: "2.0",
                id: 1,
                method: "server/discover",
                params: {
                    _meta: {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientInfo": { name: CLIENT_INFO.name, version: CLIENT_INFO.version },
                        "io.modelcontextprotocol/clientCapabilities": {},
                    },
                },
            }),
            signal: AbortSignal.timeout(timeoutMs),
        })
        if (!r.ok) {
            const transient = r.status >= 500 || [401, 403, 408, 429].includes(r.status)
            return transient ? undefined : false
        }
        const text = await r.text()
        // A JSON body, or SSE ("data: {...}" lines).
        const json = text.trimStart().startsWith("{")
            ? text
            : text.split("\n").find((l) => l.startsWith("data:"))?.slice(5) ?? ""
        const versions = (JSON.parse(json) as { result?: { supportedVersions?: unknown } }).result?.supportedVersions
        if (!Array.isArray(versions)) return undefined
        return versions.includes("2026-07-28")
    } catch {
        return undefined
    }
}

/** A failure that says nothing about the protocol (the network, a timeout,
 *  auth): no reason to stop trying 2026-07-28 with this combiner. */
function isTransientFailure(e: unknown): boolean {
    if (isConnectionRefused(e)) return true
    const text = String(e instanceof Error ? `${e.name} ${e.message}` : e)
    return /timeout|timed out|abort|fetch failed|ECONNRESET|socket hang up|\b(401|403|408|429|5\d\d)\b/i.test(text)
}

export function tokenedUrl(baseUrl: string, token: string): string {
    try {
        const u = new URL(baseUrl)
        const path = u.pathname.replace(/\/mcp(?:\/[^/]*)*\/?$/, "/mcp")
        u.pathname = `${path.replace(/\/$/, "")}/${encodeURIComponent(token)}`
        return u.toString()
    } catch {
        return baseUrl
    }
}

export class NativeCombinerConnection implements CombinerConnection {
    private conn: ResolvedConnection
    private readonly log: LogFn
    private elicitUi: ElicitUi = { hasUI: false }
    /** The session's working folder, offered to servers as the chat's root. */
    private rootDir: string | undefined
    /** Sampling: settings (fixed at load: they decide the declared capability)
     *  and the session's model access (bound at session_start). */
    private samplingSettings: SamplingSettings = DEFAULT_SAMPLING
    private samplingDeps: Omit<SamplingDeps, "settings"> | undefined
    private token: string | undefined
    private client: McpClient | undefined
    /** Bumped by every reset: in-flight connects check it before publishing a client
     *  (a connect that started before the reset must never win the publish race). */
    private generation = 0
    private connecting: Promise<McpClient> | undefined
    private tools: ToolSummary[] | undefined
    private toolsFetchedAt = 0
    private prompts: PromptSummary[] | undefined
    private promptsFetchedAt = 0
    private resources: ResourceSummary[] | undefined
    private resourcesFetchedAt = 0
    /** Bumped whenever the resource list may have changed (list_changed, reconnect). */
    private resourcesEpoch = 0
    private resourcesFetchedEpoch = -1
    private resourcesInflight: Promise<ResourceSummary[]> | undefined
    private hooks: ConnectionHooks = {}
    state: ConnectionState = "disconnected"
    lastError: string | undefined

    /** Test seam: build the transport for one connect (defaults to
     *  StreamableHttpTransport). Injection lets tests drive the connection over an
     *  in-memory pair instead of HTTP. */
    private readonly transportFactory: ((url: URL) => McpTransport) | undefined
    private readonly retry: ConnectRetry
    /** Resolved once the combiner has been attached (launched, or found running).
     *  Every connect waits on it, so a connect never races the launch. Unset when
     *  someone else owns the combiner (host-owned / unmanaged): nothing to wait for. */
    private startGate: Promise<void> | undefined
    /** Between refused-connect retries (CombinerProcess.onRefused): "alive" keeps
     *  retrying; "gone" stops now instead of waiting out the budget; "relaunched"
     *  (a dead combiner was respawned) keeps retrying with the cold-start budget. */
    private livenessCheck: (() => Promise<Liveness>) | undefined
    /** Set by the first successful connect; switches refused-connect retries to the
     *  short reconnect budget (see ConnectRetry). */
    private everConnected = false
    /** Auto-reconnect (see AutoReconnect): off until setAutoReconnect(); `closed`
     *  (close()) stops it for good. */
    private auto: AutoReconnect | undefined
    private closed = false
    private reconnectTimer: ReturnType<typeof setTimeout> | undefined
    private dropDelayMs = 0
    private failDelayMs = 0
    private connectedAt = 0
    /** Consecutive failed connects: only the first of an outage is reported. */
    private failStreak = 0

    constructor(
        conn: ResolvedConnection,
        log: LogFn,
        opts?: { transportFactory?: (url: URL) => McpTransport; retry?: ConnectRetry; autoReconnect?: AutoReconnect },
    ) {
        this.conn = conn
        this.log = log
        this.transportFactory = opts?.transportFactory
        this.retry = opts?.retry ?? DEFAULT_CONNECT_RETRY
        this.autoDefaults = opts?.autoReconnect ?? DEFAULT_AUTO_RECONNECT
    }
    private readonly autoDefaults: AutoReconnect

    /** Keep this connection up on its own: reconnect after a drop, and retry a failed
     *  connect in the background (see AutoReconnect). index.ts turns it on per
     *  extension instance; close() turns it off for good. */
    setAutoReconnect(on: boolean): void {
        this.auto = on ? this.autoDefaults : undefined
        if (!on) this.clearReconnectTimer()
    }

    /** Reconnect now, e.g. because the combiner process went away (CombinerProcess's
     *  watch). A connect already in progress is left alone: its refused-connect
     *  retry asks the same questions, and a reset would throw away its budget. */
    reconnect(reason: string): void {
        if (this.closed || this.state === "connecting") return
        void this.reset(reason).then(() => {
            if (!this.closed) void this.ensureConnected().catch(() => undefined)
        })
    }

    /** The user's "connect now" (/mcp-combiner connect): skip any background
     *  backoff and connect right away, with the cold-start retry budget (the user
     *  may just have started the combiner). Connected already: a no-op. A connect
     *  in progress: wait for it. Resolves to the client, or rejects with the
     *  reason; a failure goes back to background retrying as usual. */
    async connectNow(): Promise<McpClient> {
        if (this.closed) throw new Error("the combiner connection is closed (session ended)")
        if (this.client) return this.client
        if (this.connecting) return this.connecting
        this.clearReconnectTimer()
        this.failDelayMs = 0
        this.dropDelayMs = 0
        this.everConnected = false // the full cold-start budget
        return this.ensureConnected()
    }

    /** Undo close() for a host that reuses the extension instance across sessions
     *  (pi 1.6 doesn't; harmless when nothing was closed). */
    reopen(): void {
        this.closed = false
    }

    /** Session shutdown / reload teardown: stop auto-reconnect for good and drop the
     *  connection. Nothing reconnects this instance afterwards (until reopen()). */
    async close(reason: string): Promise<void> {
        this.closed = true
        this.auto = undefined
        this.clearReconnectTimer()
        await this.reset(reason)
    }

    private clearReconnectTimer(): void {
        if (this.reconnectTimer) clearTimeout(this.reconnectTimer)
        this.reconnectTimer = undefined
    }

    /** Schedule a background reconnect after `delayMs` (one at a time; unref'd). */
    private scheduleReconnect(delayMs: number): void {
        if (!this.auto || this.closed || this.reconnectTimer) return
        this.reconnectTimer = setTimeout(() => {
            this.reconnectTimer = undefined
            if (this.auto && !this.closed) void this.ensureConnected().catch(() => undefined)
        }, delayMs)
        this.reconnectTimer.unref?.()
    }

    /** Make every connect wait for `gate` (the manage half's attach). */
    setStartGate(gate: Promise<void>): void {
        this.startGate = gate
    }

    /** Install the between-retries liveness check (see livenessCheck). */
    setLivenessCheck(check: () => Promise<Liveness>): void {
        this.livenessCheck = check
    }

    setHooks(hooks: ConnectionHooks): void {
        this.hooks = hooks
    }

    /** Effective grouping token for this session (explicit URL token wins). */
    get sessionToken(): string | undefined {
        return this.effectiveToken()
    }

    /** The pi-mcp protocol mode for the next connect: "auto" asks the combiner
     *  (once per combiner URL) and picks 2026-07-28 when it is offered. */
    /** Whether the combiner offers 2026-07-28, as definitely answered during the
     *  current connect (cleared at the start of each one: reconnects re-probe). */
    private discovered = new Map<string, boolean>()
    /** Test seam: the discover probe (default offers2026). */
    probe: ((url: URL, bearer: string | undefined) => Promise<boolean | undefined>) | undefined

    /** A 2026-07-28 connect failed: retry this connect on the handshake. Only a
     *  failure that looks like the protocol itself (not the network, a timeout or
     *  auth) makes that stick for this combiner; otherwise 2026 is tried again
     *  on the next connect. */
    private fallBackToHandshake(e: unknown): boolean {
        if (isConnectionRefused(e)) return false // combiner down: not a protocol problem
        const transient = isTransientFailure(e)
        if (!transient) this.discovered.set(this.conn.baseUrl, false)
        this.log(
            "warn",
            `connecting with MCP 2026-07-28 failed (${e instanceof Error ? e.message : String(e)}); using the handshake` +
                (transient ? " for now" : ""),
        )
        return true
    }
    private async pickProtocol(url: URL, bearer: string | undefined): Promise<"auto" | "2026-07-28"> {
        const mode = this.conn.protocol ?? "auto"
        // "stateless" means only that revision: never falls back.
        if (mode === "stateless") return "2026-07-28"
        if (mode === "stateful") return "auto" // pi-mcp's auto starts with initialize
        let offered = this.discovered.get(this.conn.baseUrl)
        if (offered === undefined) {
            const answer = this.probe
                ? await this.probe(url, bearer)
                : this.transportFactory
                  ? false
                  : await offers2026(url, bearer)
            if (answer === undefined) {
                // No definite answer (the combiner may not be listening yet):
                // handshake for this connect, ask again on the next.
                this.log("info", "couldn't tell whether the combiner offers MCP 2026-07-28; using the handshake for now")
                return "auto"
            }
            offered = answer
            this.discovered.set(this.conn.baseUrl, offered)
            this.log("info", `combiner ${offered ? "offers" : "doesn't offer"} MCP 2026-07-28; using ${offered ? "it" : "the handshake"}`)
        }
        return offered ? "2026-07-28" : "auto"
    }

    /** Bind the UI slice used by elicitation (called from session_start). */
    bindUi(ui: ElicitUi): void {
        this.elicitUi = ui
    }

    /** Set the session's working folder (called from session_start), offered to
     *  servers as the chat's root: a server that reads roots (cribsheet picks its
     *  project from them) then needn't ask. A change is announced to a connected
     *  handshake combiner; on the stateless revision every ask reads it fresh. */
    setRoot(dir: string): void {
        if (dir === this.rootDir) return
        const changed = this.rootDir !== undefined
        this.rootDir = dir
        if (changed && this.client) {
            void this.client.notify("notifications/roots/list_changed").catch(() => {})
        }
    }

    /** The chat's sampling policy, as the combiner reported it (the narrower of
     *  its root policy and the project's): yes -> answer without asking, ask ->
     *  confirm, no -> refuse (the combiner refuses first). *model* is the Pi
     *  setting naming which model to sample with. */
    setSamplingPolicy(policy: { mode: "yes" | "ask" | "no"; context: boolean }, model?: string): void {
        const approval = policy.mode === "yes" ? "auto" : policy.mode === "no" ? "off" : "ask"
        this.samplingSettings = { approval, context: policy.context, ...(model ? { model } : {}) }
    }

    /** The session's model access for sampling (called from session_start). */
    bindSampling(deps: Omit<SamplingDeps, "settings">): void {
        this.samplingDeps = deps
    }

    /** Always declared: the combiner's policy decides per chat whether a
     *  request reaches us at all, and with context or not. */
    private samplingCapability(): Record<string, unknown> {
        return { context: {}, tools: {} }
    }

    private async answerSampling(raw: unknown, signal: AbortSignal): Promise<Record<string, unknown>> {
        const deps = this.samplingDeps
        if (!deps) throw new Error("sampling isn't available yet (no session)")
        const meta = isRecord(raw) && isRecord(raw._meta) ? raw._meta : undefined
        const server = typeof meta?.[SERVER_META_KEY] === "string" ? (meta[SERVER_META_KEY] as string) : undefined
        const tool = runningTool.getStore()
        const asker = server ? `'${server}'` : tool ? `the server running ${tool}` : undefined
        return handleSampling(raw, asker, { ...deps, settings: this.samplingSettings }, signal)
    }

    private roots(): { uri: string; name: string }[] {
        const dir = this.rootDir
        return dir ? [{ uri: pathToFileURL(dir).href, name: basename(dir) || dir }] : []
    }

    /** Swap connection inputs (base URL / bearer env); drops the client when changed. */
    rebind(conn: ResolvedConnection): boolean {
        if (
            conn.baseUrl === this.conn.baseUrl &&
            conn.bearerTokenEnv === this.conn.bearerTokenEnv &&
            conn.urlToken === this.conn.urlToken &&
            (conn.protocol ?? "auto") === (this.conn.protocol ?? "auto")
        ) {
            return false
        }
        this.conn = conn
        // A different combiner: the first-connect budget and a fresh outage record.
        this.everConnected = false
        this.failStreak = 0
        this.failDelayMs = 0
        this.dropDelayMs = 0
        void this.reset("connection rebound (session config changed)")
        return true
    }

    /** Set the grouping token for this session; resets any open connection. */
    setToken(token: string): void {
        if (this.token === token) return
        this.token = token
        void this.reset("token changed")
    }

    /** Wait for the attach, then connect, retrying a REFUSED connect on the
     *  ConnectRetry schedule. Stops retrying when the budget is spent, a reset
     *  supersedes this connect, or the liveness check says the combiner is gone;
     *  the last error is rethrown for ensureConnected's failure path. */
    private async connectWithRetry(attempt: () => Promise<McpClient>, genAtStart: number): Promise<McpClient> {
        if (this.startGate) await this.startGate
        // A reset while we waited at the gate (token or config changed) makes this
        // connect stale: don't open a session for the old token.
        if (this.generation !== genAtStart) throw new Error("connect superseded by a connection reset (token/config changed)")
        let deadline = Date.now() + (this.everConnected ? this.retry.reconnectBudgetMs : this.retry.budgetMs)
        let extended = false
        let delay = this.retry.firstMs
        let announced = false
        for (;;) {
            try {
                const client = await attempt()
                this.everConnected = true
                this.connectedAt = Date.now()
                this.failDelayMs = 0
                if (this.failStreak > 0) this.log("info", `combiner reachable again at ${this.conn.baseUrl}`)
                this.failStreak = 0
                return client
            } catch (e) {
                if (!isConnectionRefused(e) || this.generation !== genAtStart) throw e
                // A failing check counts as alive: it must never stop a retry that would work.
                const liveness = this.livenessCheck ? await this.livenessCheck().catch((): Liveness => "alive") : "alive"
                if (liveness === "gone") throw e
                if (liveness === "relaunched" && !extended) {
                    deadline = Date.now() + this.retry.budgetMs // a cold start again
                    extended = true
                }
                if (Date.now() + delay > deadline) throw e
                if (!announced && this.failStreak === 0) {
                    announced = true
                    this.log(
                        "info",
                        `combiner not listening at ${this.conn.baseUrl}; retrying for up to ${Math.round((deadline - Date.now()) / 1000)} s`,
                    )
                }
                await sleep(delay)
                if (this.generation !== genAtStart) throw e
                delay = Math.min(delay * 2, this.retry.maxMs)
            }
        }
    }

    /** Drop the connection + caches (session reset / shutdown). Never throws. */
    async reset(reason: string): Promise<void> {
        this.generation++
        const client = this.client
        this.client = undefined
        this.connecting = undefined
        this.tools = undefined
        this.prompts = undefined
        this.resources = undefined
        this.resourcesEpoch++
        this.resourcesInflight = undefined
        this.state = "disconnected"
        try {
            await client?.close()
        } catch {
            // best-effort
        }
        if (reason) this.log("info", `connection reset (${reason})`)
    }

    private effectiveToken(): string | undefined {
        return this.conn.urlToken ?? this.token
    }

    /** Connect (idempotent, single-flight). THE elicitation-relevant site: the
     *  capability + request handler live HERE, on a client we own. */
    async ensureConnected(): Promise<McpClient> {
        if (this.closed) throw new Error("the combiner connection is closed (session ended)")
        if (this.client) return this.client
        if (this.connecting) return this.connecting

        const token = this.effectiveToken()
        if (!token) throw new Error("no grouping token set (session not started)")
        const endpoint = tokenedUrl(this.conn.baseUrl, token)
        let url: URL
        try {
            url = new URL(endpoint)
        } catch {
            throw new Error(`combiner URL "${endpoint}" is not parseable; set a valid url (…/mcp) in settings or mcp.json`)
        }
        const bearer = this.conn.bearerTokenEnv ? process.env[this.conn.bearerTokenEnv] : undefined

        // Every new connection asks again (the combiner may have restarted with
        // another clientProtocol); retries within this connect reuse an answer.
        this.discovered.delete(this.conn.baseUrl)
        this.state = "connecting"
        const genAtStart = this.generation
        const attempt = async (): Promise<McpClient> => {
            const protocol = await this.pickProtocol(url, bearer)
            try {
                return await attemptWith(protocol)
            } catch (e) {
                // "auto" is both: a 2026 connect that fails is retried at once on the
                // handshake. A forced "stateless" fails as is.
                const mode = this.conn.protocol ?? "auto"
                if (
                    mode === "auto" &&
                    protocol === "2026-07-28" &&
                    this.generation === genAtStart &&
                    this.fallBackToHandshake(e)
                )
                    return attemptWith("auto")
                throw e
            }
        }
        const attemptWith = async (protocol: "auto" | "2026-07-28"): Promise<McpClient> => {
            const client = new McpClient({
                name: CLIENT_INFO.name,
                version: CLIENT_INFO.version,
                // Advertised elicitation — the combiner's permission gate depends on it,
                // and our handler below CAN answer (decline when no dialog UI exists).
                // Roots: the session's working folder (setRoot), asked by servers
                // that scope to a project; listChanged because session_start can
                // move it.
                capabilities: {
                    elicitation: {},
                    roots: { listChanged: true },
                    sampling: this.samplingCapability(),
                },
                roots: () => this.roots(),
                // Widget holds keep a call in flight up to MCP_COMBINER_UI_HOLD_TIMEOUT
                // (default 50s combiner-side); 90s headroom so the native call outlives it.
                requestTimeoutMs: 90_000,
                // "2026-07-28" speaks the stateless revision (opt-in; the combiner must
                // offer it); "auto" starts with initialize, which the combiner accepts.
                protocol,
                // On 2026-07-28 a server sends log messages only for requests that
                // name a level. The widget hold announces its UI URL as an info log
                // mid-call (onWidgetUrl), so ask for info and up.
                logLevel: "info",
            })

            client.setRequestHandler(
                "elicitation/create",
                async (raw: unknown, { signal }: { signal: AbortSignal }): Promise<ElicitResult> => {
                    const params = isRecord(raw) ? raw : undefined
                    const message = typeof params?.message === "string" ? params.message : undefined
                    const requestedSchema = isRecord(params?.requestedSchema) ? params?.requestedSchema : undefined
                    if (!message && !requestedSchema) return { action: "decline" }
                    const result = await handleElicitation({ message, requestedSchema }, this.elicitUi, signal)
                    return result as ElicitResult
                },
            )

            client.setRequestHandler("sampling/createMessage", (raw: unknown, { signal }: { signal: AbortSignal }) =>
                this.answerSampling(raw, signal),
            )

            // pi-mcp's onNotification listeners receive the notification PARAMS directly
            // (not the raw envelope) — params shape for notifications/message is
            // { level, logger, data }.
            client.onNotification("notifications/tools/list_changed", () => {
                this.tools = undefined
                this.prompts = undefined
                this.resources = undefined
                this.resourcesEpoch++
                this.resourcesInflight = undefined
                try {
                    this.hooks.onToolsChanged?.()
                } catch {
                    // hook errors must never break the notification path
                }
            })
            client.onNotification("notifications/resources/list_changed", () => {
                this.resources = undefined
                this.resourcesEpoch++
                this.resourcesInflight = undefined
                try {
                    this.hooks.onToolsChanged?.()
                } catch {
                    // hook errors must never break the notification path
                }
            })
            // Widget hold announces its UI URL via a log notification mid-flight.
            client.onNotification("notifications/message", (params: unknown) => {
                const data = logMessageText(params)
                if (data === undefined) return
                const m = data.match(/Interactive UI ready: (\S+)/)
                if (m) {
                    try {
                        this.hooks.onWidgetUrl?.(m[1])
                    } catch {
                        // hook errors must never break the notification path
                    }
                }
            })
            client.onClose(() => {
                if (this.client === client) {
                    this.client = undefined
                    this.state = "disconnected"
                    this.hooks.onStateChange?.(this.state)
                    // A genuine drop (a reset clears this.client first, so it never gets
                    // here): reconnect on our own, backing off while drops come quickly.
                    if (this.auto) {
                        const quick = Date.now() - this.connectedAt < this.auto.stableMs
                        this.dropDelayMs = quick && this.dropDelayMs
                            ? Math.min(this.dropDelayMs * 2, this.auto.dropMaxMs)
                            : this.auto.dropMs
                        this.scheduleReconnect(this.dropDelayMs)
                    }
                }
            })

            const transport = this.transportFactory
                ? this.transportFactory(url)
                : new StreamableHttpTransport({
                      url,
                      authProvider: bearer ? { token: async () => bearer } : undefined,
                  })
            let timer: ReturnType<typeof setTimeout> | undefined
            const connectP = client.connect(transport)
            const settle = connectP.then((r) => r)
            // Late rejections (close beats connect, timeout raced a slow success) must
            // not become unhandled rejections — pi crashes on those.
            settle.catch(() => undefined)
            try {
                await Promise.race([
                    settle,
                    new Promise((_, reject) => {
                        // Stored so `finally` clears it, and unref'd: a pending
                        // timeout must never keep pi's process alive (it held
                        // pi open for 8s after every connect when unstored).
                        timer = setTimeout(
                            () => reject(new Error(`connect timeout after ${CONNECT_TIMEOUT_MS}ms`)),
                            CONNECT_TIMEOUT_MS,
                        )
                        timer.unref?.()
                    }),
                ])
            } catch (e) {
                // The client may STILL complete its connect after this failure (the
                // timeout raced a slow success): close it best-effort, non-blocking, so
                // no untracked SSE stream/handlers compete for the token's elicitation
                // routing (the zombie class the reload teardown also guards).
                void client.close().catch(() => undefined)
                throw e
            } finally {
                if (timer) clearTimeout(timer)
            }

            if (this.generation !== genAtStart) {
                // A reset() (setToken/rebind/session switch) ran while this connect was
                // in flight: never publish the laggard — it would resurrect the old
                // token/routing the reset just dropped. Close it; the NEXT
                // ensureConnected builds its own.
                void client.close().catch(() => undefined)
                throw new Error("connect superseded by a connection reset (token/config changed)")
            }

            // "stateful" is the handshake only. pi-mcp has no such mode: its
            // "auto" falls back to the stateless revision when initialize is
            // refused (a combiner with clientProtocol "stateless"), so check what
            // was negotiated and refuse it rather than quietly speaking 2026.
            if ((this.conn.protocol ?? "auto") === "stateful" && client.protocolVersion === "2026-07-28") {
                void client.close().catch(() => undefined)
                throw new Error(
                    'protocol is "stateful" (the handshake only), but this combiner speaks only the ' +
                        'stateless revision (clientProtocol "stateless"); set protocol to "auto" or "stateless"',
                )
            }

            this.client = client
            // SAFETY: pi-mcp's McpClient session id lives only on concrete internals —
            // the casts read it for debug output only; unknown means "unexposed".
            ncDbg(
                `ensureConnected: CONNECTED session=${(client as unknown as { sessionId?: string }).sessionId ?? "?"} state=${(client as unknown as { transport?: { sessionId?: string } }).transport?.sessionId ?? "?"}`,
            )
            this.state = "connected"
            this.lastError = undefined
            // Catch-up after (re)connect — same rationale as client/connection.ts:
            // MCP notifications are lossy for disconnected clients, so re-sync every
            // surface the moment the stream is live again. Idempotent upstream.
            try {
                this.hooks.onToolsChanged?.()
            } catch {
                // hook errors must never break the connect path
            }
            this.hooks.onStateChange?.(this.state)
            return client
        }
        const connectPromise = this.connectWithRetry(attempt, genAtStart)
        this.connecting = connectPromise

        try {
            return await connectPromise
        } catch (e) {
            const superseded = this.generation !== genAtStart
            if (!superseded) {
                this.state = "failed"
                this.lastError = e instanceof Error ? e.message : String(e)
                this.failStreak++
                // Once per outage: background retries must not repeat the warning.
                if (this.failStreak === 1) this.log("warn", `combiner connect failed (${this.lastError})`)
                this.hooks.onStateChange?.(this.state)
                if (this.auto) {
                    this.failDelayMs = this.failDelayMs
                        ? Math.min(this.failDelayMs * 2, this.auto.failMaxMs)
                        : this.auto.failMs
                    this.scheduleReconnect(this.failDelayMs)
                }
            }
            throw superseded
                ? e
                : new Error(`cannot reach the combiner at ${this.conn.baseUrl}: ${this.lastError} — the combiner may have restarted; this call did not run and is safe to retry (carried state: grants, filters, parked sessions survives restarts)`)
        } finally {
            // Identity check: a reset + newer connect may have repopulated
            // this.connecting while we awaited — never wipe the newer single-flight.
            if (this.connecting === connectPromise) this.connecting = undefined
        }
    }

    /** One-shot stale-session retry shared by EVERY request method — a combiner
     *  bounce invalidates the transport session, and the first operation to notice
     *  can be any of them (the router's listTools lookup runs BEFORE callTool;
     *  without this it surfaced raw McpSessionExpiredError and never reset the
     *  client, wedging the connection until reload).
     *  Classification is TYPE-based over pi-mcp's exported taxonomy; the message
     *  regex remains only as a belt for raw transport failures pi-mcp does not wrap
     *  (e.g. fetch failed). callTool passes retryStaleOnly: only
     *  McpSessionExpiredError — which the server raises BEFORE executing anything —
     *  may trigger an automatic re-run there. */
    private async withStaleRetry<T>(
        label: string,
        op: (client: McpClient) => Promise<T>,
        opts?: { retryStaleOnly?: boolean },
    ): Promise<T> {
        const client = await this.ensureConnected()
        try {
            return await op(client)
        } catch (e) {
            const msg = e instanceof Error ? e.message : String(e)
            const staleOnly = opts?.retryStaleOnly === true
            const stale =
                e instanceof McpSessionExpiredError ||
                (!staleOnly &&
                    (e instanceof McpConnectionClosedError ||
                        e instanceof McpTimeoutError ||
                        /404|stale|session|not found|closed|fetch failed|illegal/i.test(msg)))
            if (!stale) throw e
            ncDbg(`${label} stale-retry FIRED typed=${e instanceof McpSessionExpiredError}`)
            this.log(
                "info",
                `${label} went stale (${e instanceof McpSessionExpiredError ? "session expired" : msg}); reconnecting once`,
            )
            // Reset ONLY if the failing client is still the current one — a concurrent
            // caller may already have reset and reconnected ("detach, don't close" was
            // pi's builtin wording); resetting here would close the FRESH client every
            // in-flight call just reconnected, cascading into another stale round.
            if (this.client === client) {
                await this.reset("stale session")
            } else {
                ncDbg(`${label} skipped reset — client already replaced by a concurrent reset`)
            }
            return await op(await this.ensureConnected())
        }
    }

    /** tools/list, cached until invalidated (list_changed / reset / reconnect).
     *  pi-mcp returns the tools array directly (pagination already resolved). */
    async listTools(force = false): Promise<ToolSummary[]> {
        if (!force && this.tools && Date.now() - this.toolsFetchedAt < LIST_CACHE_MS) return this.tools
        const tools: ToolSummary[] = (await this.withStaleRetry("listTools", (c) => c.listTools())).map((t) => ({
            name: t.name,
            description: t.description,
            inputSchema: t.inputSchema,
            outputSchema: t.outputSchema,
            annotations: t.annotations as ToolAnnotationsSummary | undefined,
        }))
        this.tools = tools
        this.toolsFetchedAt = Date.now()
        return tools
    }

    /** prompts/list, cached alongside tools. pi-mcp has no prompts convenience (yet);
     *  the generic request() is the sanctioned path for server-initiated methods the
     *  client doesn't model. */
    async listPrompts(force = false): Promise<PromptSummary[]> {
        if (!force && this.prompts && Date.now() - this.promptsFetchedAt < LIST_CACHE_MS) return this.prompts
        const res = await this.withStaleRetry("listPrompts", (c) =>
            c.request<{ prompts: PromptSummary[] }>("prompts/list"),
        )
        this.prompts = res.prompts ?? []
        this.promptsFetchedAt = Date.now()
        return this.prompts
    }

    /** prompts/get through the combiner. */
    async getPrompt(name: string, args: Record<string, string>): Promise<unknown> {
        return this.withStaleRetry(`getPrompt ${name}`, (c) =>
            c.request("prompts/get", { name, arguments: args }),
        )
    }

    /** resources/list, cached alongside tools/prompts.
     *  SAFETY: pi-mcp's Resource adds typed `_meta` variance the combiner surfaces as
     *  Record<string, unknown> — the shapes agree on the fields we consume
     *  (uri/name/description/mimeType), so the cast narrows only metadata typing. */
    async listResources(force = false): Promise<ResourceSummary[]> {
        if (!force && this.resources && Date.now() - this.resourcesFetchedAt < LIST_CACHE_MS) return this.resources
        // A forced listing reuses one fetched since the last change: list_changed
        // and reconnects clear it, so it's current. The resource and skills passes
        // of one re-sync then share a single listing (a catalog can be megabytes).
        if (force && this.resources && this.resourcesEpoch === this.resourcesFetchedEpoch) return this.resources
        // Concurrent callers share the request in flight.
        if (this.resourcesInflight) return this.resourcesInflight
        const epoch = this.resourcesEpoch
        const pending = (async () => {
            const resources: ResourceSummary[] = ((await this.withStaleRetry("listResources", (c) =>
                c.listResources(),
            )) as unknown) as ResourceSummary[]
            if (epoch === this.resourcesEpoch) {
                this.resources = resources
                this.resourcesFetchedAt = Date.now()
                this.resourcesFetchedEpoch = epoch
            }
            return resources
        })()
        this.resourcesInflight = pending
        try {
            return await pending
        } finally {
            if (this.resourcesInflight === pending) this.resourcesInflight = undefined
        }
    }

    /** The resources whose URI starts with one of *prefixes*, asking the combiner to
     *  filter its side (`_meta["com.georgeharker.mcp-combiner/uriPrefix"]`) so an internal pass
     *  never pulls a server's whole catalog (a docs server can list ~20k resources,
     *  ~8 MB). Not cached: the answer is small. Filtered here too, in case a server
     *  ignores the hint. */
    async listResourcesByPrefix(prefixes: string[]): Promise<ResourceSummary[]> {
        const out: ResourceSummary[] = []
        const seen = new Set<string>()
        let cursor: string | undefined
        for (;;) {
            const params: Record<string, unknown> = { _meta: { "com.georgeharker.mcp-combiner/uriPrefix": prefixes } }
            if (cursor) params.cursor = cursor
            const page = (await this.withStaleRetry("listResourcesByPrefix", (c) =>
                c.request("resources/list", params),
            )) as { resources?: ResourceSummary[]; nextCursor?: string }
            for (const r of page.resources ?? []) if (prefixes.some((p) => r.uri.startsWith(p))) out.push(r)
            cursor = page.nextCursor
            if (!cursor || seen.has(cursor)) return out
            seen.add(cursor)
        }
    }

    /** resources/read through the combiner. */
    async readResource(uri: string): Promise<unknown> {
        return this.withStaleRetry(`readResource ${uri}`, (c) => c.readResource(uri))
    }

    /** callTool. Transport-level stale retry is STALE-ONLY (typed
     *  McpSessionExpiredError): that error is raised by the server BEFORE it
     *  executes the request, so one re-run is provably safe. Any other failure —
     *  closed/timeout/"fetch failed" AFTER delivery — may correspond to a request
     *  that already EXECUTED upstream; an automatic re-run could repeat a
     *  destructive tool, so those surface as errors (with the recovery hints) and
     *  the model/user decides whether to call again.
     *  A server-marked error (CallToolResult.isError) is checked AFTER the transport
     *  retry layer and THROWS, so pi records the call as a tool error — and crucially
     *  the tool's own error TEXT can never reach the retry classification (a
     *  "…not found" tool error must not look like transport staleness).
     *  `options.signal` rides into the transport: cancellation cancels upstream work
     *  and widget holds (notifications/cancelled). */
    async callTool(
        name: string,
        args: Record<string, unknown> | undefined,
        options?: McpRequestOptions,
    ): Promise<CallToolResult> {
        const result = await runningTool.run(name, () =>
            this.withStaleRetry(`callTool ${name}`, (c) => c.callTool(name, args, options), {
                retryStaleOnly: true,
            }),
        )
        if (!result.isError) return result
        const text = (result.content ?? [])
            .map((b) => (isRecord(b) && b.type === "text" && typeof b.text === "string" ? b.text : JSON.stringify(b)))
            .filter(Boolean)
            .join("\n")
        throw new Error(`combiner tool error (${name}): ${text}`)
    }

    // ── control plane (unchanged from client/connection.ts) ─────────────────────────

    controlOrigin(): string {
        try {
            return new URL(this.conn.baseUrl).origin
        } catch {
            return this.conn.baseUrl
        }
    }

    uiUrlFor(resourceUri: string): string {
        const token = this.effectiveToken()
        if (!token || !resourceUri) return ""
        return `${this.controlOrigin()}/ui/${encodeURIComponent(token)}/?resource=${encodeURIComponent(resourceUri)}`
    }

    private controlHeaders(): Record<string, string> {
        const token = this.conn.bearerTokenEnv ? process.env[this.conn.bearerTokenEnv] : undefined
        return token ? { authorization: `Bearer ${token}` } : {}
    }

    /** The project file names the combiner asks clients to look for (its
     *  "projectFiles"); the default when it can't say. */
    async projectFiles(): Promise<string[]> {
        try {
            const res = await fetch(`${this.controlOrigin()}/sessions/project-config`, {
                headers: this.controlHeaders(),
            })
            if (!res.ok) return [...DEFAULT_PROJECT_FILES]
            const doc = (await res.json()) as { projectFiles?: unknown }
            const names = doc.projectFiles
            return Array.isArray(names) && names.length && names.every((n) => typeof n === "string")
                ? (names as string[])
                : [...DEFAULT_PROJECT_FILES]
        } catch {
            return [...DEFAULT_PROJECT_FILES]
        }
    }

    /** Apply the chat's project settings on the combiner (per chat token): the
     *  server filter, and the project's sampling setting (undefined clears it,
     *  leaving the root policy). Takes the effective sampling policy the
     *  combiner answers with. */
    async applyProject(
        filter: ServerFilter,
        sampling: { mode: "yes" | "ask" | "no"; context: boolean } | undefined,
        samplingModel?: string,
        /** The session's token, captured at session_start (default: the current one). */
        forToken?: string,
        /** Whether this session is still current when the answer arrives; a late
         *  answer for an earlier session must not set this session's policy. */
        stillCurrent: () => boolean = () => true,
    ): Promise<void> {
        const token = forToken ?? this.effectiveToken()
        if (!token) throw new Error("no grouping token set (session not started)")
        const body: Record<string, unknown> = { sampling: sampling ?? null }
        const deny = new Set(filter.deny ?? [])
        // An empty allow list is sent as one (every server off), not dropped.
        if (filter.allow !== undefined) body.allowed_servers = filter.allow.filter((s) => !deny.has(s))
        else if (deny.size) body.disabled_servers = [...deny]
        const res = await fetch(`${this.controlOrigin()}/sessions/token/${encodeURIComponent(token)}/filter`, {
            method: "POST",
            headers: { "content-type": "application/json", ...this.controlHeaders() },
            body: JSON.stringify(body),
        })
        if (!res.ok) throw new Error(`project settings apply failed: ${res.status} ${await res.text().catch(() => "")}`)
        const doc = (await res.json().catch(() => ({}))) as { sampling?: { mode?: unknown; context?: unknown } }
        const mode = doc.sampling?.mode
        if ((mode === "yes" || mode === "ask" || mode === "no") && stillCurrent()) {
            // Narrowed again by the project's own setting: the client never
            // goes wider than the project asked, whatever the answer says.
            const answered: { mode: "yes" | "ask" | "no"; context: boolean } = {
                mode,
                context: doc.sampling?.context === true,
            }
            this.setSamplingPolicy(sampling ? narrowSampling(answered, sampling) : answered, samplingModel)
        }
        if (body.allowed_servers || body.disabled_servers) {
            this.log("info", `session server filter applied (${body.allowed_servers ? "allow" : "deny"}-list)`)
        }
    }

    /** Follow the sampling policy the combiner applies to this connection's chat
     *  without applying a project (a chat whose token the URL carries belongs to
     *  whoever minted it; its owner applies the project). */
    async followSamplingPolicy(samplingModel?: string, stillCurrent: () => boolean = () => true): Promise<void> {
        const token = this.effectiveToken()
        if (!token) return
        const res = await fetch(`${this.controlOrigin()}/sessions/token/${encodeURIComponent(token)}/filter`, {
            headers: this.controlHeaders(),
        })
        if (!res.ok) throw new Error(`sampling policy lookup failed: ${res.status}`)
        const doc = (await res.json().catch(() => ({}))) as { sampling?: { mode?: unknown; context?: unknown } }
        const mode = doc.sampling?.mode
        if ((mode === "yes" || mode === "ask" || mode === "no") && stillCurrent()) {
            this.setSamplingPolicy({ mode, context: doc.sampling?.context === true }, samplingModel)
        }
    }

    async applyFilter(filter: ServerFilter): Promise<void> {
        const token = this.effectiveToken()
        if (!token) throw new Error("no grouping token set (session not started)")
        const body: Record<string, unknown> = {}
        const deny = new Set(filter.deny ?? [])
        // An allow list plus disables (merged ladder layers): send the allow list
        // minus the disables, so the combiner's per-chat filter is the same set
        // the extension shows.
        if (filter.allow?.length) body.allowed_servers = filter.allow.filter((s) => !deny.has(s))
        else if (deny.size) body.disabled_servers = [...deny]
        else return
        const res = await fetch(`${this.controlOrigin()}/sessions/token/${encodeURIComponent(token)}/filter`, {
            method: "POST",
            headers: { "content-type": "application/json", ...this.controlHeaders() },
            body: JSON.stringify(body),
        })
        if (!res.ok) throw new Error(`filter apply failed: ${res.status} ${await res.text().catch(() => "")}`)
        this.log("info", `session server filter applied (${filter.allow ? "allow" : "deny"}-list)`)
    }

    async health(): Promise<unknown> {
        const res = await fetch(`${this.controlOrigin()}/health`, { headers: this.controlHeaders() })
        if (!res.ok) throw new Error(`/health returned ${res.status}`)
        return res.json()
    }
}