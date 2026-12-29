import type { Context } from "@earendil-works/chord/context";
import type { JsonObject } from "@earendil-works/pi-ai";
import { ROOT_CONVERSATION_ID, defineDoc, defineTool } from "@earendil-works/pi-durable";
import type { ToolExecutionApi } from "@earendil-works/pi-durable";
import type { Tx } from "@earendil-works/pi-durable";
import type { ConversationId } from "@earendil-works/pi-durable";
import type { ToolRegistration } from "@earendil-works/pi-durable";
import {
  McpClient,
  McpConnectionClosedError,
  McpTimeoutError,
  StreamableHttpTransport,
  normalizeMcpInputSchema,
  toLlmContent,
} from "@earendil-works/pi-mcp";
import type {
  CallToolResult,
  JsonRpcMessage,
  McpTransport,
  McpTransportSendOptions,
  Tool as McpTool,
} from "@earendil-works/pi-mcp";
import {
  argumentChecker,
  checkReadReply,
  hasReplySchema,
  itemProblems,
  proposalProblems,
  writeReplyFits,
} from "./checks.ts";
import type { CheckSettings } from "./checks.ts";
import { pause } from "./run_control.ts";
import { ORCHESTRATOR } from "./roles.ts";
import type { Role, SubagentRole } from "./roles.ts";
import type { RunControl } from "./run_control.ts";
import type { TraceSession } from "./tracing.ts";
import { sha256 } from "./versions.ts";
import type { Versions } from "./versions.ts";

export const GUARD_STATUS_META = "supply-chain-guard/status";
export const GUARD_HOLD_ID_META = "supply-chain-guard/hold_id";
export const READ_NOTES = "read_memory";
/** Writes a note. It is not a proposal, and never a safe replay, whatever the guard's annotation says. */
export const SAVE_NOTE = "save_memory";

export type ProposalStatus =
  | "started"
  | "allowed"
  | "blocked"
  | "held"
  | "outcome_unknown"
  | "ran_not_logged";

export type ReviewState = {
  proposalStarted: boolean;
  proposalTool: string | null;
  proposalStatus: ProposalStatus | null;
  holdId: number | null;
  guardReason: string | null;
  guardMessage: string | null;
  // Saved when the review starts, because Pi keeps the first run's instructions on a resume.
  startedAt?: number;
  versions?: Versions;
  /** The request the review was started with. */
  request?: string;
  // Set when the agent ends the review itself. A resume does not go on.
  ended?: { status: EndStatus; message: string };
  // Each role's instructions, saved with the versions so that a sub-agent started after a restart gets the same ones.
  prompts?: Record<Role, string>;
  // The sub-agent conversations of this review, oldest first.
  subagents?: Array<{ role: SubagentRole; conversationId: ConversationId }>;
  // The documents the guard returned to this team, as the code saw them read.
  documentsRead?: Array<{ id: string; role: Role }>;
  // Every draft change that went to the verifier, oldest first.
  drafts?: Draft[];
  // A hash of every note this review sent to be saved, and did not hear a refusal for.
  notes?: string[];
};

/** The arguments of a proposal. */
export type DraftValues = { [name: string]: string | number | boolean | null };

export type Draft = {
  values: DraftValues;
  /** null while the verifier has not answered. */
  verdict: "pass" | "object" | "failed" | null;
  problems: string[];
  unverified_claims: string[];
};

export type EndStatus =
  | "agent_check_failed"
  | "turn_limit"
  | "stopped"
  | "time_limit"
  | "cost_limit"
  | "daily_cost_limit"
  | "broken_tool_calls"
  | "verifier_objected"
  | "verifier_failed";

export const ReviewDoc = defineDoc<ReviewState>({
  kind: "quillmere.review",
  version: 1,
  scope: "conversation",
  history: "latest",
  fork: "initial",
  initial: () => ({
    proposalStarted: false,
    proposalTool: null,
    proposalStatus: null,
    holdId: null,
    guardReason: null,
    guardMessage: null,
  }),
  checkpointWhen: () => true,
});

