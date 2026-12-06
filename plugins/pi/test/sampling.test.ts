import { mkdtempSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { afterEach, describe, expect, it } from "vitest"
import {
    handleSampling,
    toMcpResult,
    toPiMessages,
    transcriptOf,
    type PiAssistantReply,
    type PiContext,
    type PiModel,
    type SamplingDeps,
    type SamplingSettings,
} from "../src/client/sampling.js"
import { loadSettings } from "../src/client/settings.js"

const MODEL: PiModel = { provider: "anthropic", id: "claude-x", api: "anthropic-messages" }

type Harness = { deps: SamplingDeps; asked: string[]; contexts: PiContext[] }

function harness(settings: SamplingSettings, answers: boolean[] = [], reply?: PiAssistantReply): Harness {
    const asked: string[] = []
    const contexts: PiContext[] = []
    const deps: SamplingDeps = {
        settings,
        model: () => MODEL,
        complete: async (_model, context) => {
            contexts.push(context)
            return reply ?? { content: [{ type: "text", text: "hello back" }], stopReason: "stop" }
        },
        transcript: () => "user: what's the plan?\n\nassistant: ship it",
        confirm: async (title, message) => {
            asked.push(`${title} | ${message}`)
            return answers.shift() ?? false
        },
        log: () => undefined,
    }
    return { deps, asked, contexts }
}

const REQUEST = {
    messages: [{ role: "user", content: { type: "text", text: "say hi" } }],
    systemPrompt: "Be brief.",
    maxTokens: 50,
    includeContext: "thisServer",
}

describe("approval", () => {
    it("ask: confirms the request and the reply, naming who asks", async () => {
        const h = harness({ approval: "ask", context: false }, [true, true])
        const result = await handleSampling(REQUEST, "'cribsheet'", h.deps)
        expect(result).toEqual({
            role: "assistant",
            content: { type: "text", text: "hello back" },
            model: "anthropic/claude-x",
            stopReason: "endTurn",
        })
        expect(h.asked).toHaveLength(2)
        expect(h.asked[0]).toContain("'cribsheet'")
        expect(h.asked[0]).toContain("say hi")
        expect(h.asked[0]).toContain("Conversation: asked for, NOT included (context is off in this client)")
        expect(h.asked[1]).toContain("hello back")
    })

    it("the dialog says when the combiner cut the conversation, and when none was asked for", async () => {
        const cut = harness({ approval: "ask", context: true }, [true, true])
        await handleSampling(
            {
                ...REQUEST,
                includeContext: "none",
                _meta: { "com.georgeharker.mcp-combiner/contextCut": "thisServer" },
            },
            undefined,
            cut.deps,
        )
        expect(cut.asked[0]).toContain("NOT included (the combiner's sampling policy doesn't allow context)")
        const none = harness({ approval: "ask", context: true }, [true, true])
        await handleSampling({ ...REQUEST, includeContext: "none" }, undefined, none.deps)
        expect(none.asked[0]).toContain("Conversation: NOT included.")
    })

    it("each exchange is recorded: who, model, conversation, prompt and outcome", async () => {
        const records: unknown[] = []
        const ok = harness({ approval: "ask", context: false }, [true, true])
        await handleSampling(REQUEST, "'cribsheet'", { ...ok.deps, record: (r) => records.push(r) })
        const declined = harness({ approval: "ask", context: false }, [false])
        await expect(
            handleSampling(REQUEST, "'cribsheet'", { ...declined.deps, record: (r) => records.push(r) }),
        ).rejects.toThrow("declined")
        expect(records).toEqual([
            expect.objectContaining({
                asker: "'cribsheet'",
                model: "anthropic/claude-x",
                conversation: "off in this client",
                prompt: "say hi",
                outcome: "answered",
                reply: "hello back",
            }),
            expect.objectContaining({ outcome: "declined request", conversation: "off in this client" }),
        ])
    })

    it("ask: declining the request never runs the model", async () => {
        const h = harness({ approval: "ask", context: false }, [false])
        await expect(handleSampling(REQUEST, undefined, h.deps)).rejects.toThrow("declined")
        expect(h.contexts).toHaveLength(0)
    })

    it("ask: declining the reply keeps it from the server", async () => {
        const h = harness({ approval: "ask", context: false }, [true, false])
        await expect(handleSampling(REQUEST, undefined, h.deps)).rejects.toThrow("declined to send")
        expect(h.contexts).toHaveLength(1)
    })

    it("ask without a dialog UI declines", async () => {
        const h = harness({ approval: "ask", context: false })
        await expect(handleSampling(REQUEST, undefined, { ...h.deps, confirm: undefined })).rejects.toThrow(
            "no dialog UI",
        )
    })

    it("auto: runs without dialogs", async () => {
        const h = harness({ approval: "auto", context: false })
        const result = await handleSampling(REQUEST, undefined, h.deps)
        expect(result.stopReason).toBe("endTurn")
        expect(h.asked).toEqual([])
    })

    it("off: refuses", async () => {
        const h = harness({ approval: "off", context: false })
        await expect(handleSampling(REQUEST, undefined, h.deps)).rejects.toThrow("turned off")
    })
})

describe("context", () => {
    it("is left out unless allowed", async () => {
        const h = harness({ approval: "auto", context: false })
        await handleSampling(REQUEST, undefined, h.deps)
        expect(h.contexts[0]?.systemPrompt).toBe("Be brief.")
    })

    it("is added to the system prompt when allowed and asked for", async () => {
        const h = harness({ approval: "auto", context: true })
        await handleSampling(REQUEST, undefined, h.deps)
        expect(h.contexts[0]?.systemPrompt).toContain("Be brief.")
        expect(h.contexts[0]?.systemPrompt).toContain("assistant: ship it")
    })

    it("is not added when the server didn't ask", async () => {
        const h = harness({ approval: "auto", context: true })
        await handleSampling({ ...REQUEST, includeContext: "none" }, undefined, h.deps)
        expect(h.contexts[0]?.systemPrompt).toBe("Be brief.")
    })

    it("transcript: user and assistant text only, newest last, capped", () => {
        const entries = [
            { type: "message", message: { role: "user", content: "first" } },
            { type: "message", message: { role: "assistant", content: [{ type: "text", text: "second" }] } },
            { type: "message", message: { role: "toolResult", content: [{ type: "text", text: "tool noise" }] } },
            { type: "compaction", summary: "x" },
        ]
        expect(transcriptOf(entries)).toBe("user: first\n\nassistant: second")
        expect(transcriptOf(entries, 10)).toBe("…nt: second")
        expect(transcriptOf([])).toBeUndefined()
    })
})

describe("tools", () => {
    it("maps tool_use / tool_result both ways", async () => {
        const reply: PiAssistantReply = {
            content: [
                { type: "text", text: "looking" },
                { type: "toolCall", id: "c2", name: "lookup", arguments: { q: "b" } },
            ],
            stopReason: "toolUse",
        }
        const h = harness({ approval: "auto", context: false }, [], reply)
        const result = await handleSampling(
            {
                messages: [
                    { role: "user", content: { type: "text", text: "find a" } },
                    { role: "assistant", content: [{ type: "tool_use", id: "c1", name: "lookup", input: { q: "a" } }] },
                    {
                        role: "user",
                        content: [{ type: "tool_result", toolUseId: "c1", content: [{ type: "text", text: "found a" }] }],
                    },
                ],
                tools: [{ name: "lookup", description: "Look up", inputSchema: { type: "object" } }],
                maxTokens: 100,
            },
            undefined,
            h.deps,
        )
        const sent = h.contexts[0]
        expect(sent?.tools).toEqual([{ name: "lookup", description: "Look up", parameters: { type: "object" } }])
        expect(sent?.messages.map((m) => m.role)).toEqual(["user", "assistant", "toolResult"])
        const toolResult = sent?.messages[2]
        expect(toolResult).toMatchObject({ role: "toolResult", toolCallId: "c1", toolName: "lookup", isError: false })
        expect(result).toEqual({
            role: "assistant",
            content: [
                { type: "text", text: "looking" },
                { type: "tool_use", id: "c2", name: "lookup", input: { q: "b" } },
            ],
            model: "anthropic/claude-x",
            stopReason: "toolUse",
        })
    })

    it("toolChoice none offers no tools", async () => {
        const h = harness({ approval: "auto", context: false })
        await handleSampling(
            { ...REQUEST, tools: [{ name: "t", inputSchema: {} }], toolChoice: { mode: "none" } },
            undefined,
            h.deps,
        )
        expect(h.contexts[0]?.tools).toBeUndefined()
    })

    it("a failed completion is an error, not an empty reply", () => {
        expect(() => toMcpResult({ content: [], stopReason: "error", errorMessage: "rate limited" }, MODEL, false)).toThrow(
            "rate limited",
        )
    })

    it("images pass through to the model", () => {
        const [msg] = toPiMessages(
            [{ role: "user", content: [{ type: "image", data: "AAAA", mimeType: "image/png" }] }],
            MODEL,
            1,
        )
        expect(msg).toEqual({ role: "user", content: [{ type: "image", data: "AAAA", mimeType: "image/png" }], timestamp: 1 })
    })
})

describe("settings", () => {
    const saved = { ...process.env }
    afterEach(() => {
        process.env = { ...saved }
    })

    function file(content: unknown): string {
        const path = join(mkdtempSync(join(tmpdir(), "settings-")), "mcp-combiner.json")
        writeFileSync(path, JSON.stringify(content))
        return path
    }

    it("only the sampling model is a Pi setting (the policy is the combiner's)", () => {
        delete process.env.PI_MCP_COMBINER_SAMPLING_MODEL
        const path = file({ samplingModel: "openai/gpt-x", sampling: { approval: "auto" } })
        const settings = loadSettings(path) as unknown as Record<string, unknown>
        expect(settings.samplingModel).toBe("openai/gpt-x")
        expect(settings.sampling).toBeUndefined()
        process.env.PI_MCP_COMBINER_SAMPLING_MODEL = "anthropic/claude-y"
        expect(loadSettings(path).samplingModel).toBe("anthropic/claude-y")
    })

    it("directTools is a Pi setting", () => {
        expect(loadSettings(file({ directTools: ["combiner__status"] })).directTools).toEqual(["combiner__status"])
        expect(loadSettings(file({ directTools: "search" })).directTools).toBe("search")
        expect(loadSettings(file({ directTools: [1] })).directTools).toBeUndefined()
    })
})
