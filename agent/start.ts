import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { ledgerLockPath, takeLock } from "./lock.ts";
import { runReview } from "./review.ts";
import { redactSecrets } from "./sarvam.ts";
import { loadSettings } from "./settings.ts";
import { checkEnvironment, knownSecrets, loadAgent, parseFlags, requiredFlag } from "./setup.ts";
import { flushActiveTracing } from "./tracing.ts";

const LEDGER_IN_USE = 5;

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
  if (!takeLock(ledgerLockPath(agent.ledger.path), "shared")) {
    process.stderr.write("refusing to start: a scheduled run is using this spend ledger. Try again when it ends.\n");
    process.exit(LEDGER_IN_USE);
  }
  const result = await runReview(config);

  process.stdout.write(`${redactSecrets(JSON.stringify(result), ...knownSecrets())}\n`);
  await flushActiveTracing();
}

main().catch(async (err) => {
  const message = err instanceof Error ? err.message : String(err);
  process.stderr.write(`${redactSecrets(message, ...knownSecrets())}\n`);
  await flushActiveTracing();
  process.exit(1);
});
