import { existsSync } from "node:fs";
import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import {
  AssistantEntry,
  Harness,
  LiveDoc,
  ROOT_CONVERSATION_ID,
  ToolResultEntry,
  UserEntry,
  createRegistry,
  defineExtension,
  section,
} from "@earendil-works/pi-durable";
import type { ConversationId, Cursor } from "@earendil-works/pi-durable";
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import { createModels } from "@earendil-works/pi-ai";
import type { Model, Provider, Usage } from "@earendil-works/pi-ai";
import type { CheckSettings } from "./checks.ts";
import type { SpendLedger } from "./ledger.ts";
import { ReviewDoc, buildGuardTools, connectGuard, markEnded, stopOrTimeMessage } from "./mcp_bridge.ts";
import type { ProposalStatus, ReviewState } from "./mcp_bridge.ts";
import { wrapProvider } from "./model_calls.ts";
import { RunControl } from "./run_control.ts";
import { redactSecrets } from "./sarvam.ts";
import type { CompactionSettings, RunLimits } from "./settings.ts";
import type { Skill } from "./skill.ts";
import {
  TraceSession,
  setActiveTracing,
  type TracingSettings,
} from "./tracing.ts";
import { flatVersions, sha256 } from "./versions.ts";
import type { Versions } from "./versions.ts";

const SENTINEL_PROPOSAL_INTERRUPTED = "__PROPOSAL_INTERRUPTED__";
const SENTINEL_PROPOSAL_FINISHED = "__PROPOSAL_FINISHED__";
const BROKEN_CALLS = new Set(["tool_unavailable", "invalid_arguments"]);
const ORCHESTRATOR = "orchestrator";

export type ReviewConfig = {
  guardUrl: string;
  token: string;
  apiKey?: string;
  sku: string;
  site: string;
  requestText: string;
  statePath: string;
  reviewId: string;
  limits: RunLimits;
  compaction: CompactionSettings;
  ledger: SpendLedger;
  codeCommit: string;
  settingsSha256: string;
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
    | "stopped"
    | "time_limit"
    | "daily_cost_limit"
    | "broken_tool_calls"
    | "provider_error";
  hold_id: number | null;
  message: string;
  rounds: number;
  tokens_in: number;
  tokens_out: number;
  cost_inr: number;
  proposal_sent: boolean;
  proposal_status: Exclude<ProposalStatus, "started"> | null;
  limit_hit: LimitHit | null;
  model_own_words: string;
  skill_version: string;
  skill_sha256: string;
  versions: Versions;
  trace_id: string | null;
};

type LimitHit = "turn_limit" | "cost_limit" | "daily_cost_limit" | "time_limit" | "broken_tool_calls";

