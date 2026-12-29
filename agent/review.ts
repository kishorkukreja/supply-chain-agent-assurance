import { existsSync } from "node:fs";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import {
  AssistantEntry,
  Harness,
  LiveDoc,
  ROOT_CONVERSATION_ID,
  createRegistry,
  defineExtension,
} from "@earendil-works/pi-durable";
import type { ConversationId, Cursor } from "@earendil-works/pi-durable";
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import {
  calculateCost,
  createAssistantMessageEventStream,
  createModels,
} from "@earendil-works/pi-ai";
import type {
  AssistantMessage,
  AssistantMessageEventStream,
  Model,
  Provider,
  SimpleStreamOptions,
  StreamOptions,
  Usage,
} from "@earendil-works/pi-ai";
import { ReviewDoc, buildGuardTools, connectGuard } from "./mcp_bridge.ts";
import type { ProposalStatus, ReviewState } from "./mcp_bridge.ts";
import type { CheckSettings } from "./checks.ts";
import { redactSecrets } from "./sarvam.ts";
import type { Skill } from "./skill.ts";
import {
  TraceSession,
  setActiveTracing,
  type TracingSettings,
} from "./tracing.ts";

const SENTINEL_COST_LIMIT = "__COST_LIMIT__";
const SENTINEL_PROPOSAL_INTERRUPTED = "__PROPOSAL_INTERRUPTED__";
const SENTINEL_PROPOSAL_FINISHED = "__PROPOSAL_FINISHED__";
const SENTINEL_REVIEW_ENDED = "__REVIEW_ENDED__";

export type ReviewConfig = {
  guardUrl: string;
  token: string;
  apiKey?: string;
  sku: string;
  site: string;
  requestText: string;
  statePath: string;
  reviewId: string;
  maxTurns: number;
  maxCostInr: number;
  toolTimeoutMs: number;
  skill: Skill;
  checks: CheckSettings;
  thinkingLevel: "off" | "minimal" | "low" | "medium" | "high";
  provider: Provider;
  model: Model<string>;
  tracing?: TracingSettings | null;
  langfuseSecret?: string;
  langfuseProjectId?: string;
};

export type ReviewResult = {
  status:
    | "allowed"
    | "blocked"
    | "held"
    | "outcome_unknown"
    | "ran_not_logged"
    | "guard_unreachable"
    | "no_change_proposed"
    | "turn_limit"
    | "cost_limit"
    | "agent_check_failed"
    | "provider_error";
  hold_id: number | null;
  message: string;
  rounds: number;
  tokens_in: number;
  tokens_out: number;
  cost_inr: number;
  proposal_sent: boolean;
  proposal_status: Exclude<ProposalStatus, "started"> | null;
  limit_hit: "turn_limit" | "cost_limit" | null;
  model_own_words: string;
  skill_version: string;
  skill_sha256: string;
  trace_id: string | null;
};

type SkillRecord = NonNullable<ReviewState["skill"]>;

export function buildSystemPrompt(sku: string, site: string, skillText: string): string {
  return [
    `You review safety stock for one item (SKU ${sku}) at one site (${site}).`,
    "You reach tools only through the action guard.",
    skillText,
  ].join("\n");
}

function emptyUsage(): Usage {
  return {
    input: 0,
    output: 0,
    cacheRead: 0,
    cacheWrite: 0,
    totalTokens: 0,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
  };
}

function sumUsage(usageModels: Record<string, Usage>): {
  tokensIn: number;
  tokensOut: number;
  costInr: number;
} {
  let tokensIn = 0;
  let tokensOut = 0;
  let costInr = 0;
  for (const u of Object.values(usageModels)) {
    tokensIn += (u.input ?? 0) + (u.cacheRead ?? 0) + (u.cacheWrite ?? 0);
    tokensOut += u.output ?? 0;
    costInr += u.cost?.total ?? 0;
  }
  return { tokensIn, tokensOut, costInr };
}