/** Records why the review ends. The first reason stays. */
export async function markEnded(tx: Tx, status: EndStatus, message: string): Promise<string> {
  // The review's record is the root conversation's, also when a sub-agent is the one that ends it.
  const doc = await tx.doc(ReviewDoc, ROOT_CONVERSATION_ID);
  // A verifier status says that nothing was sent, so a claimed proposal never gets one.
  if (doc.proposalStarted && (status === "verifier_objected" || status === "verifier_failed")) {
    return message;
  }
  doc.ended ??= { status, message };
  return doc.ended.message;
}

export function stopOrTimeMessage(cause: "stopped" | "time_limit", timeoutMinutes: number): string {
  return cause === "stopped" ? "Stopped on request." : `Limit reached: ${timeoutMinutes} minutes.`;
}

/** A read that got no answer may be asked again. A refusal or an error from the guard may not. */
function gotNoAnswer(err: unknown): boolean {
  return (
    err instanceof McpTimeoutError ||
    err instanceof McpConnectionClosedError ||
    (err instanceof TypeError && (err.message === "fetch failed" || err.message === "terminated"))
  );
}

export type GuardConnection = {
  tools: McpTool[];
  /** A call with this connection's token. The token itself is not readable from here. */
  callTool: McpClient["callTool"];
  close: () => Promise<void>;
};

export function isReadOnlyTool(tool: McpTool): boolean {
  return tool.annotations?.readOnlyHint === true;
}

class TraceparentTransport implements McpTransport {
  readonly sendsHeaders: boolean;
  private inner: StreamableHttpTransport;
  private tracing: TraceSession | null;

  constructor(inner: StreamableHttpTransport, tracing: TraceSession | null) {
    this.inner = inner;
    this.tracing = tracing;
    this.sendsHeaders = inner.sendsHeaders;
  }

  get sessionId(): string | undefined {
    return this.inner.sessionId;
  }

  start(): Promise<void> {
    return this.inner.start();
  }

  setProtocolVersion(version: string): void {
    this.inner.setProtocolVersion(version);
  }

  send(message: JsonRpcMessage, options?: McpTransportSendOptions): Promise<void> {
    return this.inner.send(withTraceparent(message, this.tracing?.traceparent() ?? null), options);
  }

  close(): Promise<void> {
    return this.inner.close();
  }

  onMessage(listener: (message: JsonRpcMessage) => void): () => void {
    return this.inner.onMessage(listener);
  }

  onError(listener: (error: Error) => void): () => void {
    return this.inner.onError(listener);
  }

  onClose(listener: () => void): () => void {
    return this.inner.onClose(listener);
  }
}

function withTraceparent(message: JsonRpcMessage, traceparent: string | null): JsonRpcMessage {
  if (!traceparent || !("method" in message) || message.method !== "tools/call") {
    return message;
  }
  const params = (message.params ?? {}) as Record<string, unknown>;
  const meta = (params._meta && typeof params._meta === "object")
    ? { ...(params._meta as Record<string, unknown>) }
    : {};
  meta.traceparent = traceparent;
  return { ...message, params: { ...params, _meta: meta } };
}

export async function connectGuard(
  guardUrl: string,
  token: string,
  timeoutMs: number,
  tracing: TraceSession | null = null,
): Promise<GuardConnection> {
  const client = new McpClient({
    name: "quillmere-reference-agent",
    version: "0.1.0",
    requestTimeoutMs: timeoutMs,
    connectTimeoutMs: timeoutMs,
  });
  const http = new StreamableHttpTransport({
    url: guardUrl,
    headers: { Authorization: `Bearer ${token}` },
    openGetStream: false,
  });
  const transport = new TraceparentTransport(http, tracing);
  try {
    await client.connect(transport);
    const tools = await client.listTools({ timeoutMs });
    return {
      tools,
      callTool: client.callTool.bind(client),
      close: async () => {
        try {
          await client.close();
        } catch {
          // Ignore close errors during shutdown.
        }
      },
    };
  } catch (err) {
    try {
      await client.close();
    } catch {
      // Ignore close errors after a failed connect.
    }
    throw err;
  }
}

