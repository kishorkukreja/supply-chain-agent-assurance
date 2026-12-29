import { readFileSync } from "node:fs";
import type { CheckSettings } from "./checks.ts";
import { ROLES, toolListProblem } from "./roles.ts";
import type { Role } from "./roles.ts";
import type { SarvamSettings } from "./sarvam.ts";
import type { TracingSettings } from "./tracing.ts";
import type { VerifierSettings } from "./verifier.ts";
import { sha256 } from "./versions.ts";

/** A positive number, or the exact text "no_limit". */
export type Limit = number | "no_limit";

export type RunLimits = {
  maxTurns: Limit;
  maxCostInr: Limit;
  dailyCostInr: Limit;
  reviewTimeoutMinutes: number;
  modelTimeoutMs: number;
  toolTimeoutMs: number;
  retries: { model: number; read: number };
  maxBrokenToolCalls: number;
  maxNotesPerReview: number;
};

export type CompactionSettings = {
  enabled: boolean;
  reserveTokens: number;
  keepRecentTokens: number;
  backgroundTokens: number;
};

export type RoleSettings = {
  /** The environment variable that holds this role's guard token. */
  tokenEnv: string;
  /** The guard tools this role may be offered. */
  tools: string[];
  skill: string;
  /** The SHA-256 of the reviewed version of the skill file. */
  skillSha256: string;
  model: SarvamSettings;
};

export type Settings = RunLimits & {
  spendLedger: string;
  /** A scheduled run takes no more items after this many reviews fail one after another. */
  maxFailuresInARow: number;
  checks: CheckSettings;
  compaction: CompactionSettings;
  roles: Record<Role, RoleSettings>;
  verifier: VerifierSettings;
  tracing?: TracingSettings;
  sha256: string;
};

type Block = Record<string, unknown>;

const positive = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value) && value > 0;
const positiveInt = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) > 0;
const count = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;
const text = (value: unknown): value is string => typeof value === "string" && value.trim() !== "";
const sha256Hex = (value: unknown): boolean => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
const block = (value: unknown): Block => (value && typeof value === "object" ? value as Block : {});

function need(ok: boolean, name: string, rule: string): void {
  if (!ok) {
    throw new Error(`settings: "${name}" must be ${rule}`);
  }
}

/** Refuses a missing or malformed value, so that a typo is never read as "off" or "no limit". */
export function loadSettings(path: string): Settings {
  const bytes = readFileSync(path);
  const settings = JSON.parse(bytes.toString("utf-8")) as Settings;

  need(
    settings.maxTurns === "no_limit" || positiveInt(settings.maxTurns),
    "maxTurns",
    'a positive whole number or "no_limit"',
  );
  for (const name of ["maxCostInr", "dailyCostInr"] as const) {
    need(settings[name] === "no_limit" || positive(settings[name]), name, 'a positive number or "no_limit"');
  }
  for (const name of ["reviewTimeoutMinutes", "modelTimeoutMs", "toolTimeoutMs"] as const) {
    need(positive(settings[name]), name, "a positive number");
  }
  const retries = block(settings.retries);
  need(count(retries.model) && count(retries.read), "retries", '{"model": n, "read": n} with whole numbers');
  need(positiveInt(settings.maxBrokenToolCalls), "maxBrokenToolCalls", "a positive whole number");
  need(count(settings.maxNotesPerReview), "maxNotesPerReview", "a whole number");
  need(positiveInt(settings.maxFailuresInARow), "maxFailuresInARow", "a positive whole number");
  const compaction = block(settings.compaction);
  need(
    typeof compaction.enabled === "boolean" &&
      ["reserveTokens", "keepRecentTokens", "backgroundTokens"].every((key) => count(compaction[key])),
    "compaction",
    '"enabled", "reserveTokens", "keepRecentTokens" and "backgroundTokens"',
  );
  need(text(settings.spendLedger), "spendLedger", "a path");
  for (const role of ROLES) {
    checkRole(role, block(block(settings.roles)[role]));
  }
  const verifier = block(settings.verifier);
  need(
    typeof verifier.enabled === "boolean" && count(verifier.maxRevisions),
    "verifier",
    'a block with "enabled" (true or false) and "maxRevisions" (a whole number)',
  );
  const checks = block(settings.checks);
  need(
    typeof checks.enabled === "boolean" && positiveInt(checks.maxDocumentChars),
    "checks",
    'a block with "enabled" (true or false) and "maxDocumentChars"',
  );
  return { ...settings, sha256: sha256(bytes) };
}

// sarvam-105b takes at most this much context.
const CONTEXT_CEILING: ReadonlyMap<string, number> = new Map([["sarvam-105b", 128_000]]);
const PRICES = ["input", "cachedInput", "output"];
const MODEL_TEXTS = ["providerId", "baseUrl", "apiKeyEnv", "modelId", "reasoning"];

function checkRole(role: Role, settings: Block): void {
  const name = `roles.${role}`;
  need(text(settings.tokenEnv), `${name}.tokenEnv`, "the name of an environment variable");
  need(Array.isArray(settings.tools) && settings.tools.every(text), `${name}.tools`, "a list of tool names");
  const problem = toolListProblem(role, settings.tools as string[]);
  need(problem === null, `${name}.tools`, `changed: ${problem}`);
  need(text(settings.skill), `${name}.skill`, "the path of the skill file");
  need(sha256Hex(settings.skillSha256), `${name}.skillSha256`, "64 lower-case hex characters, the SHA-256 of the skill file");

  const model = block(settings.model);
  for (const key of MODEL_TEXTS) {
    need(text(model[key]), `${name}.model.${key}`, "text");
  }
  for (const key of ["contextWindow", "maxTokens"]) {
    need(positiveInt(model[key]), `${name}.model.${key}`, "a positive whole number");
  }
  need(typeof model.parallelToolCalls === "boolean", `${name}.model.parallelToolCalls`, "true or false");
  const cost = block(model.costInrPerMillion);
  need(
    PRICES.every((key) => typeof cost[key] === "number" && Number.isFinite(cost[key]) && (cost[key] as number) >= 0),
    `${name}.model.costInrPerMillion`,
    'numbers for "input", "cachedInput" and "output"',
  );
  const ceiling = CONTEXT_CEILING.get(model.modelId as string);
  need(
    ceiling === undefined || (model.contextWindow as number) <= ceiling,
    `${name}.model.contextWindow`,
    `at most ${ceiling} for ${model.modelId}`,
  );
}
