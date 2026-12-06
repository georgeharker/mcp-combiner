// Sampling bridge: an MCP server's `sampling/createMessage` → a completion on the
// Pi session's model.
//
// A server (through the combiner) asks the client's model to generate a reply:
// messages, an optional system prompt, maxTokens, temperature, and in newer
// revisions tools the model may call. We run it with Pi's model registry (the
// user's configured providers and credentials) and return the assistant reply.
// pi-mcp routes both the handshake revision's server request and the stateless
// revision's mid-call input request here.
//
// The spec asks for a human in the loop. Whether and how much is the combiner's
// sampling policy for the chat (yes/ask/no, mapped here to auto/ask/off):
//   approval "ask"  (default) confirm the request, then the reply before it goes back
//            "auto" run without dialogs (logged)
//            "off"  refuse (the combiner normally refuses first; the capability
//                   is always declared, since the policy can change per chat)
//   context  false (default) `includeContext` is ignored: the server sees only its
//            own messages. true: "thisServer" / "allServers" add the session's
//            recent conversation (text only) to the system prompt.
//   model    "provider/id" to sample with (the samplingModel setting); default:
//            the session's current model.
// Model hints in `modelPreferences` are advisory and not followed: a server
// should not pick what the user pays for.

export type SamplingApproval = "ask" | "auto" | "off"

export type SamplingSettings = {
    approval: SamplingApproval
    context: boolean
    model?: string
}

export const DEFAULT_SAMPLING: SamplingSettings = { approval: "ask", context: false }

export function asSamplingApproval(value: unknown): SamplingApproval | undefined {
    return value === "ask" || value === "auto" || value === "off" ? value : undefined
}

// ── the pi-ai slice we build and read (declared locally, like pi.ts) ──────────

export type PiModel = { provider: string; id: string; api?: string; name?: string }
type PiText = { type: "text"; text: string }
type PiImage = { type: "image"; data: string; mimeType: string }
type PiToolCall = { type: "toolCall"; id: string; name: string; arguments: Record<string, unknown> }
export type PiMessage =
    | { role: "user"; content: (PiText | PiImage)[]; timestamp: number }
    | {
          role: "assistant"
          content: (PiText | PiToolCall)[]
          api: string
          provider: string
          model: string
          usage: PiUsage
          stopReason: "stop" | "toolUse"
          timestamp: number
      }
    | {
          role: "toolResult"
          toolCallId: string
          toolName: string
          content: (PiText | PiImage)[]
          isError: boolean
          timestamp: number
      }
type PiUsage = {
    input: number
    output: number
    cacheRead: number
    cacheWrite: number
    totalTokens: number
    cost: { input: number; output: number; cacheRead: number; cacheWrite: number; total: number }
}
export type PiTool = { name: string; description: string; parameters: Record<string, unknown> }
export type PiContext = { systemPrompt?: string; messages: PiMessage[]; tools?: PiTool[] }
export type PiCompleteOptions = { maxTokens?: number; temperature?: number; signal?: AbortSignal }
export type PiAssistantReply = {
    content: Array<{ type: string; text?: string; id?: string; name?: string; arguments?: unknown }>
    stopReason: string
    errorMessage?: string
    model?: string
    provider?: string
}

/** What handleSampling needs from the Pi session (injected; tests stub it). */
export type SamplingDeps = {
    settings: SamplingSettings
    /** The model to sample with, or undefined when none is available. */
    model: () => PiModel | undefined
    complete: (model: PiModel, context: PiContext, options: PiCompleteOptions) => Promise<PiAssistantReply>
    /** The session's recent conversation as text (only read when context is allowed). */
    transcript: () => string | undefined
    /** Dialog UI; undefined when there's none (ask mode then declines). */
    confirm?: (title: string, message: string) => Promise<boolean>
    log: (level: "info" | "warn", message: string) => void
    /** Records the exchange in the session (a custom entry; never sent to the model). */
    record?: (entry: SamplingRecord) => void
}

/** The session record of one sampling request: who asked, with what, whether
 *  the conversation went to the model (and if not, why), and the outcome. */
export type SamplingRecord = {
    asker: string
    model?: string
    approval: SamplingApproval
    conversation: "included" | "not asked for" | "off in this client" | "not allowed by the combiner"
    systemPrompt?: string
    prompt: string
    maxTokens?: number
    outcome: "answered" | "declined request" | "declined reply" | "failed"
    reply?: string
    error?: string
}

