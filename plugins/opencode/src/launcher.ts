// The combiner launcher: the uvx route as one command that decides WHEN IT RUNS, so
// the plugin never waits on uvx (a cold `uvx mcp-combiner@<pin>` fetch can take many
// seconds). The plugins check PATH themselves first (pathVersion: local, bounded) and
// run a new-enough `mcp-combiner` directly; the launcher is used otherwise, and by the
// Claude hook when it only attaches. Kept identical in plugins/pi/src/launcher.ts and
// plugins/opencode/src/launcher.ts (a test also checks the hook's copy).
//
// The order is the rule shared with svg-mcp's and cribsheet's plugins (after the
// explicit overrides, which the caller handles):
//   1. `mcp-combiner` on PATH, only if its version is at least the minimum (the
//      plugin's pinned version, never below the floor; dotted-numeric prefix);
//   2. the pinned release via uvx;
//   3. the latest release via uvx, saying so on stderr ("trying the latest release").
// stderr lands in the combiner's capture log (sharedserver --log-file).

import { spawn, spawnSync } from "node:child_process"
import { accessSync, constants } from "node:fs"
import { delimiter, join } from "node:path"

export const LAUNCHER_SCRIPT = [
    'min="$1"; pin="$2"; shift 2',
    "ver_ge() {",
    `  awk -v a="$1" -v b="$2" 'BEGIN { split(a, x, /[^0-9]+/); split(b, y, /[^0-9]+/);`,
    "    for (i = 1; i <= 3; i++) { if (x[i] + 0 > y[i] + 0) exit 0; if (x[i] + 0 < y[i] + 0) exit 1 }",
    "    exit 0 }'",
    "}",
    "if command -v mcp-combiner >/dev/null 2>&1; then",
    "  have=$(mcp-combiner --version 2>/dev/null | awk '{print $2}')",
    '  if [ -n "$have" ] && ver_ge "$have" "$min"; then exec mcp-combiner "$@"; fi',
    '  echo "mcp-combiner: the mcp-combiner on PATH (${have:-unknown version}) is older than $min; using the pinned release" >&2',
    "fi",
    'if [ -n "$pin" ]; then',
    '  if uvx "mcp-combiner@$pin" --version >/dev/null 2>&1; then exec uvx "mcp-combiner@$pin" "$@"; fi',
    '  echo "mcp-combiner: the pinned release $pin could not be fetched; trying the latest release" >&2',
    "fi",
    'exec uvx mcp-combiner "$@"',
].join("\n")

/** The launcher as a command: `sh -c <script> mcp-combiner-launcher <min> <pin>`;
 *  the serve arguments are appended after it. */
export function launcherCommand(min: string, pin: string | undefined): { cmd: string; args: string[] } {
    return { cmd: "sh", args: ["-c", LAUNCHER_SCRIPT, "mcp-combiner-launcher", min, pin ?? ""] }
}

/** Whether *name* is an executable on PATH, without spawning anything. */
export function onPath(name: string, envPath = process.env.PATH ?? ""): boolean {
    for (const dir of envPath.split(delimiter)) {
        if (!dir) continue
        try {
            accessSync(join(dir, name), constants.X_OK)
            return true
        } catch {
            // not here
        }
    }
    return false
}

/** Run *cmd* in the background; resolves to its exit status and stdout. */
function run(cmd: string, args: string[], env: NodeJS.ProcessEnv): Promise<{ code: number | null; out: string }> {
    return new Promise((resolve) => {
        try {
            const child = spawn(cmd, args, { stdio: ["ignore", "pipe", "ignore"], env })
            let out = ""
            child.stdout?.on("data", (d: Buffer) => (out += d.toString()))
            child.on("error", () => resolve({ code: null, out }))
            child.on("exit", (code) => resolve({ code, out }))
        } catch {
            resolve({ code: null, out: "" })
        }
    })
}

/** a >= b on the dotted-numeric prefix (0.27.0-dev.7 counts as 0.27.0). */
export function versionGe(a: string, b: string): boolean {
    const x = a.split(/[^0-9]+/).map(Number)
    const y = b.split(/[^0-9]+/).map(Number)
    for (let i = 0; i < 3; i++) {
        const p = x[i] || 0
        const q = y[i] || 0
        if (p !== q) return p > q
    }
    return true
}

/** The version of the `mcp-combiner` on PATH, if there is one: a local
 *  `--version`, bounded at 5 s (no fetch is involved). Undefined when it isn't on
 *  PATH or doesn't answer. */
export function pathVersion(env: NodeJS.ProcessEnv = process.env): string | undefined {
    if (!onPath("mcp-combiner", env.PATH)) return undefined
    const r = spawnSync("mcp-combiner", ["--version"], { stdio: "pipe", env, encoding: "utf8", timeout: 5_000 })
    if (r.error || r.status !== 0) return undefined
    return (r.stdout ?? "").trim().split(/\s+/)[1] || undefined
}

/** After THIS plugin launched the combiner through the uvx launcher: check in the
 *  background whether the pinned release could be fetched, and warn if not (the
 *  launcher then tried the latest). Never blocks; a probe that is killed or can't
 *  start says nothing. */
export function warnIfPinUnfetchable(
    pin: string | undefined,
    warn: (message: string) => void,
    env: NodeJS.ProcessEnv = process.env,
): void {
    if (!pin) return
    void run("uvx", [`mcp-combiner@${pin}`, "--version"], env).then(({ code }) => {
        if (code !== 0 && code !== null)
            warn(
                `the pinned mcp-combiner ${pin} could not be fetched; trying the latest release. ` +
                    "The plugin and combiner versions may not match.",
            )
    })
}
