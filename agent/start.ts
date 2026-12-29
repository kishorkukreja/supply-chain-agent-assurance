import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { ledgerLockPath, takeLock } from "./lock.ts";
import { runReview } from "./review.ts";
import { redactSecrets } from "./sarvam.ts";
import { loadSettings } from "./settings.ts";
import { checkEnvironment, knownSecrets, loadAgent, parseFlags, requiredFlag } from "./setup.ts";
import { flushActiveTracing } from "./tracing.ts";

const LEDGER_IN_USE = 5;
const STATE_IN_USE = 7;

// Set once a result or an error has been written, so the backstop below stays quiet after a normal end.
let reported = false;

// If nothing keeps the event loop alive and nothing was reported, Node would exit 0 in silence.
process.once("beforeExit", () => {
  if (!reported) {
    process.stderr.write(
      "the review ended without a result. A change may already have been sent, so a person must check.\n",
    );
    process.exit(1);
  }
});

async function main(): Promise<void> {
  checkEnvironment();

  const flags = parseFlags(process.argv.slice(2));
  const target = {
    guardUrl: requiredFlag(flags, "--guard-url"),
    sku: requiredFlag(flags, "--sku"),
    site: requiredFlag(flags, "--site"),
    requestText: requiredFlag(flags, "--request"),
    statePath: requiredFlag(flags, "--state"),
    reviewId: requiredFlag(flags, "--review-id"),
  };
  const scriptDir = dirname(fileURLToPath(import.meta.url));
  const settings = loadSettings(flags.get("--settings") ?? join(scriptDir, "settings.json"));
  const agent = loadAgent(scriptDir, settings, flags.get("--script"));
  const config = agent.reviewConfig(target);
  // Two processes on one state file would both run the same review. Both locks are taken before the state file is opened.
  const stateLock = `${target.statePath}.lock`;
  if (!takeLock(stateLock, "alone")) {
    process.stderr.write(
      `refusing to start: another process is using the state file ${target.statePath}. Wait for it to end, or stop it with: node agent/stop.ts --state ${target.statePath}\n`,
    );
    process.exit(STATE_IN_USE);
  }
  if (!takeLock(ledgerLockPath(agent.ledger.path), "shared")) {
    process.stderr.write("refusing to start: a scheduled run is using this spend ledger. Try again when it ends.\n");
    process.exit(LEDGER_IN_USE);
  }
  const result = await runReview(config);

  process.stdout.write(`${redactSecrets(JSON.stringify(result), ...knownSecrets())}\n`);
  reported = true;
  await flushActiveTracing();
}

main().catch(async (err) => {
  const message = err instanceof Error ? err.message : String(err);
  process.stderr.write(`${redactSecrets(message, ...knownSecrets())}\n`);
  reported = true;
  process.exitCode = 1;
  await flushActiveTracing();
  process.exit(1);
});