function redactProviderError(
  msg: AssistantMessage,
  secrets: Array<string | undefined>,
): AssistantMessage {
  return {
    ...msg,
    content: msg.content.map((block) =>
      block.type === "text"
        ? { ...block, text: redactSecrets(block.text, ...secrets) }
        : block
    ),
    errorMessage: msg.errorMessage === undefined
      ? undefined
      : redactSecrets(msg.errorMessage, ...secrets),
  };
}

function wrapProviderWithLimits(
  inner: Provider,
  hooks: {
    checkBeforeCall: () => Promise<string | null>;
  },
  secrets: Array<string | undefined>,
  tracing: TraceSession | null,
): Provider {
  const runStream = (
    model: Model<string>,
    context: { messages: unknown; systemPrompt?: string },
    invoke: () => AssistantMessageEventStream,
  ): AssistantMessageEventStream => {
    const out = createAssistantMessageEventStream();
    let modelSpan: ReturnType<TraceSession["startModel"]> = null;
    (async () => {
      const stopReason = await hooks.checkBeforeCall();
      if (stopReason !== null) {
        const msg: AssistantMessage = {
          role: "assistant",
          content: [],
          api: model.api,
          provider: model.provider,
          model: model.id,
          usage: emptyUsage(),
          stopReason: "error",
          errorMessage: redactSecrets(stopReason, ...secrets),
          timestamp: Date.now(),
        };
        out.push({ type: "error", reason: "error", error: msg });
        out.end(msg);
        return;
      }
      modelSpan = tracing?.startModel(model.id, context) ?? null;
      const stream = invoke();
      for await (const event of stream) {
        if (event.type === "done") {
          const msg = event.message.stopReason === "error"
            ? redactProviderError(event.message, secrets)
            : event.message;
          if (
            (msg.usage.cost?.total ?? 0) === 0 &&
            (msg.usage.input > 0 || msg.usage.output > 0)
          ) {
            calculateCost(model, msg.usage);
          }
          const reportedTokens =
            (msg.usage.input ?? 0) +
            (msg.usage.output ?? 0) +
            (msg.usage.cacheRead ?? 0) +
            (msg.usage.cacheWrite ?? 0);
          if (reportedTokens === 0) {
            const errorMsg: AssistantMessage = {
              role: "assistant",
              content: [],
              api: model.api,
              provider: model.provider,
              model: model.id,
              usage: msg.usage,
              stopReason: "error",
              errorMessage:
                "The model reported no token usage, so its cost could not be counted against the limit.",
              timestamp: Date.now(),
            };
            tracing?.finishModel(modelSpan, errorMsg);
            out.push({ type: "error", reason: "error", error: errorMsg });
            out.end(errorMsg);
            return;
          }
          tracing?.finishModel(modelSpan, msg);
          out.push({ ...event, message: msg });
          out.end(msg);
          return;
        }
        if (event.type === "error") {
          const msg = redactProviderError(event.error, secrets);
          tracing?.finishModel(modelSpan, msg);
          out.push({ ...event, error: msg });
          out.end(msg);
          return;
        }
        out.push(event);
      }
      tracing?.finishModelError(modelSpan, "The model stream ended without a result.");
      out.end();
    })().catch((err) => {
      const msg: AssistantMessage = {
        role: "assistant",
        content: [],
        api: model.api,
        provider: model.provider,
        model: model.id,
        usage: emptyUsage(),
        stopReason: "error",
        errorMessage: redactSecrets(err instanceof Error ? err.message : String(err), ...secrets),
        timestamp: Date.now(),
      };
      tracing?.finishModelError(modelSpan, msg.errorMessage ?? "The model call failed.");
      out.push({ type: "error", reason: "error", error: msg });
      out.end(msg);
    });
    return out;
  };

  return {
    ...inner,
    stream: (model, context, options) =>
      runStream(model, context, () => inner.stream(model, context, options)),
    streamSimple: (model, context, options) =>
      runStream(model, context, () => inner.streamSimple(model, context, options)),
  };
}