function textFromResult(result: CallToolResult): string {
  const parts: string[] = [];
  for (const block of result.content) {
    if (block.type === "text" && block.text.length > 0) {
      parts.push(block.text);
    }
  }
  return parts.join("\n").trim();
}

function parseHoldId(meta: Record<string, unknown> | undefined): number | null {
  const raw = meta?.[GUARD_HOLD_ID_META];
  if (typeof raw === "number" && Number.isFinite(raw)) {
    return raw;
  }
  return null;
}

function parseProposalReply(result: CallToolResult): {
  status: Exclude<ProposalStatus, "started">;
  holdId: number | null;
  reason: string | null;
  message: string;
} {
  const meta = result._meta;
  const rawStatus = meta?.[GUARD_STATUS_META];
  const body = textFromResult(result);

  if (rawStatus === "allowed") {
    return {
      status: "allowed",
      holdId: null,
      reason: null,
      message: "Change made.",
    };
  }
  if (rawStatus === "blocked") {
    return {
      status: "blocked",
      holdId: null,
      reason: body || "Blocked by guard.",
      message: body || "Blocked. Nothing was done.",
    };
  }
  if (rawStatus === "held") {
    const holdId = parseHoldId(meta);
    const holdLabel = holdId === null ? "unknown" : String(holdId);
    return {
      status: "held",
      holdId,
      reason: null,
      message: `Nothing has changed. Held as hold #${holdLabel}.`,
    };
  }
  if (rawStatus === "ran_not_logged") {
    return {
      status: "ran_not_logged",
      holdId: null,
      reason: body || null,
      message: "Outcome unknown, a person must check. The tool ran, but the guard could not log the outcome.",
    };
  }
  // Missing, unexpected, or explicit outcome_unknown status on a change always becomes outcome_unknown.
  return {
    status: "outcome_unknown",
    holdId: null,
    reason: body || null,
    message: "Outcome unknown, a person must check.",
  };
}

function redactResultSecrets(result: CallToolResult, redact: (text: string) => string): CallToolResult {
  return {
    ...result,
    content: result.content.map((block) =>
      block.type === "text" ? { ...block, text: redact(block.text) } : block
    ),
  };
}

function toJsonParameters(schema: Record<string, unknown>): JsonObject {
  return normalizeMcpInputSchema(schema) as JsonObject;
}

export type GuardToolOptions = {
  role: Role;
  connection: GuardConnection;
  /** The guard tools this role is offered. */
  tools: McpTool[];
  timeoutMs: number;
  /** Replaces every token and key in a text. */
  redact: (text: string) => string;
  tracing: TraceSession | null;
  checks: CheckSettings;
  review: { sku: string; site: string };
  control: RunControl;
  readRetries: number;
  timeoutMinutes: number;
  /** The most notes one review may save. */
  maxNotes: number;
  /** Judges a draft change before it is sent: null lets it go, else what the caller is told. */
  verify?: (
    draft: Record<string, unknown>,
    api: ToolExecutionApi,
    context: Context,
  ) => Promise<ReturnType<typeof refusal> | null>;
};

export function refusal(text: string, terminate = false) {
  return {
    isError: true,
    output: [{ type: "text" as const, text }],
    ...(terminate ? { control: { terminate: true } } : {}),
  };
}

/** Ends the review if a stop or the time limit is due, and says why. */
export async function endIfDue(
  api: ToolExecutionApi,
  control: RunControl,
  timeoutMinutes: number,
  context: Context,
): Promise<string | null> {
  const cause = control.cause();
  if (cause === null) {
    return null;
  }
  return api.commit((tx) => markEnded(tx, cause, stopOrTimeMessage(cause, timeoutMinutes)), context);
}

type ToolCall = {
  options: GuardToolOptions;
  args: Record<string, unknown>;
  api: ToolExecutionApi;
  context: Context;
};

