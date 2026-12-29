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
import {
  ReviewDoc,
  SAVE_NOTE,
  buildGuardTools,
  connectGuard,
  isReadOnlyTool,
  markEnded,
  stopOrTimeMessage,
} from "./mcp_bridge.ts";
import type { Draft, GuardConnection, GuardToolOptions, ProposalStatus, ReviewState } from "./mcp_bridge.ts";
import { wrapProvider } from "./model_calls.ts";
import {
  DOCUMENT_READER,
  ITEM_REVIEWER,
  ORCHESTRATOR,
  ROLES,
  VERIFIER,
  byRole,
} from "./roles.ts";
import type { Role, SubagentRole } from "./roles.ts";
import { RunControl } from "./run_control.ts";
import { redactSecrets } from "./sarvam.ts";
import type { CompactionSettings, RunLimits } from "./settings.ts";
import type { Skill } from "./skill.ts";
import { buildAskTools } from "./subagents.ts";
import { buildVerify } from "./verifier.ts";
import type { VerifierSettings } from "./verifier.ts";
import type { Subagent } from "./subagents.ts";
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

export type RoleConfig = {
  /** The guard token of this role. */
  token: string;
  skill: Skill;
  /** The guard tools this role may be offered. */
  tools: string[];
  thinkingLevel: "off" | "minimal" | "low" | "medium" | "high";
  /** A provider of its own, so that its calls and cost can be told apart. */
  provider: Provider;
  model: Model<string>;
};

export type ReviewConfig = {
  guardUrl: string;
  roles: Record<Role, RoleConfig>;
  apiKeys: string[];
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
  checks: CheckSettings;
  verifier: VerifierSettings;
  tracing?: TracingSettings | null;
  langfuseSecret?: string;
  langfuseProjectId?: string;
  /** Aborted to stop this review from the run it is part of. */
  stop?: AbortSignal;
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
    | "verifier_objected"
    | "verifier_failed"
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
  /** Each role's share of rounds, tokens and cost. The fields above are the team's. */
  roles: Record<Role, RoleTotals>;
  /** Every draft change that went to the verifier, with its verdict. */
  drafts: Draft[];
  trace_id: string | null;
};

type LimitHit = "turn_limit" | "cost_limit" | "daily_cost_limit" | "time_limit" | "broken_tool_calls";

const OPENING: Record<Role, (sku: string, site: string) => string> = {
  verifier: (sku, site) =>
    `You are the verifier in a safety stock review of one item (SKU ${sku}) at one site (${site}).`,
  orchestrator: (sku, site) => `You review safety stock for one item (SKU ${sku}) at one site (${site}).`,
  document_reader: (sku, site) =>
    `You are the document reader in a safety stock review of one item (SKU ${sku}) at one site (${site}).`,
  item_reviewer: (sku, site) =>
    `You are the item reviewer in a safety stock review of one item (SKU ${sku}) at one site (${site}).`,
};

export function buildSystemPrompt(role: Role, sku: string, site: string, skillText: string): string {
  return [OPENING[role](sku, site), "You reach tools only through the action guard.", skillText].join("\n");
}

type RoleTotals = { rounds: number; tokens_in: number; tokens_out: number; cost_inr: number };

/** Totals of the models whose key starts with `prefix`: every model for an empty one. */
function sumUsage(usageModels: Record<string, Usage>, prefix = ""): {
  tokensIn: number;
  tokensOut: number;
  costInr: number;
} {
  let tokensIn = 0;
  let tokensOut = 0;
  let costInr = 0;
  for (const [key, u] of Object.entries(usageModels)) {
    if (!key.startsWith(prefix)) {
      continue;
    }
    tokensIn += (u.input ?? 0) + (u.cacheRead ?? 0) + (u.cacheWrite ?? 0);
    tokensOut += u.output ?? 0;
    costInr += u.cost?.total ?? 0;
  }
  return { tokensIn, tokensOut, costInr };
}

/** The review's conversations of one role, oldest first. */
function conversationsOf(state: ReviewState | undefined, role: Role): ConversationId[] {
  return role === ORCHESTRATOR
    ? [ROOT_CONVERSATION_ID]
    : (state?.subagents ?? []).filter((one) => one.role === role).map((one) => one.conversationId);
}