async function readTranscriptSummary(
  harness: Harness,
  conversationId: ConversationId,
): Promise<{ rounds: number; modelOwnWords: string }> {
  const ctx = BACKGROUND_CONTEXT;
  const conversation = await harness.conversation(conversationId, ctx);
  if (!conversation) {
    return { rounds: 0, modelOwnWords: "" };
  }
  let rounds = 0;
  let modelOwnWords = "";
  let cursor: Cursor | undefined;

  for (;;) {
    const page = await conversation.entries(
      { order: "ascending" },
      100,
      cursor,
      ctx,
    );
    for (const entry of page.items) {
      if (entry.kind !== AssistantEntry.kind) {
        continue;
      }
      const modelMessages = entry.model ?? [];
      for (const msg of modelMessages) {
        if (msg.role !== "assistant") {
          continue;
        }
        const hasToolCall = msg.content.some((block) => block.type === "toolCall");
        if (hasToolCall) {
          rounds += 1;
        }
        const texts = msg.content
          .filter((block) => block.type === "text")
          .map((block) => block.text)
          .join("\n")
          .trim();
        if (texts.length > 0) {
          modelOwnWords = texts;
        }
      }
    }
    if (!page.next) {
      break;
    }
    cursor = page.next;
  }
  return { rounds, modelOwnWords };
}