/** Sends one note to the guard, once. It is counted before it is sent, so a rerun never sends it again. */
async function saveNote({ options, args, api, context }: ToolCall) {
  const { connection, timeoutMs, redact, tracing, checks, review, control, role, maxNotes } = options;
  if (role !== ORCHESTRATOR) {
    return refusal(`Refused: ${role} only reads, so nothing was sent.`);
  }
  if ((await api.snapshot(ReviewDoc, ROOT_CONVERSATION_ID, context))?.proposalStarted) {
    return refusal("Review stopped after a proposal was started.", true);
  }
  const problems = checks.enabled ? itemProblems(args, review) : [];
  if (problems.length > 0) {
    return refusal(`The agent's own check refused the note, so nothing was sent: ${problems.join("; ")}.`);
  }
  const note = sha256(JSON.stringify([args.sku, args.site, args.kind, args.text]));
  const refused = await api.commit(async (tx) => {
    const doc = await tx.doc(ReviewDoc, ROOT_CONVERSATION_ID);
    const notes = doc.notes ?? [];
    if (notes.includes(note)) {
      return "This note was already sent to be saved. Never send it again.";
    }
    if (notes.length >= maxNotes) {
      return `No more notes may be saved in this review: ${maxNotes} is the limit.`;
    }
    doc.notes = [...notes, note];
    return null;
  }, context);
  if (refused !== null) {
    return refusal(refused);
  }

  const span = tracing?.startTool(SAVE_NOTE, args, role, api.callId) ?? null;
  const unsure = "The note may not have been saved. Do not send it again.";
  let status: string | null = null;
  let text: string;
  try {
    const signal = AbortSignal.any([control.signal, ...(context.abortSignal ? [context.abortSignal] : [])]);
    const result = redactResultSecrets(await connection.callTool(SAVE_NOTE, args, { timeoutMs, signal }), redact);
    const raw = result._meta?.[GUARD_STATUS_META];
    status = typeof raw === "string" ? raw : null;
    const body = textFromResult(result);
    const saved = status === "allowed" && (!checks.enabled || writeReplyFits(SAVE_NOTE, body));
    text = saved ? body : status === "blocked" ? body || "Blocked. Nothing was done." : unsure;
    tracing?.finishTool(span, text, status, null);
    if (saved) {
      return { isError: false, output: [{ type: "text" as const, text }] };
    }
  } catch (err) {
    const detail = redact(err instanceof Error ? err.message : String(err));
    text = unsure;
    tracing?.finishTool(span, text, status, null, detail);
  }
  if (status === "blocked") {
    // Nothing was done, so it does not count towards the limit.
    await api.commit(async (tx) => {
      const doc = await tx.doc(ReviewDoc, ROOT_CONVERSATION_ID);
      doc.notes = (doc.notes ?? []).filter((one) => one !== note);
      return undefined;
    }, context);
  }
  return refusal(text);
}