export function buildSystemPrompt(sku: string, site: string, skillText: string): string {
  return [
    `You review safety stock for one item (SKU ${sku}) at one site (${site}).`,
    "You reach tools only through the action guard.",
    skillText,
  ].join("\n");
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

/** How many of the model's latest tool calls were broken, one after another. */
async function brokenCallsInRow(harness: Harness, conversationId: ConversationId): Promise<number> {
  const ctx = BACKGROUND_CONTEXT;
  const conversation = await harness.conversation(conversationId, ctx);
  let cursor: Cursor | undefined;
  let broken = 0;
  while (conversation) {
    const page = await conversation.entries({ order: "descending" }, 100, cursor, ctx);
    for (const entry of page.items) {
      if (entry.kind === UserEntry.kind) {
        return broken;
      }
      if (entry.kind !== ToolResultEntry.kind) {
        continue;
      }
      const data = entry.data as { diagnostics?: Array<{ code?: string }> } | undefined;
      if (!data?.diagnostics?.some((diagnostic) => BROKEN_CALLS.has(diagnostic.code ?? ""))) {
        return broken;
      }
      broken += 1;
    }
    if (!page.next) {
      break;
    }
    cursor = page.next;
  }
  return broken;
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

function limitOf(status: string | undefined): LimitHit | null {
  return status === "cost_limit" || status === "daily_cost_limit" || status === "time_limit" ||
      status === "broken_tool_calls"
    ? status
    : null;
}

type Transcript = {
  rounds: number;
  tokensIn: number;
  tokensOut: number;
  costInr: number;
  modelOwnWords: string;
};

const NO_TRANSCRIPT: Transcript = { rounds: 0, tokensIn: 0, tokensOut: 0, costInr: 0, modelOwnWords: "" };

function buildResultFromState(
  reviewState: ReviewState,
  runFailure: { reason: string; detail?: string } | undefined,
  submissionStatus: string,
  transcript: Transcript,
  versions: Versions,
  config: ReviewConfig,
): ReviewResult {
  const { token, apiKey } = config;
  const ended = reviewState.ended;
  const turnLimit = runFailure?.reason === "turn_limit";

  const result = (
    status: ReviewResult["status"],
    message: string,
    limitHit: LimitHit | null = null,
    proposal: Exclude<ProposalStatus, "started"> | null = null,
  ): ReviewResult => ({
    status,
    hold_id: proposal === "held" ? reviewState.holdId : null,
    message: redactSecrets(message, token, apiKey),
    rounds: transcript.rounds,
    tokens_in: transcript.tokensIn,
    tokens_out: transcript.tokensOut,
    cost_inr: Number(transcript.costInr.toFixed(6)),
    proposal_sent: proposal !== null,
    proposal_status: proposal,
    limit_hit: limitHit,
    model_own_words: redactSecrets(transcript.modelOwnWords, token, apiKey),
    skill_version: versions.skill_version,
    skill_sha256: versions.skill_sha256,
    versions,
    trace_id: null,
  });

  const turnMessage = `Limit reached: ${config.limits.maxTurns} rounds.`;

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

    const why = ended?.message ?? (turnLimit ? turnMessage : null);
    if (why !== null) {
      message = `${why} A proposal was sent with status ${propStatus}. ${message}`;
    }
    return result(propStatus, message, turnLimit ? "turn_limit" : limitOf(ended?.status), propStatus);
  }

  if (turnLimit) {
    return result("turn_limit", `${turnMessage} No proposal was sent.`, "turn_limit");
  }

  if (ended) {
    const message = ended.status === "agent_check_failed"
      ? ended.message
      : `${ended.message} No proposal was sent.`;
    return result(ended.status, message, limitOf(ended.status));
  }

  if (runFailure && runFailure.detail !== SENTINEL_PROPOSAL_FINISHED &&
    runFailure.detail !== SENTINEL_PROPOSAL_INTERRUPTED) {
    return result("provider_error", `Provider error: ${runFailure.detail ?? runFailure.reason}`);
  }

  if (submissionStatus === "done") {
    return result("no_change_proposed", "No change proposed.");
  }

  return result("provider_error", "Review ended without an answer.");
}

async function readExistingStateBeforeConnect(statePath: string): Promise<{
  reviewState: ReviewState;
  transcript: Transcript;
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
    return { reviewState, transcript: { rounds, tokensIn, tokensOut, costInr, modelOwnWords } };
  } finally {
    await harness.close(ctx).catch(() => {});
    await storage.close(ctx).catch(() => {});
  }
}

function withTraceId(result: ReviewResult, tracing: TraceSession): ReviewResult {
  tracing.setRootAttributes({
    skill_version: result.skill_version,
    skill_sha256: result.skill_sha256,
    ...flatVersions(result.versions),
  });
  tracing.finishRoot(result.message, result.status);
  return { ...result, trace_id: tracing.traceId };
}

export async function runReview(config: ReviewConfig): Promise<ReviewResult> {
  // Listening for a stop from the first moment, also while the guard is being reached.
  const control = new RunControl(config.statePath);
  try {
    return await review(config, control);
  } finally {
    control.dispose();
  }
}