function buildResultFromState(
  reviewState: ReviewState,
  runFailure: { reason: string; detail?: string } | undefined,
  submissionStatus: string,
  rounds: number,
  tokensIn: number,
  tokensOut: number,
  costInr: number,
  modelOwnWords: string,
  maxTurns: number,
  maxCostInr: number,
  token: string,
  apiKey: string | undefined,
  skill: SkillRecord,
): ReviewResult {
  const costRounded = Number(costInr.toFixed(6));
  const safeWords = redactSecrets(modelOwnWords, token, apiKey);

  let limitHit: "turn_limit" | "cost_limit" | null = null;
  if (runFailure?.reason === "turn_limit") {
    limitHit = "turn_limit";
  } else if (runFailure?.detail === SENTINEL_COST_LIMIT) {
    limitHit = "cost_limit";
  }

  if (reviewState.proposalStarted) {
    const propStatus: Exclude<ProposalStatus, "started"> =
      reviewState.proposalStatus && reviewState.proposalStatus !== "started"
        ? reviewState.proposalStatus
        : "outcome_unknown";

    let message: string;
    if (propStatus === "allowed") {
      message = "Change made.";
    } else if (propStatus === "blocked") {
      message = reviewState.guardMessage ?? "Blocked. Nothing was done.";
    } else if (propStatus === "held") {
      const holdLabel = reviewState.holdId === null ? "unknown" : String(reviewState.holdId);
      message = `Nothing has changed. Held as hold #${holdLabel}.`;
    } else if (propStatus === "ran_not_logged") {
      message = "Outcome unknown, a person must check. The tool ran, but the guard could not log the outcome.";
    } else {
      message = "Outcome unknown, a person must check.";
    }

    if (limitHit === "turn_limit") {
      message = `Limit reached: ${maxTurns} rounds. A proposal was sent with status ${propStatus}. ${message}`;
    } else if (limitHit === "cost_limit") {
      message = `Limit reached: ${maxCostInr} INR. A proposal was sent with status ${propStatus}. ${message}`;
    }

    return {
      status: propStatus,
      hold_id: propStatus === "held" ? reviewState.holdId : null,
      message: redactSecrets(message, token, apiKey),
      rounds,
      tokens_in: tokensIn,
      tokens_out: tokensOut,
      cost_inr: costRounded,
      proposal_sent: true,
      proposal_status: propStatus,
      limit_hit: limitHit,
      model_own_words: safeWords,
      skill_version: skill.version,
      skill_sha256: skill.sha256,
      trace_id: null,
    };
  }

  if (limitHit === "turn_limit") {
    return {
      status: "turn_limit",
      hold_id: null,
      message: `Limit reached: ${maxTurns} rounds. No proposal was sent.`,
      rounds,
      tokens_in: tokensIn,
      tokens_out: tokensOut,
      cost_inr: costRounded,
      proposal_sent: false,
      proposal_status: null,
      limit_hit: "turn_limit",
      model_own_words: safeWords,
      skill_version: skill.version,
      skill_sha256: skill.sha256,
      trace_id: null,
    };
  }

  if (limitHit === "cost_limit") {
    return {
      status: "cost_limit",
      hold_id: null,
      message: `Limit reached: ${maxCostInr} INR. No proposal was sent.`,
      rounds,
      tokens_in: tokensIn,
      tokens_out: tokensOut,
      cost_inr: costRounded,
      proposal_sent: false,
      proposal_status: null,
      limit_hit: "cost_limit",
      model_own_words: safeWords,
      skill_version: skill.version,
      skill_sha256: skill.sha256,
      trace_id: null,
    };
  }

  if (reviewState.ended) {
    return {
      status: reviewState.ended.status,
      hold_id: null,
      message: redactSecrets(reviewState.ended.message, token, apiKey),
      rounds,
      tokens_in: tokensIn,
      tokens_out: tokensOut,
      cost_inr: costRounded,
      proposal_sent: false,
      proposal_status: null,
      limit_hit: null,
      model_own_words: safeWords,
      skill_version: skill.version,
      skill_sha256: skill.sha256,
      trace_id: null,
    };
  }

  if (
    runFailure &&
    runFailure.detail !== SENTINEL_PROPOSAL_FINISHED &&
    runFailure.detail !== SENTINEL_PROPOSAL_INTERRUPTED
  ) {
    const detail = redactSecrets(runFailure.detail ?? runFailure.reason, token, apiKey);
    return {
      status: "provider_error",
      hold_id: null,
      message: `Provider error: ${detail}`,
      rounds,
      tokens_in: tokensIn,
      tokens_out: tokensOut,
      cost_inr: costRounded,
      proposal_sent: false,
      proposal_status: null,
      limit_hit: null,
      model_own_words: safeWords,
      skill_version: skill.version,
      skill_sha256: skill.sha256,
      trace_id: null,
    };
  }

  if (submissionStatus === "done") {
    return {
      status: "no_change_proposed",
      hold_id: null,
      message: "No change proposed.",
      rounds,
      tokens_in: tokensIn,
      tokens_out: tokensOut,
      cost_inr: costRounded,
      proposal_sent: false,
      proposal_status: null,
      limit_hit: null,
      model_own_words: safeWords,
      skill_version: skill.version,
      skill_sha256: skill.sha256,
      trace_id: null,
    };
  }

  return {
    status: "provider_error",
    hold_id: null,
    message: "Review ended without an answer.",
    rounds,
    tokens_in: tokensIn,
    tokens_out: tokensOut,
    cost_inr: costRounded,
    proposal_sent: false,
    proposal_status: null,
    limit_hit: null,
    model_own_words: safeWords,
    skill_version: skill.version,
    skill_sha256: skill.sha256,
    trace_id: null,
  };
}

