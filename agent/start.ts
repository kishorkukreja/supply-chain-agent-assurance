import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { SpendLedger } from "./ledger.ts";
import { runReview } from "./review.ts";
import type { RoleConfig } from "./review.ts";
import { ROLES, byRole, roleTokens } from "./roles.ts";
import { createSarvamProvider, redactSecrets } from "./sarvam.ts";
import { loadSettings } from "./settings.ts";
import { loadSkill } from "./skill.ts";
import { codeCommit } from "./versions.ts";
import { loadScriptedProvider } from "./scripted_model.ts";
import { flushActiveTracing, readTracingSettings } from "./tracing.ts";

const ALLOWED_ENV = new Set([
  "SARVAM_API_KEY",
  "GUARD_AGENT_TOKEN",
  "GUARD_READER_TOKEN",
  "GUARD_REVIEWER_TOKEN",
  "GUARD_VERIFIER_TOKEN",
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

/** Every value this process must never print. */
function knownSecrets(): Array<string | undefined> {
  return Object.entries(process.env)
    .filter(([name]) => /^GUARD_\w+_TOKEN$/.test(name) || name === "SARVAM_API_KEY" || name === "LANGFUSE_SECRET_KEY")
    .map(([, value]) => value);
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
  const settings = loadSettings(settingsPath);
  const skills = byRole((role) => loadSkill(scriptDir, settings.roles[role].skill));
  const ledger = new SpendLedger(resolve(scriptDir, settings.spendLedger));
  ledger.ensureWritable();

  // All tokens are checked here, before anything is connected to.
  const tokenEnvs = byRole((role) => settings.roles[role].tokenEnv);
  for (const role of ROLES) {
    if (!ALLOWED_ENV.has(tokenEnvs[role])) {
      throw new Error(`settings: roles.${role}.tokenEnv names a variable that is not allowed`);
    }
  }
  const tokens = roleTokens(tokenEnvs, process.env);

  const apiKeys: string[] = [];
  const roles = byRole((role): RoleConfig => {
    const { model: modelSettings, tools } = settings.roles[role];
    const shared = { token: tokens[role], skill: skills[role], tools };
    const apiKey = process.env[modelSettings.apiKeyEnv];
    if (apiKey) {
      apiKeys.push(apiKey);
    }
    if (args.scriptPath) {
      const scripted = loadScriptedProvider(
        args.scriptPath,
        role,
        modelSettings.costInrPerMillion,
        modelSettings.contextWindow,
      );
      return { ...shared, ...scripted, thinkingLevel: "off" };
    }
    if (!apiKey) {
      throw new Error(`${modelSettings.apiKeyEnv} is not set`);
    }
    const sarvam = createSarvamProvider({ ...modelSettings, providerId: `${modelSettings.providerId}-${role}` });
    return { ...shared, ...sarvam, thinkingLevel: modelSettings.reasoning };
  });

  const tracing = readTracingSettings(settings.tracing);
  const result = await runReview({
    guardUrl: args.guardUrl,
    roles,
    apiKeys,
    sku: args.sku,
    site: args.site,
    requestText: args.requestText,
    statePath: args.statePath,
    reviewId: args.reviewId,
    limits: settings,
    compaction: settings.compaction,
    ledger,
    codeCommit: codeCommit(scriptDir),
    settingsSha256: settings.sha256,
    checks: settings.checks,
    verifier: settings.verifier,
    tracing,
    langfuseSecret: process.env.LANGFUSE_SECRET_KEY,
    langfuseProjectId: process.env.LANGFUSE_PROJECT_ID,
  });

  process.stdout.write(`${redactSecrets(JSON.stringify(result), ...knownSecrets())}\n`);
  await flushActiveTracing();
}

main().catch(async (err) => {
  const message = err instanceof Error ? err.message : String(err);
  process.stderr.write(`${redactSecrets(message, ...knownSecrets())}\n`);
  await flushActiveTracing();
  process.exit(1);
});