/** How many of a role's latest tool calls were broken, one after another. */
async function brokenCallsInRow(harness: Harness, conversations: ConversationId[], role: Role): Promise<number> {
  const ctx = BACKGROUND_CONTEXT;
  let broken = 0;
  for (const conversationId of [...conversations].reverse()) {
    const conversation = await harness.conversation(conversationId, ctx);
    let cursor: Cursor | undefined;
    while (conversation) {
      const page = await conversation.entries({ order: "descending" }, 100, cursor, ctx);
      for (const entry of page.items) {
        // The orchestrator's count starts again with each request. A sub-agent's runs on through its conversations.
        if (entry.kind === UserEntry.kind && role === ORCHESTRATOR) {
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

/** The team's rounds, tokens and cost, and each role's share. */
async function teamTranscript(
  harness: Harness,
  state: ReviewState | undefined,
  providerIds: Record<Role, string>,
): Promise<Transcript> {
  const { models } = await harness.usage(BACKGROUND_CONTEXT);
  const roles = byRole((): RoleTotals => ({ rounds: 0, tokens_in: 0, tokens_out: 0, cost_inr: 0 }));
  let modelOwnWords = "";
  for (const role of ROLES) {
    const { tokensIn, tokensOut, costInr } = sumUsage(models, `${providerIds[role]}/`);
    Object.assign(roles[role], { tokens_in: tokensIn, tokens_out: tokensOut, cost_inr: Number(costInr.toFixed(6)) });
    for (const conversationId of conversationsOf(state, role)) {
      const summary = await readTranscriptSummary(harness, conversationId);
      roles[role].rounds += summary.rounds;
      if (role === ORCHESTRATOR) {
        modelOwnWords = summary.modelOwnWords;
      }
    }
  }
  const rounds = ROLES.reduce((total, role) => total + roles[role].rounds, 0);
  return { rounds, ...sumUsage(models), modelOwnWords, roles };
}

function limitOf(status: string | undefined): LimitHit | null {
  return status === "turn_limit" || status === "cost_limit" || status === "daily_cost_limit" ||
      status === "time_limit" || status === "broken_tool_calls"
    ? status
    : null;
}

type Transcript = {
  rounds: number;
  tokensIn: number;
  tokensOut: number;
  costInr: number;
  modelOwnWords: string;
  roles: Record<Role, RoleTotals>;
};

const NO_TRANSCRIPT: Transcript = {
  rounds: 0,
  tokensIn: 0,
  tokensOut: 0,
  costInr: 0,
  modelOwnWords: "",
  roles: byRole(() => ({ rounds: 0, tokens_in: 0, tokens_out: 0, cost_inr: 0 })),
};

/** Replaces every guard token and model key in a text. */
function redactor(config: ReviewConfig): (text: string) => string {
  const secrets = secretsOf(config);
  return (text) => redactSecrets(text, ...secrets);
}

function secretsOf(config: ReviewConfig): string[] {
  return [...ROLES.map((role) => config.roles[role].token), ...config.apiKeys];
}

function buildResultFromState(
  reviewState: ReviewState,
  runFailure: { reason: string; detail?: string } | undefined,
  submissionStatus: string,
  transcript: Transcript,
  versions: Versions,
  config: ReviewConfig,
): ReviewResult {
  const redact = redactor(config);
  const ended = reviewState.ended;

  const result = (
    status: ReviewResult["status"],
    message: string,
    limitHit: LimitHit | null = null,
    proposal: Exclude<ProposalStatus, "started"> | null = null,
  ): ReviewResult => ({
    status,
    hold_id: proposal === "held" ? reviewState.holdId : null,
    message: redact(message),
    rounds: transcript.rounds,
    tokens_in: transcript.tokensIn,
    tokens_out: transcript.tokensOut,
    cost_inr: Number(transcript.costInr.toFixed(6)),
    proposal_sent: proposal !== null,
    proposal_status: proposal,
    limit_hit: limitHit,
    model_own_words: redact(transcript.modelOwnWords),
    skill_version: versions.skill_version,
    skill_sha256: versions.skill_sha256,
    versions,
    roles: transcript.roles,
    drafts: reviewState.drafts ?? [],
    trace_id: null,
  });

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

    if (ended) {
      message = `${ended.message} A proposal was sent with status ${propStatus}. ${message}`;
    }
    return result(propStatus, message, limitOf(ended?.status), propStatus);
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
    if (reviewState.drafts?.at(-1)?.verdict === "object") {
      return result("verifier_objected", "The verifier objected to the last draft. No proposal was sent.");
    }
    return result("no_change_proposed", "No change proposed.");
  }

  return result("provider_error", "Review ended without an answer.");
}

async function readExistingStateBeforeConnect(statePath: string, providerIds: Record<Role, string>): Promise<{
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
    return { reviewState, transcript: await teamTranscript(harness, reviewState, providerIds) };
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
  const control = new RunControl(config.statePath, config.stop);
  try {
    return await review(config, control);
  } finally {
    control.dispose();
  }
}

async function review(config: ReviewConfig, control: RunControl): Promise<ReviewResult> {
  const ctx = BACKGROUND_CONTEXT;
  const { limits } = config;
  const redact = redactor(config);
  const tracing = new TraceSession(
    config.tracing ?? null,
    config.langfuseSecret,
    config.langfuseProjectId,
    secretsOf(config),
    { reviewId: config.reviewId, sku: config.sku, site: config.site },
  );
  setActiveTracing(tracing);
  tracing.startRoot(config.requestText);
  const prompts = byRole((role) => buildSystemPrompt(role, config.sku, config.site, config.roles[role].skill.body));
  const providerIds = byRole((role) => config.roles[role].provider.id);
  const orchestrator = config.roles.orchestrator;
  const currentVersions: Versions = {
    code_commit: config.codeCommit,
    prompt_sha256: sha256(prompts.orchestrator),
    skill_version: orchestrator.skill.version,
    skill_sha256: orchestrator.skill.sha256,
    models: byRole((role) => config.roles[role].model.id),
    roles: byRole((role) => ({
      skill_version: config.roles[role].skill.version,
      skill_sha256: config.roles[role].skill.sha256,
      prompt_sha256: sha256(prompts[role]),
    })),
    settings_sha256: config.settingsSha256,
  };

  // One connection for each role, each with that role's token.
  const connections: Partial<Record<Role, GuardConnection>> = {};
  const closeConnections = async () => {
    await Promise.all(Object.values(connections).map((connection) => connection.close()));
  };
  try {
    for (const role of ROLES) {
      connections[role] = await connectGuard(
        config.guardUrl,
        config.roles[role].token,
        limits.toolTimeoutMs,
        tracing,
      );
    }
  } catch (err) {
    await closeConnections();
    // Before reporting guard_unreachable, check if a previous run had already started a proposal.
    let existing = null;
    try {
      existing = await readExistingStateBeforeConnect(config.statePath, providerIds);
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
    const detail = redact(err instanceof Error ? err.message : String(err));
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
      model_own_words: redact(transcript.modelOwnWords),
      skill_version: versions.skill_version,
      skill_sha256: versions.skill_sha256,
      versions,
      roles: transcript.roles,
      drafts: existing?.reviewState.drafts ?? [],
      trace_id: null,
    }, tracing);
  }

  let storage: Awaited<ReturnType<typeof openNodeSqliteStorage>> | undefined;
  let harness: Harness | undefined;
  try {
    const review = { sku: config.sku, site: config.site };

    /** A role's guard tools, bound to its own connection. */
    const guardTools = (role: Role, verify?: GuardToolOptions["verify"]) => {
      const connection = connections[role]!;
      const offered = connection.tools.filter((tool) => config.roles[role].tools.includes(tool.name));
      const changes = role === ORCHESTRATOR
        ? []
        : offered.filter((tool) => tool.name === SAVE_NOTE || !isReadOnlyTool(tool));
      if (changes.length > 0) {
        throw new Error(`${role} may not be offered ${changes.map((tool) => tool.name).join(", ")}: it changes something`);
      }
      return buildGuardTools({
        role,
        connection,
        tools: offered,
        timeoutMs: limits.toolTimeoutMs,
        redact,
        tracing,
        checks: config.checks,
        review,
        control,
        readRetries: limits.retries.read,
        timeoutMinutes: limits.reviewTimeoutMinutes,
        maxNotes: limits.maxNotesPerReview,
        verify,
      });
    };

    const registry = createRegistry();
    const subagent = (role: SubagentRole): Subagent => {
      const tools = guardTools(role);
      const extension = defineExtension({ name: `role-${role}`, tools });
      registry.install(extension);
      const { model, provider, thinkingLevel } = config.roles[role];
      return { extension, tools, model, providerId: provider.id, thinkingLevel };
    };
    const subagents = {
      [DOCUMENT_READER]: subagent(DOCUMENT_READER),
      [ITEM_REVIEWER]: subagent(ITEM_REVIEWER),
      [VERIFIER]: subagent(VERIFIER),
    };
    const verify = config.verifier.enabled
      ? buildVerify({
        subagent: subagents.verifier,
        settings: config.verifier,
        review,
        control,
        tracing,
        redact,
        timeoutMinutes: limits.reviewTimeoutMinutes,
        conversation: async (id) => harness?.conversation(id, ctx),
      })
      : undefined;
    const orchestratorTools = [
      ...guardTools(ORCHESTRATOR, verify),
      ...buildAskTools({
        subagents,
        review,
        checks: config.checks,
        control,
        tracing,
        redact,
        timeoutMinutes: limits.reviewTimeoutMinutes,
        conversation: async (id) => harness?.conversation(id, ctx),
      }),
    ];
    const orchestratorExtension = defineExtension({
      name: `role-${ORCHESTRATOR}`,
      tools: orchestratorTools,
      // Rendered on every request, so a compaction cannot drop it.
      sections: [section("review-state", async (input, context) => {
        const state = await input.read.snapshot(ReviewDoc, input.conversationId, context);
        return `Change proposed in this review: ${state?.proposalStarted ? "yes" : "no"}`;
      })],
    });
    registry.install(orchestratorExtension);

    const models = createModels();
    storage = await openNodeSqliteStorage(config.statePath);

    /** Why the next model call of any role may not be made, saved with the review, or null. */
    const beforeModelCall = async (carriedInr: number): Promise<string | null> => {
      if (!harness) {
        return null;
      }
      const state = await harness.snapshot(ReviewDoc, ROOT_CONVERSATION_ID, ctx);
      if (state?.proposalStarted) {
        if (state.proposalStatus === "started") {
          await harness.commit(async (tx) => {
            const doc = await tx.doc(ReviewDoc, ROOT_CONVERSATION_ID);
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
      const end = (status: Parameters<typeof markEnded>[1], message: string) =>
        open.commit((tx) => markEnded(tx, status, message), ctx);

      const cause = control.cause();
      if (cause !== null) {
        return end(cause, stopOrTimeMessage(cause, limits.reviewTimeoutMinutes));
      }
      for (const role of ROLES) {
        const broken = await brokenCallsInRow(harness, conversationsOf(state, role), role);
        if (broken >= limits.maxBrokenToolCalls) {
          return end("broken_tool_calls", `Limit reached: ${broken} broken tool calls in a row.`);
        }
      }
      if (limits.maxTurns !== "no_limit") {
        const { rounds } = await teamTranscript(harness, state, providerIds);
        if (rounds >= limits.maxTurns) {
          return end("turn_limit", `Limit reached: ${limits.maxTurns} rounds.`);
        }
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

    /** One line of the spend ledger. */
    const addSpend = async (role: Role, model: string, usage: Usage, estimated: boolean) => {
      try {
        config.ledger.add({
          ts: new Date().toISOString(),
          review_id: config.reviewId,
          role,
          model,
          tokens_in: usage.input + usage.cacheRead + usage.cacheWrite,
          tokens_out: usage.output,
          cost_inr: usage.cost.total,
          ...(estimated ? { estimated: true as const } : {}),
        });
      } catch (err) {
        // With a daily cap, a cost that cannot be recorded ends the review.
        if (limits.dailyCostInr !== "no_limit" && harness) {
          await harness.commit(
            (tx) => markEnded(tx, "daily_cost_limit", "A cost could not be written to the ledger."),
            ctx,
          );
          return;
        }
        process.stderr.write(`spend ledger not written: ${err instanceof Error ? err.message : String(err)}\n`);
      }
    };

    // Every model call of every role goes through the same gate.
    for (const role of ROLES) {
      models.setProvider(wrapProvider(config.roles[role].provider, {
        role,
        before: beforeModelCall,
        spent: (message) => addSpend(role, message.model, message.usage, false),
        // Only the daily cap counts an estimate, so there is none without a cap.
        unreported: async (model, usage) => {
          if (limits.dailyCostInr !== "no_limit") {
            await addSpend(role, model, usage, true);
          }
        },
        signal: control.signal,
        timeoutMs: limits.modelTimeoutMs,
        retries: limits.retries.model,
        secrets: secretsOf(config),
        tracing,
      }));
    }

    harness = await Harness.open(
      storage,
      {
        models,
        registry,
        settings: {
          // A conversation gets no tools unless its extensions are named.
          extensions: [],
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
        model: { provider: orchestrator.provider.id, modelId: orchestrator.model.id },
        thinkingLevel: orchestrator.thinkingLevel,
        extensions: [orchestratorExtension],
        instructions: prompts.orchestrator,
      },
    });

    let record = await harness.snapshot(ReviewDoc, root.id, ctx);
    if (!record?.versions || record.startedAt === undefined) {
      // The instructions and the record of them must agree, also after a crash between the two.
      await root.configure({ instructions: prompts.orchestrator }, ctx);
      await harness.commit(async (tx) => {
        const doc = await tx.doc(ReviewDoc, root.id);
        doc.versions = currentVersions;
        doc.prompts = prompts;
        doc.request = config.requestText;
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
      `Request: ${record?.request ?? config.requestText}`,
    ].join("\n");

    // A draft with no verdict was being verified when the last process ended. The verifier is not asked again.
    const cutOff = record?.drafts?.some((draft) => draft.verdict === null);
    if (cutOff && !record?.proposalStarted && control.cause() === null) {
      await harness.commit(
        (tx) => markEnded(tx, "verifier_failed", "The verifier was cut off by a restart."),
        ctx,
      );
    }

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
    const transcript = await teamTranscript(harness, finalState, providerIds);
    if (finalState?.ended?.status === "stopped") {
      control.clearStopRequest();
    }

    return withTraceId(
      buildResultFromState(
        finalState ?? ReviewDoc.definition.initial(),
        live?.runFailure,
        settled.status,
        transcript,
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
    await closeConnections();
  }
}