// ── MCP shapes (loose: read defensively) ──────────────────────────────────────

type McpBlock = Record<string, unknown>
type McpMessage = { role: "user" | "assistant"; content: McpBlock[] }

function isRecord(v: unknown): v is Record<string, unknown> {
    return typeof v === "object" && v !== null && !Array.isArray(v)
}

function blocksOf(content: unknown): McpBlock[] {
    if (Array.isArray(content)) return content.filter(isRecord)
    return isRecord(content) ? [content] : []
}

function messagesOf(params: Record<string, unknown>): McpMessage[] {
    const raw = Array.isArray(params.messages) ? params.messages : []
    return raw
        .filter(isRecord)
        .map((m) => ({ role: m.role === "assistant" ? "assistant" : "user", content: blocksOf(m.content) }))
}

function textOrImage(block: McpBlock): PiText | PiImage | undefined {
    if (block.type === "text" && typeof block.text === "string") return { type: "text", text: block.text }
    if (block.type === "image" && typeof block.data === "string" && typeof block.mimeType === "string") {
        return { type: "image", data: block.data, mimeType: block.mimeType }
    }
    if (block.type === "audio") return { type: "text", text: "[audio omitted: not supported by this client]" }
    return undefined
}

const ZERO_USAGE: PiUsage = {
    input: 0,
    output: 0,
    cacheRead: 0,
    cacheWrite: 0,
    totalTokens: 0,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
}

/** MCP sampling messages → pi-ai messages. A user turn's tool_result blocks
 *  become toolResult messages (named from the matching tool_use); an assistant
 *  turn's tool_use blocks become toolCalls. */
export function toPiMessages(messages: McpMessage[], model: PiModel, now = Date.now()): PiMessage[] {
    const toolNames = new Map<string, string>()
    const out: PiMessage[] = []
    for (const message of messages) {
        if (message.role === "assistant") {
            const content: (PiText | PiToolCall)[] = []
            for (const block of message.content) {
                if (block.type === "tool_use" && typeof block.id === "string" && typeof block.name === "string") {
                    toolNames.set(block.id, block.name)
                    content.push({
                        type: "toolCall",
                        id: block.id,
                        name: block.name,
                        arguments: isRecord(block.input) ? block.input : {},
                    })
                } else if (block.type === "text" && typeof block.text === "string") {
                    content.push({ type: "text", text: block.text })
                }
            }
            out.push({
                role: "assistant",
                content,
                api: model.api ?? "",
                provider: model.provider,
                model: model.id,
                usage: ZERO_USAGE,
                stopReason: content.some((c) => c.type === "toolCall") ? "toolUse" : "stop",
                timestamp: now,
            })
            continue
        }
        const userContent: (PiText | PiImage)[] = []
        for (const block of message.content) {
            if (block.type === "tool_result" && typeof block.toolUseId === "string") {
                const content = blocksOf(block.content)
                    .map(textOrImage)
                    .filter((c): c is PiText | PiImage => c !== undefined)
                out.push({
                    role: "toolResult",
                    toolCallId: block.toolUseId,
                    toolName: toolNames.get(block.toolUseId) ?? "tool",
                    content,
                    isError: block.isError === true,
                    timestamp: now,
                })
                continue
            }
            const piBlock = textOrImage(block)
            if (piBlock) userContent.push(piBlock)
        }
        if (userContent.length) out.push({ role: "user", content: userContent, timestamp: now })
    }
    return out
}

/** pi-ai's reply → an MCP CreateMessageResult. With tools offered the content is a
 *  list (tool_use blocks included); otherwise a single text block, as the
 *  pre-tools revision expects. */