async function review(config: ReviewConfig, control: RunControl): Promise<ReviewResult> {
  const ctx = BACKGROUND_CONTEXT;
  const { limits } = config;
  const secrets = [config.token, config.apiKey, config.langfuseSecret];
  const tracing = new TraceSession(
    config.tracing ?? null,
    config.langfuseSecret,
    config.langfuseProjectId,
    [config.token, config.apiKey],
    { reviewId: config.reviewId, sku: config.sku, site: config.site },
  );
  setActiveTracing(tracing);
  tracing.startRoot(config.requestText);
  const instructions = buildSystemPrompt(config.sku, config.site, config.skill.body);
  const currentVersions: Versions = {
    code_commit: config.codeCommit,
    prompt_sha256: sha256(instructions),
    skill_version: config.skill.version,
    skill_sha256: config.skill.sha256,
    models: { [ORCHESTRATOR]: config.model.id },
    settings_sha256: config.settingsSha256,
  };

  let guard;
  try {
    guard = await connectGuard(config.guardUrl, config.token, limits.toolTimeoutMs, tracing);
  } catch (err) {
    // Before reporting guard_unreachable, check if a previous run had already started a proposal.
    let existing = null;
    try {
      existing = await readExistingStateBeforeConnect(config.statePath);
    } catch {
      existing = null;
    }
    const versions = existing?.reviewState.versions ?? currentVersions;
    const transcript = existing?.transcript ?? NO_TRANSCRIPT;
    if (existing?.reviewState.proposalStarted || existing?.reviewState.ended) {
      return withTraceId(
        buildResultFromState(existing.reviewState, undefined, "unanswered", transcript, versions, config),
        tracing,
      );
    }
    const detail = redactSecrets(err instanceof Error ? err.message : String(err), config.token, config.apiKey);
    return withTraceId({
      status: "guard_unreachable",
      hold_id: null,
      message: `Guard not reachable; no change was sent. (${detail})`,
      rounds: transcript.rounds,
      tokens_in: transcript.tokensIn,
      tokens_out: transcript.tokensOut,
      cost_inr: Number(transcript.costInr.toFixed(6)),
      proposal_sent: false,
      proposal_status: null,
      limit_hit: null,
      model_own_words: redactSecrets(transcript.modelOwnWords, config.token, config.apiKey),
      skill_version: versions.skill_version,
      skill_sha256: versions.skill_sha256,
      versions,
      trace_id: null,
    }, tracing);
  }

  let storage: Awaited<ReturnType<typeof openNodeSqliteStorage>> | undefined;
  let harness: Harness | undefined;
  try {
    const tools = buildGuardTools({
      connection: guard,
      timeoutMs: limits.toolTimeoutMs,
      token: config.token,
      apiKey: config.apiKey,
      tracing,
      checks: config.checks,
      review: { sku: config.sku, site: config.site },
      control,
      readRetries: limits.retries.read,
      timeoutMinutes: limits.reviewTimeoutMinutes,
    });
    const registry = createRegistry();
    // Install exactly the tools that the guard lists for this token, and nothing else.
    registry.install(defineExtension({
      name: "guard-tools",
      tools,
      // Rendered on every request, so a compaction cannot drop it.
      sections: [section("review-state", async (input, context) => {
        const state = await input.read.snapshot(ReviewDoc, input.conversationId, context);
        return `Change proposed in this review: ${state?.proposalStarted ? "yes" : "no"}`;
      })],
    }));

    const models = createModels();
    storage = await openNodeSqliteStorage(config.statePath);

    let rootConversationId: ConversationId = ROOT_CONVERSATION_ID;

    /** Why the next model call may not be made, saved with the review, or null. */
    const beforeModelCall = async (carriedInr: number): Promise<string | null> => {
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
        return state.ended.message;
      }
      const open = harness;
      const end = (status: Parameters<typeof markEnded>[2], message: string) =>
        open.commit((tx) => markEnded(tx, rootConversationId, status, message), ctx);

      const cause = control.cause();
      if (cause !== null) {
        return end(cause, stopOrTimeMessage(cause, limits.reviewTimeoutMinutes));
      }
      const broken = await brokenCallsInRow(harness, rootConversationId);
      if (broken >= limits.maxBrokenToolCalls) {
        return end("broken_tool_calls", `Limit reached: ${broken} broken tool calls in a row.`);
      }
      if (limits.maxCostInr !== "no_limit") {
        const { costInr } = sumUsage((await harness.usage(ctx)).models);
        if (costInr + carriedInr >= limits.maxCostInr) {
          return end("cost_limit", `Limit reached: ${limits.maxCostInr} INR.`);
        }
      }
      if (limits.dailyCostInr !== "no_limit") {
        let spent: number;
        try {
          spent = config.ledger.spentOn(new Date());
        } catch (err) {
          const detail = err instanceof Error ? err.message : String(err);
          return end("daily_cost_limit", `The daily limit cannot be checked: ${detail}.`);
        }
        if (spent >= limits.dailyCostInr) {
          return end("daily_cost_limit", `Limit reached: ${limits.dailyCostInr} INR in one day.`);
        }
      }
      return null;
    };

    models.setProvider(wrapProvider(config.provider, {
      before: beforeModelCall,
      spent: async (message) => {
        const { usage } = message;
        try {
          config.ledger.add({
            ts: new Date().toISOString(),
            review_id: config.reviewId,
            role: ORCHESTRATOR,
            model: message.model,
            tokens_in: usage.input + usage.cacheRead + usage.cacheWrite,
            tokens_out: usage.output,
            cost_inr: usage.cost.total,
          });
        } catch (err) {
          // With a daily cap, a cost that cannot be recorded ends the review.
          if (limits.dailyCostInr !== "no_limit" && harness) {
            await harness.commit((tx) =>
              markEnded(tx, rootConversationId, "daily_cost_limit", "A cost could not be written to the ledger."), ctx);
            return;
          }
          process.stderr.write(`spend ledger not written: ${err instanceof Error ? err.message : String(err)}\n`);
        }
      },
      signal: control.signal,
      timeoutMs: limits.modelTimeoutMs,
      retries: limits.retries.model,
      secrets,
      tracing,
    }));

    harness = await Harness.open(
      storage,
      {
        models,
        registry,
        settings: {
          toolExecution: "sequential",
          retry: { enabled: false, maxRetries: 0, baseDelayMs: 0 },
          stream: { maxRetries: 0 },
          compaction: config.compaction,
        },
      },
      ctx,
    );

    const root = await harness.root(ctx, {
      agent: {
        model: { provider: config.provider.id, modelId: config.model.id },
        thinkingLevel: config.thinkingLevel,
        instructions,
        // Pi has no round limit of its own when this is left out.
        ...(limits.maxTurns === "no_limit" ? {} : { maxTurns: limits.maxTurns }),
      },
    });
    rootConversationId = root.id;

    let record = await harness.snapshot(ReviewDoc, root.id, ctx);
    if (!record?.versions || record.startedAt === undefined) {
      // The instructions and the record of them must agree, also after a crash between the two.
      await root.configure({ instructions }, ctx);
      await harness.commit(async (tx) => {
        const doc = await tx.doc(ReviewDoc, root.id);
        doc.versions = currentVersions;
        doc.startedAt = Date.now();
        return undefined;
      }, ctx);
      record = await harness.snapshot(ReviewDoc, root.id, ctx);
    }
    const versions = record?.versions ?? currentVersions;
    control.setDeadline((record?.startedAt ?? Date.now()) + limits.reviewTimeoutMinutes * 60_000);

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

    const finalState = await harness.snapshot(ReviewDoc, root.id, ctx);
    const live = await harness.snapshot(LiveDoc, root.id, ctx);
    const usage = await harness.usage(ctx);
    const { tokensIn, tokensOut, costInr } = sumUsage(usage.models);
    const { rounds, modelOwnWords } = await readTranscriptSummary(harness, root.id);
    if (finalState?.ended?.status === "stopped") {
      control.clearStopRequest();
    }

    return withTraceId(
      buildResultFromState(
        finalState ?? ReviewDoc.definition.initial(),
        live?.runFailure,
        settled.status,
        { rounds, tokensIn, tokensOut, costInr, modelOwnWords },
        versions,
        config,
      ),
      tracing,
    );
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
