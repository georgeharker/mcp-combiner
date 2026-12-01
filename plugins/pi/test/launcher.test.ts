import { spawnSync } from "node:child_process"
import { chmodSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { describe, expect, it } from "vitest"
import { LAUNCHER_SCRIPT, launcherCommand, onPath, versionGe } from "../src/launcher.js"

/** A bin dir with fake `mcp-combiner` (reporting *pathVersion*) and `uvx` (whose
 *  `mcp-combiner@<pin> --version` fails when *pinFails*); each prints what ran. */
function fakeBin(opts: { pathVersion?: string; pinFails?: boolean }): string {
    const dir = mkdtempSync(join(tmpdir(), "launcher-"))
    if (opts.pathVersion) {
        const f = join(dir, "mcp-combiner")
        writeFileSync(
            f,
            `#!/bin/sh\nif [ "$1" = "--version" ]; then echo "mcp-combiner ${opts.pathVersion}"; exit 0; fi\necho "RAN path $*"\n`,
        )
        chmodSync(f, 0o755)
    }
    const uvx = join(dir, "uvx")
    writeFileSync(
        uvx,
        [
            "#!/bin/sh",
            'case "$1" in mcp-combiner@*) pinned=1 ;; *) pinned=0 ;; esac',
            `if [ "$2" = "--version" ]; then if [ $pinned = 1 ] && [ "${opts.pinFails ? 1 : 0}" = 1 ]; then exit 1; fi; echo "mcp-combiner 9.9.9"; exit 0; fi`,
            'echo "RAN uvx $*"',
        ].join("\n") + "\n",
    )
    chmodSync(uvx, 0o755)
    return dir
}

function launch(bin: string, min: string, pin: string | undefined): { out: string; err: string } {
    const { cmd, args } = launcherCommand(min, pin)
    const r = spawnSync(cmd, [...args, "--mcp", "--port", "1"], {
        env: { PATH: `${bin}:/usr/bin:/bin` },
        encoding: "utf8",
    })
    return { out: r.stdout.trim(), err: r.stderr.trim() }
}

describe("the combiner launcher", () => {
    it("uses a PATH install at least the pinned version", () => {
        const r = launch(fakeBin({ pathVersion: "0.27.0-dev.3" }), "0.27.0", "0.27.0-dev.9")
        expect(r.out).toBe("RAN path --mcp --port 1")
        expect(r.err).toBe("")
    })

    it("skips a too-old PATH install for the pinned release, saying so", () => {
        const r = launch(fakeBin({ pathVersion: "0.26.3" }), "0.27.0", "0.27.0-dev.9")
        expect(r.out).toBe("RAN uvx mcp-combiner@0.27.0-dev.9 --mcp --port 1")
        expect(r.err).toMatch(/on PATH \(0\.26\.3\) is older than 0\.27\.0/)
    })

    it("falls back to the latest release when the pin can't be fetched", () => {
        const r = launch(fakeBin({ pinFails: true }), "0.27.0", "0.27.0-dev.9")
        expect(r.out).toBe("RAN uvx mcp-combiner --mcp --port 1")
        expect(r.err).toMatch(/pinned release 0\.27\.0-dev\.9 could not be fetched; trying the latest release/)
    })

    it("with no pin, uses the latest release", () => {
        const r = launch(fakeBin({}), "0.8.0", undefined)
        expect(r.out).toBe("RAN uvx mcp-combiner --mcp --port 1")
    })
})

describe("launcher helpers", () => {
    it("compares the dotted-numeric prefix", () => {
        expect(versionGe("0.27.0-dev.3", "0.27.0")).toBe(true)
        expect(versionGe("0.26.9", "0.27.0")).toBe(false)
        expect(versionGe("1.0.0", "0.27.0")).toBe(true)
    })
    it("finds executables on PATH without spawning", () => {
        const bin = fakeBin({ pathVersion: "1.0.0" })
        expect(onPath("mcp-combiner", bin)).toBe(true)
        expect(onPath("definitely-not-here", bin)).toBe(false)
    })
})

describe("the launcher copies stay identical", () => {
    const root = join(__dirname, "..", "..")
    it("in the OpenCode plugin", () => {
        const pi = readFileSync(join(root, "pi", "src", "launcher.ts"), "utf8")
        const oc = readFileSync(join(root, "opencode", "src", "launcher.ts"), "utf8")
        expect(oc).toBe(pi)
    })
    it("in the Claude Code hook", () => {
        const hook = readFileSync(join(root, "claude", "hooks", "start.sh"), "utf8")
        // Up to the script's last line (its own '"'"' escapes also end lines in a quote).
        const m = hook.match(/^_LAUNCHER_SCRIPT='([\s\S]*?exec uvx mcp-combiner "\$@")'$/m)
        expect(m).not.toBeNull()
        // Undo the hook's shell quoting of single quotes ('"'"' -> ').
        expect(m![1].replace(/'"'"'/g, "'")).toBe(LAUNCHER_SCRIPT)
    })
})
