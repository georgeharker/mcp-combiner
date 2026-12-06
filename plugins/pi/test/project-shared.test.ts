// The shared project-file cases (tests/fixtures/project-files.json at the repo
// root), run against the Pi reader. The combiner (Python) and Neovim (Lua)
// suites run the same file, so the three readers can't drift apart.
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { describe, expect, it } from "vitest"
import { DEFAULT_PROJECT_FILES, readProjectConfig } from "../src/client/project-config.js"

type Case = {
    name: string
    files: Record<string, unknown>
    start: string
    client: string
    expect: { disable: string[]; only: string[] | null; sampling: { mode: string; context: boolean } | null }
}

const here = dirname(fileURLToPath(import.meta.url))
const fixture = join(here, "..", "..", "..", "tests", "fixtures", "project-files.json")
const cases = (JSON.parse(readFileSync(fixture, "utf8")) as { cases: Case[] }).cases

function build(root: string, files: Record<string, unknown>): void {
    for (const [rel, content] of Object.entries(files)) {
        const path = join(root, rel)
        if (typeof content === "object" && content !== null && (content as { $dir?: boolean }).$dir) {
            mkdirSync(path, { recursive: true })
            continue
        }
        mkdirSync(dirname(path), { recursive: true })
        writeFileSync(path, typeof content === "string" ? content : JSON.stringify(content))
    }
}

describe("shared project-file cases", () => {
    for (const c of cases) {
        it(c.name, () => {
            const root = realpathSync(mkdtempSync(join(tmpdir(), "proj-shared-")))
            build(root, c.files)
            const start = join(root, c.start)
            mkdirSync(start, { recursive: true })
            const got = readProjectConfig(start, [...DEFAULT_PROJECT_FILES], c.client)
            expect([...got.disable].sort()).toEqual(c.expect.disable)
            expect(got.only ?? null).toEqual(c.expect.only)
            expect(got.sampling ?? null).toEqual(c.expect.sampling)
        })
    }
})
