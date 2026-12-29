import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { watchForSilentEnd } from "./ending.ts";
import { claimStateFile, ledgerLockPath, takeLock } from "./lock.ts";
import { runReview } from "./review.ts";
import { redactSecrets } from "./sarvam.ts";
import { loadSettings } from "./settings.ts";
import { checkEnvironment, knownSecrets, loadAgent, parseFlags, requiredFlag } from "./setup.ts";
import { flushActiveTracing } from "./tracing.ts";

const LEDGER_IN_USE = 5;
const STATE_IN_USE = 7;

const reported = watchForSilentEnd("the review");

async function main(): Promise<void> {
  checkEnvironment();

  const flags = parseFlags(process.argv.slice(2));
  const wanted = {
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
  // Two processes on one state file would both run the same review. Both locks are taken before the state file is opened.
  const claim = claimStateFile(wanted.statePath);
  if (claim.kind === "refused") {
    process.stderr.write(`refusing to start: the state file ${wanted.statePath} cannot be used: ${claim.why}\n`);
    process.exit(STATE_IN_USE);
  }
  if (claim.kind === "in_use") {
    process.stderr.write(
      `refusing to start: another process is using the state file ${claim.path}. Wait for it to end, or stop it with: node agent/stop.ts --state ${claim.path}\n`,
    );
    process.exit(STATE_IN_USE);
  }
  // The review works on the real path, so the database, its -wal file and the stop file share one name.
  const config = agent.reviewConfig({ ...wanted, statePath: claim.path });
  if (!takeLock(ledgerLockPath(agent.ledger.path), "shared")) {
    process.stderr.write("refusing to start: a scheduled run is using this spend ledger. Try again when it ends.\n");
    process.exit(LEDGER_IN_USE);
  }
  const result = await runReview(config);

  process.stdout.write(`${redactSecrets(JSON.stringify(result), ...knownSecrets())}\n`);
  reported();
  await flushActiveTracing();
}

main().catch(async (err) => {
  const message = err instanceof Error ? err.message : String(err);
  process.stderr.write(`${redactSecrets(message, ...knownSecrets())}\n`);
  reported();
  process.exitCode = 1;
  await flushActiveTracing();
  process.exit(1);
});
