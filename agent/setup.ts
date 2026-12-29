// What every way of starting the agent needs: a clean environment, the settings, the tokens and the models.
import { resolve } from "node:path";
import { SpendLedger } from "./ledger.ts";
import type { ReviewConfig, RoleConfig } from "./review.ts";
import { ROLES, byRole, roleTokens } from "./roles.ts";
import { createSarvamProvider } from "./sarvam.ts";
import { loadScriptedProvider } from "./scripted_model.ts";
import type { Settings } from "./settings.ts";
import { loadSkill } from "./skill.ts";
import { readTracingSettings } from "./tracing.ts";
import { codeCommit } from "./versions.ts";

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

export function checkEnvironment(): void {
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
export function knownSecrets(): Array<string | undefined> {
  return Object.entries(process.env)
    .filter(([name]) => /^GUARD_\w+_TOKEN$/.test(name) || name === "SARVAM_API_KEY" || name === "LANGFUSE_SECRET_KEY")
    .map(([, value]) => value);
}

/** The values of `--name value` pairs. */
export function parseFlags(argv: string[]): Map<string, string> {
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
  return values;
}

export function requiredFlag(values: Map<string, string>, name: string): string {
  const value = values.get(name);
  if (!value || value.trim().length === 0) {
    throw new Error(`missing required argument ${name}`);
  }
  return value;
}

/** What differs from one review to the next. */
export type Target = {
  guardUrl: string;
  sku: string;
  site: string;
  requestText: string;
  statePath: string;
  reviewId: string;
};

/** Checks the skills, the ledger and the tokens now, and builds each review's configuration when asked. */
export function loadAgent(scriptDir: string, settings: Settings, scriptPath?: string): {
  ledger: SpendLedger;
  reviewConfig: (target: Target) => ReviewConfig;
} {
  const skills = byRole((role) => {
    const { skill, skillSha256 } = settings.roles[role];
    return loadSkill(scriptDir, skill, skillSha256);
  });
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
  const commit = codeCommit(scriptDir);

  const reviewConfig = (target: Target): ReviewConfig => {
    const apiKeys: string[] = [];
    // New providers for each review, so that each counts only its own calls.
    const roles = byRole((role): RoleConfig => {
      const { model: modelSettings, tools } = settings.roles[role];
      const shared = { token: tokens[role], skill: skills[role], tools };
      const apiKey = process.env[modelSettings.apiKeyEnv];
      if (apiKey) {
        apiKeys.push(apiKey);
      }
      if (scriptPath) {
        const scripted = loadScriptedProvider(
          scriptPath,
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

    return {
      ...target,
      roles,
      apiKeys,
      limits: settings,
      compaction: settings.compaction,
      ledger,
      codeCommit: commit,
      settingsSha256: settings.sha256,
      checks: settings.checks,
      verifier: settings.verifier,
      tracing: readTracingSettings(settings.tracing),
      langfuseSecret: process.env.LANGFUSE_SECRET_KEY,
      langfuseProjectId: process.env.LANGFUSE_PROJECT_ID,
    };
  };
  return { ledger, reviewConfig };
}
