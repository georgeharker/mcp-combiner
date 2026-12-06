// Pi extension: run the `mcp-combiner` MCP aggregator via the `sharedserver` CLI so
// it is available to Pi — and BE the MCP client for it (the adapter half).
//
// Two halves, the counterpart of the Claude Code and OpenCode plugins:
//
//   1. Process — drive `sharedserver use … -- <combiner> --mcp --config … --port …` so
//      the combiner is running and refcounted, SHARED with any other client (Claude
//      Code, OpenCode, Neovim) that uses the same sharedserver name. Launched in
//      `session_start` (Pi forbids background startup from the factory) and released in
//      `session_shutdown` — but only on `reason === "quit"`, since reload/new/resume/
//      fork keep the same Pi process alive and a fresh `session_start` re-attaches.
//   2. Client — speak MCP directly to the combiner (streamable HTTP, per-Pi-session
//      grouping token, elicitation bridge) and register the mcp() proxy tool, so no
//      second package (pi-mcp-adapter) is needed. Connection + per-project exposure
//      come from the shared MCP config ladder (.pi/mcp.json & co.); Pi-side knobs
//      (tool name, lazy/eager, kill-switch) from
//      $PI_CODING_AGENT_DIR/extensions/mcp-combiner.json. See docs/adapter-design.md.
//
//   3. Instructions — append the combiner's tool-discovery directive to the system
//      prompt via `before_agent_start` (analogue of the CC plugin's SessionStart
//      additionalContext and the OpenCode plugin's system.transform hook). The combiner
//      also serves the same text as its MCP `instructions` — belt to that braces.
//
// The sharedserver resolution/fetch and the combiner command ladder are ported
// faithfully from plugins/opencode/src/index.ts — same floor, same warnings, same
// degrade-rather-than-die behaviour, so a user running several clients gets one answer
// to "which combiner / which sharedserver am I on, and why".

