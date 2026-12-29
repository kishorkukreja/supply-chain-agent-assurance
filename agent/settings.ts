import { readFileSync } from "node:fs";
import type { CheckSettings } from "./checks.ts";
import type { SarvamSettings } from "./sarvam.ts";
import type { TracingSettings } from "./tracing.ts";

export type Settings = {
  maxTurns: number;
  maxCostInr: number;
  toolTimeoutMs: number;
  skill: string;
  checks: CheckSettings;
  model: SarvamSettings;
  tracing?: TracingSettings;
};

/** Refuses a missing or malformed value, so that a typo is never read as "off". */
export function loadSettings(path: string): Settings {
  const settings = JSON.parse(readFileSync(path, "utf-8")) as Settings;
  if (typeof settings.skill !== "string" || settings.skill.trim() === "") {
    throw new Error('settings: "skill" must be the path of the skill file');
  }
  const checks = settings.checks as Partial<CheckSettings> | undefined;
  if (
    typeof checks?.enabled !== "boolean" ||
    !Number.isSafeInteger(checks.maxDocumentChars) ||
    (checks.maxDocumentChars as number) < 1
  ) {
    throw new Error('settings: "checks" must hold "enabled" (true or false) and "maxDocumentChars"');
  }
  return settings;
}