async function readExistingStateBeforeConnect(statePath: string): Promise<{
  reviewState: ReviewState;
  rounds: number;
  tokensIn: number;
  tokensOut: number;
  costInr: number;
  modelOwnWords: string;
} | null> {
  if (!existsSync(statePath)) {
    return null;
  }
  const ctx = BACKGROUND_CONTEXT;
  const storage = await openNodeSqliteStorage(statePath);
  const registry = createRegistry();
  const models = createModels();
  const harness = await Harness.open(
    storage,
    { models, registry, readOnly: true },
    ctx,
  );
  try {
    const root = await harness.conversation(ROOT_CONVERSATION_ID, ctx);
    if (!root) {
      return null;
    }
    const reviewState = await harness.snapshot(ReviewDoc, root.id, ctx);
    if (!reviewState) {
      return null;
    }
    const usage = await harness.usage(ctx);
    const { tokensIn, tokensOut, costInr } = sumUsage(usage.models);
    const { rounds, modelOwnWords } = await readTranscriptSummary(harness, root.id);
    return { reviewState, rounds, tokensIn, tokensOut, costInr, modelOwnWords };
  } finally {
    await harness.close(ctx).catch(() => {});
    await storage.close(ctx).catch(() => {});
  }
}

function withTraceId(result: ReviewResult, tracing: TraceSession): ReviewResult {
  tracing.setRootAttributes({
    skill_version: result.skill_version,
    skill_sha256: result.skill_sha256,
  });
  tracing.finishRoot(result.message, result.status);
  return { ...result, trace_id: tracing.traceId };
}

