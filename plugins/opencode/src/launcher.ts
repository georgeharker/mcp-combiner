// The combiner launcher: one command that picks which mcp-combiner to run WHEN IT
// RUNS, so the extension never blocks on probing (a cold `uvx mcp-combiner@<pin>`
// fetch can take many seconds, and attaching to a running combiner needs no probe at
// all). Kept identical in plugins/pi/src/launcher.ts and plugins/opencode/src/launcher.ts.
//
// The order is the rule shared with svg-mcp's and cribsheet's plugins (after the
// explicit overrides, which the caller handles):
//   1. `mcp-combiner` on PATH, only if its version is at least the minimum (the
//      plugin's pinned version, never below the floor; dotted-numeric prefix);
//   2. the pinned release via uvx;
//   3. the latest release via uvx, saying so on stderr ("trying the latest release").
// stderr lands in the combiner's capture log (sharedserver --log-file).

import { spawn } from "node:child_process"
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

/** After THIS plugin launched the combiner through the launcher: check in the
 *  background which way it went, and warn when it skipped a too-old PATH install or
 *  couldn't fetch the pinned release. Never blocks. */
export function warnIfLauncherFellBack(
    min: string,
    pin: string | undefined,
    warn: (message: string) => void,
    env: NodeJS.ProcessEnv = process.env,
): void {
    void (async () => {
        if (onPath("mcp-combiner", env.PATH)) {
            const { code, out } = await run("mcp-combiner", ["--version"], env)
            const have = out.trim().split(/\s+/)[1] ?? ""
            if (code === 0 && have && versionGe(have, min)) return // PATH used
            warn(
                `the mcp-combiner on PATH (${have || "unknown version"}) is older than ${min}, so it ` +
                    "wasn't used. Upgrade it (uv tool install --upgrade mcp-combiner, or your venv).",
            )
        }
        if (!pin) return
        const { code } = await run("uvx", [`mcp-combiner@${pin}`, "--version"], env)
        if (code !== 0 && code !== null)
            warn(
                `the pinned mcp-combiner ${pin} could not be fetched; trying the latest release. ` +
                    "The plugin and combiner versions may not match.",
            )
    })()
}
