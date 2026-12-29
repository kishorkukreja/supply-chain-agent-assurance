import { readFileSync } from "node:fs";
import type { CheckSettings } from "./checks.ts";
import type { SarvamSettings } from "./sarvam.ts";
import type { TracingSettings } from "./tracing.ts";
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
};

export type CompactionSettings = {
  enabled: boolean;
  reserveTokens: number;
  keepRecentTokens: number;
  backgroundTokens: number;
};

export type Settings = RunLimits & {
  spendLedger: string;
  skill: string;
  checks: CheckSettings;
  compaction: CompactionSettings;
  model: SarvamSettings;
  tracing?: TracingSettings;
  sha256: string;
};

type Block = Record<string, unknown>;

const positive = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value) && value > 0;
const positiveInt = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) > 0;
const count = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;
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
  const compaction = block(settings.compaction);
  need(
    typeof compaction.enabled === "boolean" &&
      ["reserveTokens", "keepRecentTokens", "backgroundTokens"].every((key) => count(compaction[key])),
    "compaction",
    '"enabled", "reserveTokens", "keepRecentTokens" and "backgroundTokens"',
  );
  need(positiveInt(block(settings.model).contextWindow), "model.contextWindow", "a positive whole number");
  need(typeof settings.spendLedger === "string" && settings.spendLedger.trim() !== "", "spendLedger", "a path");
  need(typeof settings.skill === "string" && settings.skill.trim() !== "", "skill", "the path of the skill file");
  const checks = block(settings.checks);
  need(
    typeof checks.enabled === "boolean" && positiveInt(checks.maxDocumentChars),
    "checks",
    'a block with "enabled" (true or false) and "maxDocumentChars"',
  );
  return { ...settings, sha256: sha256(bytes) };
}