export function toMcpResult(reply: PiAssistantReply, model: PiModel, toolsOffered: boolean): Record<string, unknown> {
    if (reply.stopReason === "error" || reply.stopReason === "aborted") {
        throw new Error(`sampling failed: ${reply.errorMessage ?? reply.stopReason}`)
    }
    const blocks: Record<string, unknown>[] = []
    for (const c of reply.content) {
        if (c.type === "text" && typeof c.text === "string") blocks.push({ type: "text", text: c.text })
        else if (c.type === "toolCall" && toolsOffered && typeof c.id === "string" && typeof c.name === "string") {
            blocks.push({ type: "tool_use", id: c.id, name: c.name, input: isRecord(c.arguments) ? c.arguments : {} })
        }
    }
    const stopReason =
        reply.stopReason === "stop"
            ? "endTurn"
            : reply.stopReason === "length"
              ? "maxTokens"
              : reply.stopReason === "toolUse"
                ? "toolUse"
                : reply.stopReason
    const modelName = `${reply.provider ?? model.provider}/${reply.model ?? model.id}`
    if (toolsOffered) return { role: "assistant", content: blocks, model: modelName, stopReason }
    const text = blocks
        .map((b) => (typeof b.text === "string" ? b.text : ""))
        .filter(Boolean)
        .join("\n")
    return { role: "assistant", content: { type: "text", text }, model: modelName, stopReason }
}

function toolsOf(params: Record<string, unknown>): PiTool[] | undefined {
    if (!Array.isArray(params.tools) || !params.tools.length) return undefined
    const choice = isRecord(params.toolChoice) ? params.toolChoice.mode : undefined
    if (choice === "none") return undefined
    return params.tools.filter(isRecord).map((t) => ({
        name: String(t.name ?? "tool"),
        description: typeof t.description === "string" ? t.description : "",
        parameters: isRecord(t.inputSchema) ? t.inputSchema : { type: "object", properties: {} },
    }))
}

function excerpt(text: string, max: number): string {
    const flat = text.replace(/\s+/g, " ").trim()
    return flat.length > max ? `${flat.slice(0, max)}…` : flat
}

function lastText(messages: McpMessage[]): string {
    for (let i = messages.length - 1; i >= 0; i--) {
        const text = messages[i].content
            .map((b) => (b.type === "text" && typeof b.text === "string" ? b.text : ""))
            .join(" ")
            .trim()
        if (text) return text
    }
    return ""
}

/** Answer one sampling request. *asker* names who is asking, ready to show
 *  ("'cribsheet'", "the server running cribsheet_note_read"). Throws (the server
 *  sees an error) when it is declined, can't be asked about, or the model fails. */
export async function handleSampling(
    raw: unknown,
    asker: string | undefined,
    deps: SamplingDeps,
    signal?: AbortSignal,
): Promise<Record<string, unknown>> {
    const { settings } = deps
    if (settings.approval === "off") throw new Error("sampling is turned off in this client")
    const params = isRecord(raw) ? raw : {}
    const who = asker ?? "an MCP server"
    const model = deps.model()
    if (!model) throw new Error("no model is available to sample with")

    const messages = messagesOf(params)
    const tools = toolsOf(params)
    const maxTokens = typeof params.maxTokens === "number" && params.maxTokens > 0 ? params.maxTokens : undefined
    const temperature = typeof params.temperature === "number" ? params.temperature : undefined
    const include = params.includeContext
    const wantsContext = include === "thisServer" || include === "allServers"
    const transcript = wantsContext && settings.context ? deps.transcript() : undefined
    let systemPrompt = typeof params.systemPrompt === "string" ? params.systemPrompt : undefined
    if (transcript) {
        systemPrompt = `${systemPrompt ? `${systemPrompt}\n\n` : ""}Recent conversation in the client:\n${transcript}`
    }
    if (tools && isRecord(params.toolChoice) && params.toolChoice.mode === "required") {
        systemPrompt = `${systemPrompt ? `${systemPrompt}\n\n` : ""}You must call one of the provided tools.`
    }

    const record = (outcome: SamplingRecord["outcome"], extra: Partial<SamplingRecord> = {}): void => {
        try {
            deps.record?.({
                asker: who,
                model: `${model.provider}/${model.id}`,
                approval: settings.approval,
                conversation: conversationOf(params, wantsContext, Boolean(transcript)),
                ...(typeof params.systemPrompt === "string" ? { systemPrompt: excerpt(params.systemPrompt, 2000) } : {}),
                prompt: excerpt(lastText(messages), 2000),
                ...(maxTokens ? { maxTokens } : {}),
                outcome,
                ...extra,
            })
        } catch {
            // recording must never break the answer
        }
    }

    if (settings.approval === "ask") {
        if (!deps.confirm) throw new Error("sampling needs approval and this session has no dialog UI")
        const lines = [
            `${who} asks the model (${model.provider}/${model.id}) to generate a reply.`,
            params.systemPrompt ? `System prompt: ${excerpt(String(params.systemPrompt), 200)}` : "",
            `Last message: ${excerpt(lastText(messages), 300) || "(none)"}`,
            maxTokens ? `Up to ${maxTokens} tokens.` : "",
            tools ? `It may call ${tools.length} tool(s): ${tools.map((t) => t.name).join(", ")}.` : "",
            conversationNote(params, wantsContext, Boolean(transcript)),
        ].filter(Boolean)
        if (!(await deps.confirm(`Sampling request from ${who}`, lines.join("\n")))) {
            record("declined request")
            throw new Error("the user declined the sampling request")
        }
    }

    const context: PiContext = { messages: toPiMessages(messages, model), ...(tools ? { tools } : {}) }
    if (systemPrompt) context.systemPrompt = systemPrompt
    let reply: PiAssistantReply
    try {
        reply = await deps.complete(model, context, { maxTokens, temperature, signal })
    } catch (e) {
        record("failed", { error: e instanceof Error ? e.message : String(e) })
        throw e
    }
    const result = toMcpResult(reply, model, Boolean(tools))
    const content = result.content
    const replyText = Array.isArray(content)
        ? content.map((b) => (isRecord(b) && typeof b.text === "string" ? b.text : `[${String(b.type)}]`)).join(" ")
        : isRecord(content) && typeof content.text === "string"
          ? content.text
          : ""

    if (settings.approval === "ask" && deps.confirm) {
        if (!(await deps.confirm(`Send this reply to ${who}?`, excerpt(replyText, 600) || "(empty reply)"))) {
            record("declined reply", { reply: excerpt(replyText, 2000) })
            throw new Error("the user declined to send the sampled reply")
        }
    } else {
        deps.log(
            "info",
            `sampling: answered ${who} with ${model.provider}/${model.id} ` +
                `(${transcript ? "conversation included" : "no conversation"})`,
        )
    }
    record("answered", { reply: excerpt(replyText, 2000) })
    return result
}

