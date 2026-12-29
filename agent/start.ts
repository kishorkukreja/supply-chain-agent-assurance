import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { runReview } from "./review.ts";
import { createSarvamProvider, redactSecrets } from "./sarvam.ts";
import type { SarvamSettings } from "./sarvam.ts";
import { loadScriptedProvider } from "./scripted_model.ts";
import { flushActiveTracing, readTracingSettings } from "./tracing.ts";
import type { TracingSettings } from "./tracing.ts";

const ALLOWED_ENV = new Set([
  "SARVAM_API_KEY",
  "GUARD_AGENT_TOKEN",
  "LANGFUSE_SECRET_KEY",
  "LANGFUSE_PROJECT_ID",
  "PATH",
  "HOME",
  "LANG",
  "LC_ALL",
  "LC_CTYPE",
  "TMPDIR",
  "TEMP",
  "TMP",
  "TERM",
  "USER",
  "LOGNAME",
  "SHELL",
  "TZ",
  "PWD",
  "SHLVL",
  "_",
]);

type SettingsFile = {
  maxTurns: number;
  maxCostInr: number;
  toolTimeoutMs: number;
  model: SarvamSettings;
  tracing?: TracingSettings;
};

type ParsedArgs = {
  guardUrl: string;
  sku: string;
  site: string;
  requestText: string;
  statePath: string;
  reviewId: string;
  scriptPath?: string;
  settingsPath?: string;
};

function checkEnvironment(): void {
  let unexpectedCount = 0;
  for (const name of Object.keys(process.env)) {
    if (!ALLOWED_ENV.has(name)) {
      unexpectedCount += 1;
    }
  }
  if (unexpectedCount > 0) {
    process.stderr.write(
      `refusing to start: ${unexpectedCount} unexpected environment variable(s)\n`,
    );
    process.exit(1);
  }
}

function parseArgs(argv: string[]): ParsedArgs {
  const values = new Map<string, string>();
  for (let i = 0; i < argv.length; i += 1) {
    const flag = argv[i];
    const next = argv[i + 1];
    if (!flag.startsWith("--") || next === undefined) {
      throw new Error(`invalid argument: ${flag}`);
    }
    values.set(flag, next);
    i += 1;
  }

  const required = (name: string): string => {
    const val = values.get(name);
    if (!val || val.trim().length === 0) {
      throw new Error(`missing required argument ${name}`);
    }
    return val;
  };

  return {
    guardUrl: required("--guard-url"),
    sku: required("--sku"),
    site: required("--site"),
    requestText: required("--request"),
    statePath: required("--state"),
    reviewId: required("--review-id"),
    scriptPath: values.get("--script"),
    settingsPath: values.get("--settings"),
  };
}

async function main(): Promise<void> {
  checkEnvironment();

  const args = parseArgs(process.argv.slice(2));
  const scriptDir = dirname(fileURLToPath(import.meta.url));
  const settingsPath = args.settingsPath ?? join(scriptDir, "settings.json");
  const settings = JSON.parse(readFileSync(settingsPath, "utf-8")) as SettingsFile;

  const guardToken = process.env.GUARD_AGENT_TOKEN;
  if (!guardToken || guardToken.length === 0) {
    throw new Error("GUARD_AGENT_TOKEN is not set");
  }

  const apiKey = process.env[settings.model.apiKeyEnv];
  let provider;
  let model;
  let thinkingLevel: "off" | "minimal" | "low" | "medium" | "high" = "off";

  if (args.scriptPath) {
    const scripted = loadScriptedProvider(args.scriptPath, settings.model.costInrPerMillion);
    provider = scripted.provider;
    model = scripted.model;
    thinkingLevel = "off";
  } else {
    if (!apiKey || apiKey.length === 0) {
      throw new Error(`${settings.model.apiKeyEnv} is not set`);
    }
    const sarvam = createSarvamProvider(settings.model);
    provider = sarvam.provider;
    model = sarvam.model;
    thinkingLevel = settings.model.reasoning;
  }

  const tracing = readTracingSettings(settings.tracing);
  const result = await runReview({
    guardUrl: args.guardUrl,
    token: guardToken,
    apiKey,
    sku: args.sku,
    site: args.site,
    requestText: args.requestText,
    statePath: args.statePath,
    reviewId: args.reviewId,
    maxTurns: settings.maxTurns,
    maxCostInr: settings.maxCostInr,
    toolTimeoutMs: settings.toolTimeoutMs,
    thinkingLevel,
    provider,
    model,
    tracing,
    langfuseSecret: process.env.LANGFUSE_SECRET_KEY,
    langfuseProjectId: process.env.LANGFUSE_PROJECT_ID,
  });

  process.stdout.write(`${redactSecrets(
    JSON.stringify(result),
    guardToken,
    apiKey,
    process.env.LANGFUSE_SECRET_KEY,
  )}\n`);
  await flushActiveTracing();
}

main().catch(async (err) => {
  const message = err instanceof Error ? err.message : String(err);
  process.stderr.write(`${redactSecrets(
    message,
    process.env.GUARD_AGENT_TOKEN,
    process.env.SARVAM_API_KEY,
    process.env.LANGFUSE_SECRET_KEY,
  )}\n`);
  await flushActiveTracing();
  process.exit(1);
});