import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { basename, dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import type {
    AutocompleteItem,
    ExtensionAPI,
    ExtensionCommandContext,
    ExtensionContext,
    ExtensionUIContext,
    SessionShutdownEvent,
    SessionStartEvent,
    CommandSpec,
} from "./pi.js"
import { CombinerProcess, DEFAULT_PORT, env, type LogFn } from "./combiner-process.js"
import { CombinerSkills, expandSkill, piLoadsMcpSkills } from "./native/skills.js"
import { NativeCombinerConnection, activateNativeMode, waitForRegistration } from "./native/index.js"
// ── TOOL SURFACE ───────────────────────────────────────────────────────────────
// The mcp router (search/describe/call on the owned connection) + the native
// per-tool registration (pi-1.0 exposure/namespace/annotations) + interactive
// read_<resource> tools. Shared surface modules live in src/client/; the transport
// is src/native/combiner-connection.ts (pi-mcp, peer dep).
import { createMcpTool } from "./client/proxy-tool.js"
import { openInBrowser } from "./client/widget-support.js"
import { agentDir, loadSettings, settingsPath } from "./client/settings.js"
import { transcriptOf, type SamplingDeps } from "./client/sampling.js"
import { asProtocol, resolveSessionConfig, type ServerFilter, type SessionConfig } from "./client/config-ladder.js"
import { DEFAULT_PROJECT_FILES, readProjectConfig } from "./client/project-config.js"
import {
    collectionCall,
    collectionsText,
    metaToolCall,
    statusText as controlStatusText,
} from "./client/control.js"
import { openCombinerPanel } from "./client/panel.js"
import { syncPromptCommands } from "./client/prompts.js"
import { updateFooter, type RegisterProgress } from "./client/footer.js"
import { matchesKey } from "@earendil-works/pi-tui"

// ── the tool-discovery directive ───────────────────────────────────
// Appended to the system prompt so the agent knows combined tools arrive under a
// `<server>_` prefix (and, through pi-mcp-adapter, are reached via its `mcp()` proxy or
// promoted `directTools`), and looks before deciding a capability is absent. Canonical
// source: CLAUDE.md.example at the repo root; a release-time `prepack` copies it to this
// package's root as instructions.txt (see package.json). A dev/unbuilt run without the
// copy falls back to empty and simply injects nothing.
const COMBINER_DIRECTIVE: string = (() => {
    try {
        const here = dirname(fileURLToPath(import.meta.url))
        // dist/index.js and the packed instructions.txt both sit one level up from here
        // when built (dist/), and the source layout mirrors it (src/ → package root).
        return readFileSync(join(here, "..", "instructions.txt"), "utf8")
    } catch {
        return ""
    }
})()
// First line of the directive — used to detect an already-appended prompt so repeated
// `before_agent_start` turns do not stack duplicate copies.
const DIRECTIVE_MARKER = COMBINER_DIRECTIVE.split("\n", 1)[0] ?? ""

// ── env configuration ──────────────────────────────────────────────
// The PI_MCP_COMBINER_* namespace mirrors the Claude plugin's CLAUDE_MCP_COMBINER_* and
// the OpenCode plugin's OPENCODE_MCP_COMBINER_*, so a user running several clients keeps
// one namespace per client rather than options in one place and env vars in another.
// env(), the combiner command/config/port resolution and the whole sharedserver
// lifecycle live in combiner-process.ts.

// ── the extension ──────────────────────────────────────────────────

export default function mcpCombiner(pi: ExtensionAPI): void {
    const notify = env("PI_MCP_COMBINER_NOTIFY") !== "false"
    const wantInstructions = env("PI_MCP_COMBINER_INSTRUCTIONS") !== "false"
    const manage = env("PI_MCP_COMBINER_MANAGE") !== "false"

    // Host-owned mode: a set $MCP_COMPANION_COMBINER_URL means an editor/host (e.g.
    // Neovim) already owns and refcounts the combiner. Then we NEVER launch — only the
    // instructions half runs. The host never sets a port var, mirroring the sibling
    // plugins' distinction.
    const hostOwned = env("MCP_COMPANION_COMBINER_URL") !== undefined && env("PI_MCP_COMBINER_PORT") === undefined

    // ── client half: be the adapter ──────────────────────────────
    // Connect to the combiner over streamable HTTP and register the mcp() proxy tool
    // (docs/adapter-design.md). Runs in host-owned mode too — the host owns the
    // process; we still own OUR connection to it. Connection URL precedence:
    // PI_MCP_COMBINER_URL → settings file → shared-ladder combiner entry → serve
    // defaults (host:port/mcp).
    const settings = loadSettings()
    const toolName = env("PI_MCP_COMBINER_TOOL_NAME") ?? settings.toolName

    // Client-half gate: explicit env > settings file > "auto" (default) — off when
    // pi-mcp-adapter is detected installed. Existing adapter users therefore upgrade
    // to zero behaviour change; fresh installs get the one-package experience.
    const adapterInstalled = adapterPackageInstalled()

    function resolveAdapterChoice(): boolean | "auto" {
        const e = env("PI_MCP_COMBINER_ADAPTER")?.toLowerCase()
        if (e === "off" || e === "false" || e === "0") return false
        if (e === "on" || e === "true" || e === "1") return true
        if (e === "auto") return "auto"
        return settings.adapter
    }
    const adapterChoice = resolveAdapterChoice()
    const adapterEnabled = adapterChoice === "auto" ? !adapterInstalled : adapterChoice
    let adapterOffReason: string | undefined
    if (!adapterEnabled) {
        adapterOffReason =
            adapterChoice === false
                ? "explicitly disabled (adapter:false or PI_MCP_COMBINER_ADAPTER=off)"
                : `pi-mcp-adapter detected installed — leaving MCP to it (set "adapter": true in ${settingsPath()} to take over)`
    }

    // The client log starts on stderr; once a session binds, mirror to ctx.ui.notify.
    let uiNotify: ((message: string, level?: "info" | "warn" | "error") => void) | undefined
    const clientLog: LogFn = (level, message) => {
        const line = `mcp-combiner: ${message}`
        if (uiNotify) {
            let uiLevel: "info" | "warn" | "error" = "info"
            if (level === "warn") uiLevel = "warn"
            else if (level === "error") uiLevel = "error"
            try {
                uiNotify(line, uiLevel)
            } catch {
                // The captured ctx went stale (reload/session replacement kills
                // extension ctxs — pi 1.0 asserts on use). Degrade to stderr and
                // drop the capture so later logs skip the dead path entirely:
                // an async log line (e.g. a superseded connection's reset) must
                // NEVER crash the process.
                uiNotify = undefined
                process.stderr.write(`${line}\n`)
            }
        } else if (level !== "info") {
            process.stderr.write(`${line}\n`)
        }
    }

    let connection: NativeCombinerConnection | undefined
    // The combiner process, when we manage it (combiner-process.ts): connects wait
    // for its first attach (`ready`), and ask it between refused retries. Host-owned
    // or unmanaged combiners are someone else's: connect only.
    const combinerProcess = manage && !hostOwned ? new CombinerProcess(clientLog) : undefined
    // Stops CombinerProcess.watch at session_shutdown / reload teardown.
    let stopCombinerWatch: (() => void) | undefined
    let nativeSurface: ReturnType<typeof activateNativeMode> | undefined
    // Batched skills (native/skills.ts); set up with the connection below.
    let skills: CombinerSkills | undefined
    // Set once the footer exists (the `if (connection)` block below); the native
    // surface, created first, reports registration progress through it.
    let onToolProgress: ((done: number, total: number) => void) | undefined
    // Session-config HOLDER: everything the ladder shapes, resolved against a SESSION
    // cwd (worktree subagents / project switches get their own project layers).
    // Factory-time resolution with process.cwd() is the pre-session default; every
    // session_start re-resolves with ctx.cwd and updates the holder in place.
    let sessionCfg: SessionConfig | undefined
    // This chat's project settings for the combiner (.mcp-combiner.json & co.,
    // walked up from the session folder at every session_start; design
    // 01M94FE369TJT705K0TFEJJHRE): the server filter shown here and applied on
    // the combiner per chat.
    let projectFilter: ServerFilter | undefined
    let projectGeneration = 0
    const directSpec = settings.directTools
    const envUrl = env("MCP_COMPANION_COMBINER_URL") ?? env("PI_MCP_COMBINER_URL")
    const connInputsFor = (cfg: SessionConfig) => ({
        baseUrl: cfg.baseUrl,
        bearerTokenEnv: cfg.bearerTokenEnv ?? "MCP_COMBINER_AUTH_TOKEN",
        urlToken: cfg.urlToken,
        protocol: cfg.protocol,
    })
    if (adapterEnabled) {
        sessionCfg = resolveSessionConfig({
            cwd: process.cwd(),
            envUrl,
            settingsUrl: settings.url,
            envProtocol: asProtocol(env("PI_MCP_COMBINER_PROTOCOL")),
            settingsProtocol: settings.protocol,
            defaultUrl: defaultCombinerUrl(),
        })
        connection = new NativeCombinerConnection(connInputsFor(sessionCfg), clientLog)
        if (combinerProcess) {
            const proc = combinerProcess
            const conn = connection
            conn.setStartGate(proc.ready)
            conn.setLivenessCheck(() => proc.onRefused())
        }
        // The mcp router registers alongside the per-tool native surface (the same
        // owned connection — not a second proxy): tool_call gates such as
        // pi-permission-system and pi-subagents recognize MCP calls by the tool
        // name "mcp", and the router keeps a discovery/search surface.
        pi.registerTool(
            createMcpTool({
                connection,
                toolName,
                maxResultChars: settings.maxResultChars,
                getServerFilter: () => projectFilter,
            }),
        )
        // Per-tool surface + interactive read_*. The FIRST registration runs at
        // session_start (post-setToken — the connection refuses to connect
        // without a grouping token); list_changed re-syncs ride resyncAll below.
        nativeSurface = activateNativeMode(pi, {
            onToolProgress: (done, total) => onToolProgress?.(done, total),
            connection,
            // Getters, not snapshots: worktrees / project switches re-resolve
            // sessionCfg per session_start, and a load-time value would apply the
            // wrong allow/deny set and directTools spec to later sessions.
            directSpec: () => directSpec,
            serverFilter: () => projectFilter,
            exposeResources: settings.exposeResources !== false,
            uiAutoOpen: settings.uiAutoOpen !== false,
            warnLargeDirectExposure: settings.warnLargeDirectExposure,
            maxResultChars: settings.maxResultChars,
            log: clientLog,
        })
    }

    if (!adapterEnabled && notify) {
        // One info line per session when auto/legacy mode is active, so the state is
        // visible without running /mcp-combiner status.
        pi.on("session_start", (_event, ctx) => {
            ctx.ui?.notify?.(`mcp-combiner: client half off — ${adapterOffReason}`, "info")
        })
    }

    if (connection) {
        const conn = connection // captured non-optional for the handlers below
        // The connection keeps itself up (reconnect after a drop, background retry after
        // a failed connect; combiner-connection.ts). The combiner process, when we
        // manage it, reports process events: its going away triggers a reconnect, and
        // the reconnect asks it (respawn within the cap, or attach to a new process).
        const arm = () => {
            conn.reopen()
            conn.setAutoReconnect(true)
            if (combinerProcess && !stopCombinerWatch)
                stopCombinerWatch = combinerProcess.watch(() => conn.reconnect("the combiner process exited"))
        }
        arm()
        const registeredPrompts = new Set<string>()
        let footerTimer: NodeJS.Timeout | undefined
        let uiCtx: ExtensionContext["ui"] | undefined

        // Full instance teardown: clears this instance's footer timer, drops its
        // captured UI ctx (stale-ctx reads are a hard pi-1.0 assertion), and closes
        // its connection. A LATER instance of the SAME session calls it (pi before
        // 1.6 re-imported the module on /reload without session_shutdown, leaving
        // this instance alive). Keyed by session id on globalThis — the one thing
        // that survives a module re-import — so a subagent (a child session in the
        // same process) or another chat never tears down this one.
        const dispose = (reason = "superseded by a newer extension instance of this session (reload)") => {
            if (footerTimer) clearInterval(footerTimer)
            footerTimer = undefined
            uiCtx = undefined
            uiNotify = undefined
            stopCombinerWatch?.()
            stopCombinerWatch = undefined
            nativeSurface?.dispose()
            void conn.close(reason)
        }
        // The session this instance claimed at session_start (released at shutdown).
        let claimedSession: string | undefined

        // Native registration progress (undefined when no pass is registering).
        let registering: RegisterProgress | undefined
        let lastProgressPaint = 0
        const refreshFooter = () => {
            if (uiCtx)
                void updateFooter(conn, uiCtx, settings.mcpFooterKey, settings.mcpFooterStatus, () => registering).catch(
                    () => undefined,
                )
        }
        // Called after every registration slice. Repaint at most every 500 ms (each
        // repaint fetches /health) and always on the final slice.
        onToolProgress = (done, total) => {
            const finished = done >= total
            // A pass's last slice reports (total, total) and its end reports (0, 0):
            // repaint for the first "finished" only.
            const wasRegistering = registering !== undefined
            registering = finished ? undefined : { done, total }
            if (finished && !wasRegistering) return
            const now = Date.now()
            if (finished || now - lastProgressPaint >= 500) {
                lastProgressPaint = now
                refreshFooter()
            }
        }
        const syncPrompts = () => {
            if (!settings.prompts) return
            void syncPromptCommands(pi, conn, toolName, registeredPrompts, (m, l) => clientLog(l, m)).catch(
                () => undefined,
            )
        }
        // Skills of the servers this chat sees, loaded as servers arrive (with the
        // same re-syncs as tools), listed to the model each turn, and invocable as
        // /skill:<name> (native/skills.ts).
        skills = new CombinerSkills({
            source: conn,
            log: clientLog,
            registerCommand: (command, skillName) =>
                pi.registerCommand(command, {
                    description: `Skill from the combiner: ${skillName}`,
                    handler: (args, ctx) => {
                        const skill = skills?.get(skillName)
                        if (!skill) {
                            ctx.ui?.notify?.(
                                `skill "${skillName}" isn't served to this chat any more (its server is off or gone)`,
                                "warn",
                            )
                            return
                        }
                        pi.sendUserMessage(expandSkill(skill, args))
                    },
                }),
        })
        const resyncAll = () => {
            // Prompts + footer re-sync on: list_changed notifications, reconnect
            // catch-up (fired by the connection itself), AND session_start — a
            // reload/re-enter with an UNCHANGED token skips any reconnect, so
            // without this the surfaces would only ever update on notifications.
            nativeSurface?.run()
            syncPrompts()
            void skills?.refresh().catch(() => undefined)
            refreshFooter()
        }
        // Registered before the directive handler below, so a prompt it (or another
        // extension) builds already includes the skills; an earlier extension that
        // forced the prompt gets the skills appended instead (CombinerSkills.apply).
        pi.on("before_agent_start", (event) => skills?.apply(event))
        conn.setHooks({
            onToolsChanged: resyncAll,
            onStateChange: (state) => {
                // A different combiner process now (someone restarted it)? Attach to
                // it: same function, same ref (CombinerProcess.onReconnected).
                if (state === "connected") void combinerProcess?.onReconnected().catch(() => undefined)
                refreshFooter()
            },
            // Stage 2: the widget hold announces its UI URL mid-call — open it.
            onWidgetUrl: (url) => {
                if (settings.uiAutoOpen !== false) openInBrowser(url)
            },
        })

        pi.on("session_start", (event, ctx) => {
            try {
                claimedSession = ctx.sessionManager?.getSessionId?.()
                claimSession(claimedSession, dispose, event.reason, clientLog)
                // Re-arm auto-reconnect and the process watch if a host reused this
                // instance after a session_shutdown (idempotent; pi 1.6 doesn't reuse).
                arm()
                // SAFETY: capture ctx.ui ONCE, first — the getter asserts staleness,
                // the object does not; every async closure below uses the object only.
                const ctxUi = ctx.ui
                uiNotify = notify && ctx.hasUI && ctxUi?.notify ? (m, l) => ctxUi?.notify?.(m, l) : undefined
                uiCtx = ctxUi
                conn.bindUi({ hasUI: ctx.hasUI && Boolean(ctxUi?.select && ctxUi?.input), ui: ctxUi })
                conn.bindSampling({
                    ...samplingDepsFor(ctx, ctxUi, settings.samplingModel, clientLog),
                    // Each exchange on the session record (not sent to the model).
                    record: (entry) => pi.appendEntry("mcp-combiner:sampling", entry),
                })
                // Per-session config re-resolution: worktrees and project switches read
                // THEIR project layers (.mcp.json / .pi/mcp.json); a changed URL rebinds.
                sessionCfg = resolveSessionConfig({
                    cwd: ctx.cwd,
                    envUrl,
                    settingsUrl: settings.url,
                    envProtocol: asProtocol(env("PI_MCP_COMBINER_PROTOCOL")),
                    settingsProtocol: settings.protocol,
                    defaultUrl: defaultCombinerUrl(),
                })
                conn.rebind(connInputsFor(sessionCfg))
                conn.setToken(sessionToken(event, ctx))
                conn.setRoot(ctx.cwd)
                // The native per-tool/resource registration runs HERE — post-setToken,
                // the first moment the grouping token exists (a factory-time run
                // would fail with "no grouping token set"). Subsequent re-syncs ride
                // resyncAll via onToolsChanged.
                nativeSurface?.run()
                // Per-project settings: walk up for the combiner's project files and
                // apply them per chat (servers + sampling) before the first connect.
                // Read with the default names now (the tool surface needs the filter
                // at once), then again if the combiner names other files.
                // Each session starts from "ask" (a previous session's "yes" must
                // not carry over), and its answers are tied to it: the token is
                // captured now, and a late answer for an earlier session is ignored.
                const cwd = ctx.cwd
                const projectToken = sessionToken(event, ctx)
                const projectGen = ++projectGeneration
                const stillCurrent = () => projectGen === projectGeneration
                conn.setSamplingPolicy({ mode: "ask", context: false }, settings.samplingModel)
                const applyProjectFiles = (names: string[]) => {
                    const project = readProjectConfig(cwd, names, "pi")
                    for (const w of project.warnings) clientLog("warn", `project config: ${w}`)
                    if (stillCurrent()) {
                        projectFilter =
                            project.only || project.disable.length
                                ? { allow: project.only, deny: project.disable }
                                : undefined
                    }
                    const filter = project.only || project.disable.length ? { allow: project.only, deny: project.disable } : {}
                    return conn.applyProject(
                        filter,
                        project.sampling,
                        settings.samplingModel,
                        projectToken,
                        stillCurrent,
                    )
                }
                if (sessionCfg.urlToken) {
                    // The URL carries the chat token (a host-owned chat, or one set
                    // explicitly): its owner applies the project. Only follow the
                    // policy the combiner applies to that chat.
                    projectFilter = undefined
                    void conn
                        .followSamplingPolicy(settings.samplingModel, stillCurrent)
                        .catch((e) =>
                            clientLog("warn", `sampling policy lookup failed: ${e instanceof Error ? e.message : String(e)}`),
                        )
                } else {
                    void applyProjectFiles(DEFAULT_PROJECT_FILES)
                        .then(async () => {
                            const names = await conn.projectFiles()
                            if (names.join("\0") !== DEFAULT_PROJECT_FILES.join("\0")) await applyProjectFiles(names)
                        })
                        .catch((e) =>
                            clientLog(
                                "warn",
                                `project settings apply failed: ${e instanceof Error ? e.message : String(e)}`,
                            ),
                        )
                }
                for (const conflict of sessionCfg.conflicts) clientLog("warn", `mcp.json ladder: ${conflict}`)
                if (sessionCfg.otherServers.length && !adapterPackageInstalled()) {
                    clientLog(
                        "info",
                        `note: ${sessionCfg.otherServers.length} non-combiner server(s) in the mcp.json ladder are not ` +
                            `connected by this extension (${sessionCfg.otherServers.join(", ")})`,
                    )
                }
                // Prompts/resources need the connection at session start to register their
                // surfaces, so they imply an eager connect; otherwise lazy waits for the
                // first call. A directTools allowlist needs the surface from turn one too.
                if (
                    settings.lazy === "eager" ||
                    settings.prompts ||
                    settings.exposeResources ||
                    Array.isArray(directSpec)
                ) {
                    void conn
                        .ensureConnected()
                        .then(() => {
                            refreshFooter()
                            syncPrompts()
                        })
                        .catch(() => undefined)
                }
                refreshFooter()
                if (footerTimer) clearInterval(footerTimer)
                footerTimer = setInterval(refreshFooter, 30_000)
                footerTimer.unref?.()
                if (toolName === "mcp" && adapterInstalled) {
                    clientLog(
                        "warn",
                        "adapter forced ON while pi-mcp-adapter is installed — both register an `mcp` tool. " +
                            "Rename ours (settings toolName / PI_MCP_COMBINER_TOOL_NAME), uninstall the adapter, " +
                            "or revert to adapter auto (PI_MCP_COMBINER_ADAPTER=auto)",
                    )
                }
            } catch (e) {
                // A throwing session_start handler would silently kill the footer and
                // surface registration for the whole session — surface it instead.
                clientLog("error", `session setup failed: ${e instanceof Error ? e.message : String(e)}`)
            }
        })
        // A turn that starts while tools are still registering (or the first connect
        // is still retrying) would see only part of the catalog. pi awaits
        // before_agent_start handlers and reads the live tool set afterwards, so
        // waiting here puts every tool in the turn. The registration keeps yielding
        // while we wait, so the UI stays live. pi has no abort for this hook today
        // (Esc during the wait takes effect when it ends); ctx.signal is honoured if
        // a future pi provides one.
        pi.on("before_agent_start", async (_event, ctx) => {
            const surface = nativeSurface
            if (!surface?.busy()) return
            // Still connecting: wait only for a combiner we just attached (it is
            // starting up). A host-owned/unmanaged combiner that's down, or one whose
            // attach failed, would only stall the turn for the whole retry budget.
            const connecting = conn.state !== "connected"
            if (connecting && !combinerProcess?.attached) return
            const ui = ctx.ui
            const notice = setTimeout(() => {
                if (notify)
                    ui?.notify?.(
                        connecting
                            ? "mcp-combiner: waiting for the combiner to come up…"
                            : "mcp-combiner: waiting for MCP tools to finish registering…",
                        "info",
                    )
            }, 250) // brief waits (a list_changed resync) stay silent
            notice.unref()
            const started = Date.now()
            const outcome = await waitForRegistration(surface, {
                signal: ctx.signal,
                // pi has no abort for this hook: end the wait on Esc / Ctrl+C / Ctrl+D
                // ourselves (pi still sees the key and cancels or quits as usual).
                // A single Ctrl+C only clears the editor in pi; its second press within
                // 500 ms quits, so that is what ends the wait.
                onInterrupt: (interrupt) => {
                    let lastCtrlC = 0
                    return (
                        ui?.onTerminalInput?.((data) => {
                            if (matchesKey(data, "ctrl+c")) {
                                const now = Date.now()
                                if (now - lastCtrlC < 500) interrupt()
                                lastCtrlC = now
                            } else if (matchesKey(data, "escape")) interrupt()
                            // Ctrl+D quits only on an empty editor; with text it deletes forward.
                            else if (matchesKey(data, "ctrl+d") && !(ui?.getEditorText?.() ?? "")) interrupt()
                            return undefined
                        }) ?? (() => undefined)
                    )
                },
            })
            clearTimeout(notice)
            const waitedMs = Date.now() - started
            const waited = `${(waitedMs / 1000).toFixed(1)} s`
            if (outcome === "timeout") {
                clientLog(
                    "warn",
                    `tool registration still running after ${waited}; the rest join from the turn's next model request`,
                )
            } else if (waitedMs >= 250) {
                // Brief waits (a list_changed resync) stay silent, like the notice.
                clientLog("info", `turn waited ${waited} for tool registration (${outcome})`)
            }
        })

        pi.on("session_shutdown", () => {
            // One teardown path: stop the footer and a registration pass in flight,
            // drop the UI ctx, close the connection — before pi retires this
            // session's extension API (pi 1.6 creates a fresh instance for the next
            // session). Then forget this instance so nothing keeps it alive.
            dispose("session shutdown")
            releaseSession(claimedSession, dispose)
        })
    }

    // ── instructions: appended every turn (analogue of the sibling plugins) ──
    pi.on("before_agent_start", (event) => {
        if (!wantInstructions || !COMBINER_DIRECTIVE) return
        // A named prompt section where Pi supports it: it doesn't freeze the prompt
        // (a returned systemPrompt becomes a fixed forced text, dropping changes
        // later handlers make, such as batched skills) and Pi diffs it per turn.
        const opts = event.systemPromptOptions
        if (opts && opts.forceSystemPrompt === undefined) {
            opts.sections = { ...(opts.sections ?? {}), "mcp-combiner": COMBINER_DIRECTIVE }
            return
        }
        // Do not stack duplicates across turns: the chained prompt carries forward.
        if (DIRECTIVE_MARKER && event.systemPrompt.includes(DIRECTIVE_MARKER)) return
        return { systemPrompt: `${event.systemPrompt}\n\n${COMBINER_DIRECTIVE}` }
    })

    // ── /mcp-combiner command: inspect + drive the extension and the combiner ──
    // verbs: status (combiner health + this session's view), enable/disable/
    // restart-server <srv> (combiner meta-tools through our client), collections /
    // collection on|off|reset <name> (collections for this chat only), system-prompt
    // (show the injected directive), install-config [path] (write the shared mcp.json
    // combiner entry — legacy pairing with pi-mcp-adapter, now also read by our ladder).
    const combinerCommandSpec: CommandSpec = {
        description:
            "mcp-combiner — verbs: status, connect, enable <srv>, disable <srv>, restart-server <srv>, collections, collection on|off|reset <name>, skills, system-prompt, install-config [path]",
        getArgumentCompletions: (prefix) => completeVerbs(prefix),
        handler: (args, ctx) => {
            const [verb, ...rest] = args.trim().split(/\s+/)
            const v = verb ?? ""
            // SAFETY: ctx.ui's GETTER asserts staleness; the object it returns does
            // not — capture once, use the object in async paths (stale after a
            // reload is a no-op render, not a crash).
            const ctxUi = ctx.ui
            // SAFETY: the shared async-notify shape (notify via the captured object,
            // degrade to stderr) — a catch must never re-enter the same stale ctx it
            // is handling, so every async .then/.catch funnels through here.
            const uiNotifySafe = (msg: string, level: "info" | "warn" | "error"): void => {
                try {
                    ctxUi?.notify?.(msg, level)
                } catch {
                    process.stderr.write(`mcp-combiner: ${msg}\n`)
                }
            }
            if (v === "panel") {
                if (!connection) {
                    ctx.ui?.notify?.(
                        `mcp-combiner: client half off${adapterOffReason ? ` — ${adapterOffReason}` : ""}`,
                        "warn",
                    )
                    return
                }
                // Async (it opens a held tool session); its rejection must be handled
                // via STDERR — not via the stale getter this handler was entered for.
                void openCombinerPanel(
                    {
                        connection,
                        toolName,
                        getToken: () => connection.sessionToken,
                        getFilter: () => projectFilter,
                        notify: (m, l) => ctxUi?.notify?.(m, l),
                    },
                    ctxUi,
                ).catch((e) => process.stderr.write(`mcp-combiner: panel failed (${e instanceof Error ? e.message : String(e)})\n`))
                return
            }
            if (v === "skills") {
                ctx.ui?.notify?.(skillsStatusText(skills), "info")
                return
            }
            if (v === "" || v === "status") {
                if (!connection) {
                    ctx.ui?.notify?.(
                        `mcp-combiner: client half off${adapterOffReason ? ` — ${adapterOffReason}` : ""}`,
                        "warn",
                    )
                    return
                }
                void controlStatusText(connection, ctx.cwd)
                    .then((t) => uiNotifySafe(t, "info"))
                    .catch((e) =>
                        uiNotifySafe(`status failed (${e instanceof Error ? e.message : String(e)})`, "error"),
                    )
                return
            }
            if (v === "connect") {
                if (!connection) {
                    ctx.ui?.notify?.(
                        `mcp-combiner: client half off${adapterOffReason ? ` — ${adapterOffReason}` : ""}`,
                        "warn",
                    )
                    return
                }
                const conn = connection
                if (conn.state === "connected") {
                    uiNotifySafe(`already connected to ${sessionCfg?.baseUrl ?? "the combiner"}`, "info")
                    return
                }
                uiNotifySafe(`connecting to ${sessionCfg?.baseUrl ?? "the combiner"}…`, "info")
                void (async () => {
                    // A combiner we manage: re-attach (launching it if it isn't
                    // running), lifting any respawn stop — the user asked for it.
                    if (combinerProcess) await combinerProcess.retryNow(clientLog)
                    await conn.connectNow()
                    const tools = await conn.listTools(true).catch(() => [])
                    return `connected — ${tools.length} tools`
                })()
                    .then((t) => uiNotifySafe(t, "info"))
                    .catch((e) =>
                        uiNotifySafe(
                            `connect failed (${e instanceof Error ? e.message : String(e)}); still retrying in the background`,
                            "error",
                        ),
                    )
                return
            }
            if (v === "enable" || v === "disable" || v === "restart-server") {
                const server = rest[0]
                if (!connection) {
                    ctx.ui?.notify?.("mcp-combiner: client half disabled", "warn")
                    return
                }
                if (!server) {
                    ctx.ui?.notify?.(`mcp-combiner: ${v} needs a server name`, "warn")
                    return
                }
                void metaToolCall(connection, v, server)
                    .then((t) => uiNotifySafe(t, "info"))
                    .catch((e) => uiNotifySafe(`${v} failed (${e instanceof Error ? e.message : String(e)})`, "error"))
                return
            }
            if (v === "collections" || v === "collection") {
                if (!connection) {
                    ctx.ui?.notify?.("mcp-combiner: client half disabled", "warn")
                    return
                }
                const [action, name] = rest
                if (v === "collections" || !action) {
                    void collectionsText(connection)
                        .then((t) => uiNotifySafe(t, "info"))
                        .catch((e) =>
                            uiNotifySafe(`collections failed (${e instanceof Error ? e.message : String(e)})`, "error"),
                        )
                    return
                }
                if (action !== "on" && action !== "off" && action !== "reset") {
                    ctx.ui?.notify?.("mcp-combiner: collection on|off|reset <name>", "warn")
                    return
                }
                if (!name) {
                    ctx.ui?.notify?.(`mcp-combiner: collection ${action} needs a collection name`, "warn")
                    return
                }
                void collectionCall(connection, action, name)
                    .then((t) => uiNotifySafe(t, "info"))
                    .catch((e) =>
                        uiNotifySafe(`collection ${action} failed (${e instanceof Error ? e.message : String(e)})`, "error"),
                    )
                return
            }
            if (v === "system-prompt") {
                showDirective(ctx, "mcp-combiner", COMBINER_DIRECTIVE, wantInstructions)
                return
            }
            if (v === "install-config") {
                installConfig(ctx, rest.join(" ").trim() || undefined)
                return
            }
            ctx.ui?.notify?.(`mcp-combiner: unknown verb "${v}". Try: ${COMMAND_VERBS.join(", ")}`, "warn")
        },
    }
    pi.registerCommand("mcp-combiner", combinerCommandSpec)

    // NOTE: we deliberately do NOT register "/mcp" — pi's built-in MCP extension
    // owns that command and stays the native-mode transport; our surfaces ("mcp"
    // router tool, direct <server>_<tool>, read_*) don't collide with the builtin's
    // (codemode / tool-search / read_mcp_resource). Registering "/mcp" would
    // displace the builtin at load (pi's loader drops replaceable built-ins on
    // command-name collision) and with it the native support we're migrating
    // toward.

    if (hostOwned || !manage) {
        // Registration is static (mcp.json) and the combiner is someone else's to run:
        // nothing to launch. The instructions handler above still applies.
        return
    }

    // ── process: launch on session_start, release when the last session quits ──
    // Pi forbids starting background resources from the factory, so the attach is
    // deferred to session_start. It fires again on reload/new/resume/fork, and for
    // every subagent's child session, within the same process; CombinerProcess
    // keeps one ref per pi process, so re-entry is a no-op. Sessions are tracked
    // per process (processSessions): the ref is released only when the last live
    // session quits. Everything else about the process lives in combiner-process.ts.
    const proc = combinerProcess
    if (!proc) return // unreachable: combinerProcess exists exactly when manage && !hostOwned
    // The key this instance's session was recorded under at session_start: the
    // same key is removed at shutdown, whatever ctx reports then.
    let sessionKey: string | undefined
    pi.on("session_start", async (event, ctx) => {
        sessionKey = ctx.sessionManager?.getSessionId?.() ?? `${PROCESS_SESSION}${Math.random()}`
        sessionStarted(processSessions(), sessionKey, event.reason)
        await proc.start(makeLog(ctx, notify))
    })

    pi.on("session_shutdown", (event: SessionShutdownEvent) => {
        // The combiner ref belongs to the whole pi process: a subagent's child
        // session quitting must not release it from under its parent — only the
        // last live session in the process quitting does. reload/new/resume/fork
        // end a session that a replacement is about to take over; process exit
        // releases the ref regardless.
        if (sessionKey !== undefined && sessionEnded(processSessions(), sessionKey, event.reason)) proc.quit()
        sessionKey = undefined
    })
}

// ── helpers ────────────────────────────────────────────────────

// ── client-half helpers ──

/** The sessions in this pi process (process-global: a chat and its subagents'
 *  child sessions share it). `live`: started and not yet shut down. `pending`:
 *  sessions shut down for a replacement (reload/new/resume/fork) whose
 *  session_start hasn't arrived yet — while one is pending, the process isn't
 *  empty even if `live` is. */
export type ProcessSessions = { live: Set<string>; pending: number }
const PROCESS_SESSIONS_KEY = "__piMcpCombinerSessions"
const PROCESS_SESSION = "(no-session-id)"
function processSessions(): ProcessSessions {
    const g = globalThis as Record<string, unknown>
    let st = g[PROCESS_SESSIONS_KEY] as ProcessSessions | undefined
    if (!st) {
        st = { live: new Set(), pending: 0 }
        g[PROCESS_SESSIONS_KEY] = st
    }
    return st
}

/** A session started: a replacement (any reason but "startup") consumes a pending slot. */
export function sessionStarted(st: ProcessSessions, key: string, reason: string): void {
    if (reason !== "startup" && st.pending > 0) st.pending--
    st.live.add(key)
}

/** A session shut down; returns true when the process's combiner ref should be
 *  released: it quit and no other session is live or about to replace one. */
export function sessionEnded(st: ProcessSessions, key: string, reason: string): boolean {
    st.live.delete(key)
    if (reason !== "quit") {
        st.pending++
        return false
    }
    return st.live.size === 0 && st.pending === 0
}

/** This extension's live instances in the pi process, by session id. */
const INSTANCES_KEY = "__piMcpCombinerInstances"

/** Record *dispose* as the live instance for *sessionId*, tearing down an earlier
 *  instance of the SAME session (a reload that didn't shut the old one down). An
 *  instance of another session — a subagent's child session, or another chat in
 *  the same process — is never touched. Relies on child sessions getting their own
 *  session ids (pi's subagents do: each child has its own `pi-<id>` token). Without
 *  a session id there is nothing to match on: leave everything alone. */
export function claimSession(
    sessionId: string | undefined,
    dispose: () => void,
    reason = "reload",
    log?: LogFn,
): void {
    if (!sessionId) return
    const g = globalThis as Record<string, unknown>
    let instances = g[INSTANCES_KEY] as Map<string, () => void> | undefined
    if (!instances) {
        instances = new Map()
        g[INSTANCES_KEY] = instances
    }
    const previous = instances.get(sessionId)
    if (previous && previous !== dispose && reason !== "reload") {
        // A live instance already holds this id and this isn't a reload of it:
        // another session (e.g. a subagent opened on its parent's session) shares
        // the id. Closing the other one would disconnect a live chat — warn and
        // leave it running; this instance doesn't take the slot.
        log?.(
            "warn",
            `session ${sessionId} is already live in this pi process (session_start "${reason}"); ` +
                "two sessions share one id, so the chat token is shared too — leaving the other one connected",
        )
        return
    }
    instances.set(sessionId, dispose)
    if (previous && previous !== dispose) {
        try {
            previous()
        } catch {
            // teardown must never break the fresh instance
        }
    }
}

/** Forget *dispose* as *sessionId*'s instance (its session shut down), unless a
 *  newer instance already took the slot. */
export function releaseSession(sessionId: string | undefined, dispose: () => void): void {
    if (!sessionId) return
    const instances = (globalThis as Record<string, unknown>)[INSTANCES_KEY] as Map<string, () => void> | undefined
    if (instances?.get(sessionId) === dispose) instances.delete(sessionId)
}

/** Best-effort detection of an installed pi-mcp-adapter package (coexistence warn). */
function adapterPackageInstalled(): boolean {
    return existsSync(join(agentDir(), "npm", "node_modules", "pi-mcp-adapter"))
}

/** Grouping token for this Pi session: `pi-<sessionId>`. A resumed chat continues the
 *  previous chat's combiner identity (its parked upstream sessions survive); new/fork
 *  deliberately start fresh — a fork is a new chat, and sharing would clash upstream. */
function sessionToken(event: SessionStartEvent, ctx: ExtensionContext): string {
    if (event.reason === "resume" && event.previousSessionFile) {
        const m = basename(event.previousSessionFile).match(
            /([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i,
        )
        if (m) return `pi-${m[1]}`
    }
    const sid = ctx.sessionManager?.getSessionId?.()
    return `pi-${sid ?? process.pid}`
}

// The verbs the extension's slash command understands. `system-prompt` shows the
// directive this extension injects — the show-command pattern from pi-custom-system-prompt,
// since `before_agent_start` injections are per-turn and never appear in Pi's own
// `/system-prompt` (which reports the base prompt only).
const COMMAND_VERBS = [
    "status",
    "connect",
    "panel",
    "enable",
    "disable",
    "restart-server",
    "collections",
    "collection",
    "skills",
    "system-prompt",
    "install-config",
]
/** /mcp-combiner skills: the combiner's skills as this chat sees them. */
function skillsStatusText(skills: CombinerSkills | undefined): string {
    if (piLoadsMcpSkills()) return "skills: Pi loads MCP skills itself; the combiner plugin stands down"
    if (!skills) return "skills: client half off — no combiner connection"
    const st = skills.status()
    const lines = [`combiner skills for this chat (cache ${skills.cacheRoot}):`]
    if (st.ready.length === 0 && st.onDisk.length === 0 && Object.keys(st.failed).length === 0)
        lines.push("  none served yet (no visible server publishes one, or servers are still arriving)")
    for (const s of st.ready) {
        const where = st.onDisk.includes(s.name)
            ? "  [Pi's copy from disk is used]"
            : st.superseded.includes(s.name)
              ? `  /skill:${s.name}  (replaces the combiner-installed copy on disk; Pi may list /skill:${s.name} twice, ours runs)`
              : `  /skill:${s.name}`
        lines.push(`  ${s.name}  [${s.server}]${where}`)
    }
    for (const [key, why] of Object.entries(st.failed)) lines.push(`  ✗ ${key}: ${why}`)
    return lines.join("\n")
}

function completeVerbs(prefix: string): AutocompleteItem[] | null {
    const p = prefix.trim()
    const matches = COMMAND_VERBS.filter((v) => v.startsWith(p))
    return matches.length ? matches.map((v) => ({ value: v, label: v })) : null
}

const SHOW_LIMIT = 1600
function showDirective(ctx: ExtensionCommandContext, label: string, directive: string, enabled: boolean): void {
    if (!directive) {
        ctx.ui?.notify?.(`${label}: no directive bundled (instructions.txt missing)`, "warn")
        return
    }
    const head = enabled
        ? `${label} directive — injected into the system prompt on every turn (before_agent_start):`
        : `${label} directive — injection is DISABLED this session; it would be:`
    const body =
        directive.length > SHOW_LIMIT
            ? `${directive.slice(0, SHOW_LIMIT)}\n\n… (${directive.length} chars total)`
            : directive
    ctx.ui?.notify?.(`${head}\n\n${body}`, "info")
}

// ── /mcp-combiner install-config: write the pi-mcp-adapter mcp.json entry ──
// A USER-INVOKED write (not the extension silently managing another extension's
// config): on request, merge the combiner entry into pi-mcp-adapter's mcp.json,
// wired for the combiner's optional inbound bearer auth:
//
//   { "url": "…/mcp", "auth": "bearer", "bearerTokenEnv": "MCP_COMBINER_AUTH_TOKEN" }
//
// - auth:"bearer" → the adapter attaches `Authorization: Bearer <token>` (it gates
//   the header on `auth === "bearer"` — NOT on bearerTokenEnv alone, and never when
//   auth is false/undefined), AND makes supportsOAuth() false so a wrong/missing
//   token surfaces as an honest 401 instead of a Dynamic-Client-Registration 404.
// - bearerTokenEnv → names the env var the token is read from at connect (nothing
//   written to disk). Combiner enforces only when MCP_COMBINER_AUTH_TOKEN is set on
//   ITS side; unset ⇒ open, the env var is unset here too so no header is sent.
// The one shape is correct whether or not auth is enabled.

function expandHome(p: string): string {
    if (p === "~") return homedir()
    if (p.startsWith("~/")) return join(homedir(), p.slice(2))
    return p
}

/** The address to REACH the combiner at, from its bind setting: the first entry of
 *  a comma-separated list, with loopback standing in for a wildcard or the
 *  `auto` (the tailnet) entry (both name where it listens, not an address to dial). */
function connectHost(bind: string | undefined): string {
    const first = (bind ?? "").split(",")[0]?.trim() ?? ""
    if (first === "" || first === "0.0.0.0" || first === "::" || first.toLowerCase() === "auto") {
        return "127.0.0.1"
    }
    return first.includes(":") ? `[${first}]` : first
}

/** The URL the adapter should reach the combiner at — the host-owned URL if an
 *  editor supervises it, else host:port/mcp with the same defaults the extension
 *  serves on. A grouping-path token, if wanted, is preserved from any existing
 *  entry rather than invented here. */
function defaultCombinerUrl(): string {
    const explicit = env("MCP_COMPANION_COMBINER_URL")
    if (explicit) return explicit
    const host = connectHost(env("PI_MCP_COMBINER_HOST"))
    let port = DEFAULT_PORT
    const raw = env("PI_MCP_COMBINER_PORT")
    if (raw !== undefined) {
        const n = Number(raw)
        if (Number.isInteger(n) && n > 0) port = n
    }
    return `http://${host}:${port}/mcp`
}

function installConfig(ctx: ExtensionCommandContext, pathArg?: string): void {
    const target = pathArg ? expandHome(pathArg) : join(homedir(), ".config", "mcp", "mcp.json")
    const key = "mcp-combiner"

    // Read + parse existing (tolerate absence; refuse to clobber non-JSON).
    let doc: Record<string, unknown> = {}
    if (existsSync(target)) {
        try {
            const parsed = JSON.parse(readFileSync(target, "utf8"))
            if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
                ctx.ui?.notify?.(`mcp-combiner: ${target} is not a JSON object; not overwriting`, "error")
                return
            }
            doc = parsed as Record<string, unknown>
        } catch (e) {
            ctx.ui?.notify?.(`mcp-combiner: ${target} is not valid JSON; not overwriting (${e})`, "error")
            return
        }
    }

    if (typeof doc.mcpServers !== "object" || doc.mcpServers === null) {
        doc.mcpServers = {}
    }
    const servers = doc.mcpServers as Record<string, Record<string, unknown>>
    const prev = (servers[key] ?? {}) as Record<string, unknown>
    const before = JSON.stringify(prev)
    // Preserve any existing url (e.g. a /mcp/<token> grouping path the user set)
    // and any other fields; only ensure the three auth-wiring keys.
    servers[key] = {
        ...prev,
        url: typeof prev.url === "string" && prev.url ? prev.url : defaultCombinerUrl(),
        auth: "bearer",
        bearerTokenEnv: "MCP_COMBINER_AUTH_TOKEN",
    }
    const existed = before !== "{}" && Object.keys(prev).length > 0
    const changed = before !== JSON.stringify(servers[key])

    try {
        mkdirSync(dirname(target), { recursive: true })
        writeFileSync(target, `${JSON.stringify(doc, null, 2)}\n`, "utf8")
    } catch (e) {
        ctx.ui?.notify?.(`mcp-combiner: failed to write ${target} (${e})`, "error")
        return
    }

    const what = existed ? (changed ? "updated" : "already configured") : "added"
    ctx.ui?.notify?.(
        `mcp-combiner: ${what} "${key}" in ${target}\n` +
            `Sends "Authorization: Bearer $MCP_COMBINER_AUTH_TOKEN" when that env var is set ` +
            `(auth:"bearer" both sends the token and suppresses OAuth probing). ` +
            `Run /reload so pi-mcp-adapter re-reads mcp.json.`,
        "info",
    )
}

function makeLog(ctx: ExtensionContext, notify: boolean): LogFn {
    // SAFETY: capture ctx.ui ONCE at call time (the getter asserts staleness; the
    // OBJECT does not) — a returned logger may outlive the ctx (async paths,
    // deferred attaches) and must degrade to stderr, never crash pi 1.0.
    const ctxUi = ctx.ui
    const hasUi = Boolean(ctx.hasUI && ctxUi)
    return (level, message) => {
        const line = `mcp-combiner: ${message}`
        // Pi has no structured plugin log sink like OpenCode's client.app.log; surface
        // through the UI when there is one (and the user has not opted out), else stderr.
        if (notify && hasUi && ctxUi?.notify) {
            let uiLevel: "info" | "warn" | "error" = "info"
            if (level === "warn") uiLevel = "warn"
            else if (level === "error") uiLevel = "error"
            try {
                ctxUi.notify(line, uiLevel)
            } catch {
                process.stderr.write(`${line}\n`)
            }
        } else if (level === "error" || level === "warn") {
            process.stderr.write(`${line}\n`)
        }
    }
}

/** The session's model access for answering sampling requests. Captured once at
 *  session_start (ctx getters assert staleness later); the active model is read
 *  per request so a /model switch applies, falling back to the one seen here. */
function samplingDepsFor(
    ctx: ExtensionContext,
    ui: ExtensionUIContext | undefined,
    configuredModel: string | undefined,
    log: LogFn,
): Omit<SamplingDeps, "settings"> {
    const registry = ctx.modelRegistry
    const sessions = ctx.sessionManager
    let seenModel = ctx.model
    const confirm = ctx.hasUI && ui?.confirm ? ui.confirm.bind(ui) : undefined
    return {
        model: () => {
            if (configuredModel && registry) {
                const slash = configuredModel.indexOf("/")
                const found = registry.find(configuredModel.slice(0, slash), configuredModel.slice(slash + 1))
                if (found) return found
                log("warn", `sampling: model ${configuredModel} not found; using the session's model`)
            }
            try {
                seenModel = ctx.model ?? seenModel
            } catch {
                // a stale ctx: keep the model seen last
            }
            return seenModel
        },
        complete: (model, context, options) => {
            if (!registry) return Promise.reject(new Error("this pi has no model registry for extensions"))
            return registry.complete(model, context, options)
        },
        transcript: () => transcriptOf(sessions?.buildContextEntries?.() ?? []),
        confirm: confirm ? (title, message) => confirm(title, message) : undefined,
        log: (level, message) => log(level, message),
    }
}