/** The ``_meta`` key the combiner puts on a request whose includeContext its
 *  policy cut (the value asked for; handshake revision only). */
const CONTEXT_CUT_META_KEY = "com.georgeharker.mcp-combiner/contextCut"

/** The dialog line saying whether the conversation goes to the model. Always
 *  present, so "context off" is visible rather than just absent. */
function conversationOf(
    params: Record<string, unknown>,
    wantsContext: boolean,
    included: boolean,
): SamplingRecord["conversation"] {
    if (included) return "included"
    if (wantsContext) return "off in this client"
    const meta = isRecord(params._meta) ? params._meta : {}
    if (typeof meta[CONTEXT_CUT_META_KEY] === "string") return "not allowed by the combiner"
    return "not asked for"
}

function conversationNote(params: Record<string, unknown>, wantsContext: boolean, included: boolean): string {
    switch (conversationOf(params, wantsContext, included)) {
        case "included":
            return "Conversation: your recent messages WILL be included."
        case "off in this client":
            return "Conversation: asked for, NOT included (context is off in this client)."
        case "not allowed by the combiner":
            return "Conversation: asked for, NOT included (the combiner's sampling policy doesn't allow context)."
        default:
            return "Conversation: NOT included."
    }
}

/** The session's recent conversation as plain text (user and assistant text
 *  only; tool traffic and thinking left out), newest last, capped at *maxChars*. */
export function transcriptOf(entries: unknown[], maxChars = 12_000): string | undefined {
    const lines: string[] = []
    for (const entry of entries) {
        if (!isRecord(entry) || entry.type !== "message" || !isRecord(entry.message)) continue
        const { role, content } = entry.message
        if (role !== "user" && role !== "assistant") continue
        const text =
            typeof content === "string"
                ? content
                : Array.isArray(content)
                  ? content
                        .map((b) => (isRecord(b) && b.type === "text" && typeof b.text === "string" ? b.text : ""))
                        .filter(Boolean)
                        .join("\n")
                  : ""
        if (text.trim()) lines.push(`${role}: ${text.trim()}`)
    }
    if (!lines.length) return undefined
    let out = lines.join("\n\n")
    if (out.length > maxChars) out = `…${out.slice(out.length - maxChars)}`
    return out
}