export function buildGuardTools(options: GuardToolOptions): ToolRegistration[] {
  const { role, connection, timeoutMs, redact, tracing, checks, review, control } = options;
  const { readRetries, timeoutMinutes } = options;
  return options.tools.map((mcpTool) => {
    const saves = mcpTool.name === SAVE_NOTE;
    const readOnly = !saves && isReadOnlyTool(mcpTool);
    const parameters = toJsonParameters(mcpTool.inputSchema);
    const argumentProblems = argumentChecker(parameters);
    return defineTool({
      name: mcpTool.name,
      description: mcpTool.description ?? mcpTool.name,
      parameters,
      // Pi converts argument types after this hook and before execute(), so the model's own
      // values are judged here. A throw refuses the call and nothing is sent.
      ...(checks.enabled
        ? {
          prepareArguments: (args: unknown) => {
            const problems = argumentProblems(args);
            if (problems.length > 0) {
              throw new Error(`Arguments do not fit the tool's schema. ${problems.join("; ")}`);
            }
            return args as Record<string, unknown>;
          },
        }
        : {}),
      // Only tools whose proxy annotation sets readOnlyHint to exactly true may rerun after a crash.
      ...(readOnly ? { replay: "safe" as const } : {}),
      executionMode: "sequential",
      execute: async (args, api, context: Context) => {
        const callArgs = (args ?? {}) as Record<string, unknown>;

        const current = await api.snapshot(ReviewDoc, ROOT_CONVERSATION_ID, context);
        if (current?.ended) {
          return refusal(current.ended.message, true);
        }
        const due = await endIfDue(api, control, timeoutMinutes, context);
        if (due !== null) {
          return refusal(due, true);
        }
        if (checks.enabled && !hasReplySchema(mcpTool.name)) {
          return refusal(`Refused: ${mcpTool.name} has no reply schema, so nothing was sent.`);
        }

        if (saves) {
          return saveNote({ options, args: callArgs, api, context });
        }

        if (readOnly) {
          if (current?.proposalStarted) {
            return refusal("Review stopped after a proposal was started.", true);
          }
          if (checks.enabled && mcpTool.name === READ_NOTES) {
            const problems = itemProblems(callArgs, review);
            if (problems.length > 0) {
              return refusal(`The agent's own check refused the read, so nothing was sent: ${problems.join("; ")}.`);
            }
          }

          let result: CallToolResult;
          const toolSpan = tracing?.startTool(mcpTool.name, callArgs, role, api.callId) ?? null;
          const signal = AbortSignal.any([
            control.signal,
            ...(context.abortSignal ? [context.abortSignal] : []),
          ]);
          try {
            let rawResult: CallToolResult;
            for (let retry = 0;; retry += 1) {
              try {
                rawResult = await connection.callTool(mcpTool.name, callArgs, { timeoutMs, signal });
                break;
              } catch (err) {
                if (retry >= readRetries || signal.aborted || !gotNoAnswer(err)) {
                  throw err;
                }
                await pause(500 * (retry + 1), signal);
              }
            }
            result = redactResultSecrets(rawResult, redact);
          } catch (err) {
            const detail = redact(err instanceof Error ? err.message : String(err));
            tracing?.finishTool(toolSpan, `Read failed: ${detail}`, null, null, detail);
            return {
              isError: true,
              output: [{ type: "text" as const, text: `Read failed: ${detail}` }],
            };
          }

          const rawStatus = result._meta?.[GUARD_STATUS_META];
          const statusText = typeof rawStatus === "string" ? rawStatus : null;
          if (rawStatus === "blocked") {
            const reason = textFromResult(result) || "Blocked. Nothing was done.";
            tracing?.finishTool(toolSpan, reason, statusText, null);
            return {
              isError: true,
              output: [{ type: "text" as const, text: reason }],
            };
          }
          if (rawStatus === "failed") {
            const detail = textFromResult(result) || "The read failed.";
            tracing?.finishTool(toolSpan, detail, statusText, null);
            return {
              isError: true,
              output: [{ type: "text" as const, text: detail }],
            };
          }
          if (rawStatus !== "allowed") {
            const detail = textFromResult(result) || "Guard returned an unexpected status for a read.";
            tracing?.finishTool(toolSpan, detail, statusText, null);
            return {
              isError: true,
              output: [{ type: "text" as const, text: detail }],
            };
          }

          if (mcpTool.name === "read_document") {
            const id = String(callArgs.id);
            await api.commit(async (tx) => {
              const doc = await tx.doc(ReviewDoc, ROOT_CONVERSATION_ID);
              const read = doc.documentsRead ?? [];
              if (!read.some((one) => one.id === id && one.role === role)) {
                doc.documentsRead = [...read, { id, role }];
              }
              return undefined;
            }, context);
          }

          let content = toLlmContent(result);
          if (checks.enabled) {
            const reply = checkReadReply(mcpTool.name, result.content, checks.maxDocumentChars);
            if (!reply.ok) {
              const detail = `Read failed: the reply does not fit the schema (${reply.problems.join("; ")})`;
              tracing?.finishTool(toolSpan, detail, statusText, null, detail);
              return refusal(detail);
            }
            content = [{ type: "text" as const, text: reply.value }];
          }
          tracing?.finishTool(toolSpan, textFromResult(result), statusText, null);
          return {
            isError: false,
            output: content.length > 0 ? content : [{ type: "text" as const, text: "{}" }],
          };
        }

        if (role !== ORCHESTRATOR) {
          return refusal(`Refused: ${role} only reads, so nothing was sent.`);
        }

        // A proposal that fails the agent's own check ends the review before it is claimed or sent.
        if (checks.enabled && !current?.proposalStarted) {
          const problems = proposalProblems(callArgs, review);
          if (problems.length > 0) {
            const message = `The agent's own check refused the proposal, so nothing was sent: ${problems.join("; ")}.`;
            await api.commit((tx) => markEnded(tx, "agent_check_failed", message), context);
            return refusal(message, true);
          }
        }

        if (options.verify && !current?.proposalStarted) {
          const stopped = await options.verify(callArgs, api, context);
          if (stopped !== null) {
            return stopped;
          }
          const late = await endIfDue(api, control, timeoutMinutes, context);
          if (late !== null) {
            return refusal(late, true);
          }
        }

        // Non-read-only tool: enforce at most one proposal per review from the saved conversation.
        // The proposal counts as soon as it is started, committed before sending anything to the guard.
        const claim = await api.commit(async (tx) => {
          const doc = await tx.doc(ReviewDoc, ROOT_CONVERSATION_ID);
          if (doc.proposalStarted) {
            return { alreadyStarted: true as const, status: doc.proposalStatus };
          }
          if (doc.ended) {
            return { ended: doc.ended.message };
          }
          doc.proposalStarted = true;
          doc.proposalTool = mcpTool.name;
          doc.proposalStatus = "started";
          doc.holdId = null;
          doc.guardReason = null;
          doc.guardMessage = null;
          return { alreadyStarted: false as const };
        }, context);

        if ("ended" in claim) {
          return refusal(claim.ended!, true);
        }
        if (claim.alreadyStarted) {
          return {
            isError: true,
            output: [{
              type: "text" as const,
              text: "A proposal was already started for this review. Never send a change again.",
            }],
            control: { terminate: true },
          };
        }

        let outcome: ReturnType<typeof parseProposalReply>;
        let toolOutputText: string;
        const toolSpan = tracing?.startTool(mcpTool.name, callArgs, role, api.callId) ?? null;
        try {
          // Not cut by the time limit: the reply is awaited, and toolTimeoutMs bounds the wait.
          const rawResult = await connection.callTool(mcpTool.name, callArgs, {
            timeoutMs,
            signal: AbortSignal.any([
              control.stopSignal,
              ...(context.abortSignal ? [context.abortSignal] : []),
            ]),
          });
          const result = redactResultSecrets(rawResult, redact);
          outcome = parseProposalReply(result);
          const body = textFromResult(result);
          if (checks.enabled && outcome.status === "allowed" && !writeReplyFits(mcpTool.name, body)) {
            outcome = {
              status: "outcome_unknown",
              holdId: null,
              reason: body || null,
              message: "Outcome unknown, a person must check. The reply does not fit the schema.",
            };
          }
          toolOutputText = body || outcome.message;
          tracing?.finishTool(toolSpan, toolOutputText, outcome.status, outcome.holdId);
        } catch (err) {
          const detail = redact(err instanceof Error ? err.message : String(err));
          outcome = {
            status: "outcome_unknown",
            holdId: null,
            reason: detail || null,
            message: "Outcome unknown, a person must check. Connection lost or error during proposal.",
          };
          toolOutputText = outcome.message;
          tracing?.finishTool(toolSpan, toolOutputText, outcome.status, null, detail);
        }

        await api.commit(async (tx) => {
          const doc = await tx.doc(ReviewDoc, ROOT_CONVERSATION_ID);
          doc.proposalStatus = outcome.status;
          doc.holdId = outcome.holdId;
          doc.guardReason = outcome.reason;
          doc.guardMessage = outcome.message;
          return undefined;
        }, context);
        // The time ran out, or a stop came, while the change was on its way.
        await endIfDue(api, control, timeoutMinutes, context);

        return {
          isError: outcome.status !== "allowed",
          output: [{ type: "text" as const, text: toolOutputText }],
          control: { terminate: true },
        };
      },
    });
  });
}