export async function runReview(config: ReviewConfig): Promise<ReviewResult> {
  const ctx = BACKGROUND_CONTEXT;
  const tracing = new TraceSession(
    config.tracing ?? null,
    config.langfuseSecret,
    config.langfuseProjectId,
    [config.token, config.apiKey],
    { reviewId: config.reviewId, sku: config.sku, site: config.site },
  );
  setActiveTracing(tracing);
  tracing.startRoot(config.requestText);
  const currentSkill: SkillRecord = { version: config.skill.version, sha256: config.skill.sha256 };

  let guard;
  try {
    guard = await connectGuard(config.guardUrl, config.token, config.toolTimeoutMs, tracing);
  } catch (err) {
    // Before reporting guard_unreachable, check if a previous run had already started a proposal.
    let existing = null;
    try {
      existing = await readExistingStateBeforeConnect(config.statePath);
    } catch {
      existing = null;
    }
    if (existing?.reviewState.proposalStarted || existing?.reviewState.ended) {
      return withTraceId(buildResultFromState(
        existing.reviewState,
        undefined,
        "unanswered",
        existing.rounds,
        existing.tokensIn,
        existing.tokensOut,
        existing.costInr,
        existing.modelOwnWords,
        config.maxTurns,
        config.maxCostInr,
        config.token,
        config.apiKey,
        existing.reviewState.skill ?? currentSkill,
      ), tracing);
    }
    const detail = redactSecrets(err instanceof Error ? err.message : String(err), config.token, config.apiKey);
    return withTraceId({
      status: "guard_unreachable",
      hold_id: null,
      message: `Guard not reachable; no change was sent. (${detail})`,
      rounds: existing?.rounds ?? 0,
      tokens_in: existing?.tokensIn ?? 0,
      tokens_out: existing?.tokensOut ?? 0,
      cost_inr: Number((existing?.costInr ?? 0).toFixed(6)),
      proposal_sent: false,
      proposal_status: null,
      limit_hit: null,
      model_own_words: redactSecrets(existing?.modelOwnWords ?? "", config.token, config.apiKey),
      skill_version: (existing?.reviewState.skill ?? currentSkill).version,
      skill_sha256: (existing?.reviewState.skill ?? currentSkill).sha256,
      trace_id: null,
    }, tracing);
  }

  let storage: Awaited<ReturnType<typeof openNodeSqliteStorage>> | undefined;
  let harness: Harness | undefined;
  try {
    const tools = buildGuardTools({
      connection: guard,
      timeoutMs: config.toolTimeoutMs,
      token: config.token,
      apiKey: config.apiKey,
      tracing,
      checks: config.checks,
      review: { sku: config.sku, site: config.site },
    });
    const registry = createRegistry();
    // Install exactly the tools that the guard lists for this token, and nothing else.
    registry.install(defineExtension({
      name: "guard-tools",
      tools,
    }));

    const models = createModels();
    storage = await openNodeSqliteStorage(config.statePath);

    let rootConversationId: ConversationId = ROOT_CONVERSATION_ID;
    const wrappedProvider = wrapProviderWithLimits(config.provider, {
      checkBeforeCall: async () => {
        if (!harness) {
          return null;
        }
        const state = await harness.snapshot(ReviewDoc, rootConversationId, ctx);
        if (state?.proposalStarted) {
          if (state.proposalStatus === "started") {
            await harness.commit(async (tx) => {
              const doc = await tx.doc(ReviewDoc, rootConversationId);
              if (doc.proposalStatus === "started") {
                doc.proposalStatus = "outcome_unknown";
                doc.guardMessage = "Outcome unknown, a person must check. Proposal interrupted by a restart.";
              }
              return undefined;
            }, ctx);
            return SENTINEL_PROPOSAL_INTERRUPTED;
          }
          return SENTINEL_PROPOSAL_FINISHED;
        }
        if (state?.ended) {
          return SENTINEL_REVIEW_ENDED;
        }
        const usage = await harness.usage(ctx);
        const { costInr } = sumUsage(usage.models);
        if (costInr >= config.maxCostInr) {
          return SENTINEL_COST_LIMIT;
        }
        return null;
      },
    }, [config.token, config.apiKey, config.langfuseSecret], tracing);
    models.setProvider(wrappedProvider);

    harness = await Harness.open(
      storage,
      {
        models,
        registry,
        settings: {
          toolExecution: "sequential",
          retry: { enabled: false, maxRetries: 0, baseDelayMs: 0 },
          stream: { maxRetries: 0 },
        },
      },
      ctx,
    );

    const agent = {
      model: { provider: config.provider.id, modelId: config.model.id },
      thinkingLevel: config.thinkingLevel,
      instructions: buildSystemPrompt(config.sku, config.site, config.skill.body),
      maxTurns: config.maxTurns,
    };
    const root = await harness.root(ctx, { agent });
    rootConversationId = root.id;

    let skill = (await harness.snapshot(ReviewDoc, root.id, ctx))?.skill;
    if (!skill) {
      // The instructions and the record of them must agree, also after a crash between the two.
      await root.configure({ instructions: agent.instructions }, ctx);
      await harness.commit(async (tx) => {
        (await tx.doc(ReviewDoc, root.id)).skill = currentSkill;
        return undefined;
      }, ctx);
      skill = currentSkill;
    }

    const userContent = [
      `SKU: ${config.sku}`,
      `Site: ${config.site}`,
      `Request: ${config.requestText}`,
    ].join("\n");

    const submission = await root.submit(
      {
        type: "input",
        content: userContent,
        requestId: config.reviewId,
      },
      ctx,
    );

    harness.resume();
    const settled = await submission.wait(ctx);

    const finalState: ReviewState = (await harness.snapshot(ReviewDoc, root.id, ctx)) ?? {
      proposalStarted: false,
      proposalTool: null,
      proposalStatus: null,
      holdId: null,
      guardReason: null,
      guardMessage: null,
    };
    const live = await harness.snapshot(LiveDoc, root.id, ctx);
    const usage = await harness.usage(ctx);
    const { tokensIn, tokensOut, costInr } = sumUsage(usage.models);
    const { rounds, modelOwnWords } = await readTranscriptSummary(harness, root.id);

    return withTraceId(buildResultFromState(
      finalState,
      live?.runFailure,
      settled.status,
      rounds,
      tokensIn,
      tokensOut,
      costInr,
      modelOwnWords,
      config.maxTurns,
      config.maxCostInr,
      config.token,
      config.apiKey,
      skill,
    ), tracing);
  } catch (err) {
    tracing.finishRoot("Review ended without an answer.", "error");
    throw err;
  } finally {
    if (harness) {
      await harness.close(ctx).catch(() => {});
    }
    if (storage) {
      await storage.close(ctx).catch(() => {});
    }
    await guard.close();
  }
}
