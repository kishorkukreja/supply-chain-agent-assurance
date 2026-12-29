// Reviews a fixed list of items, one after another, while nobody watches:
//   ./agent/scheduled.sh <env-file> [--tokens <token-file>] --guard-url <url>
// None of this is a control. The guard judges every change as it does when a person starts a review.
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import type { SpendLedger } from "./ledger.ts";
import { watchForSilentEnd } from "./ending.ts";
import { claimStateFile, ledgerLockPath, takeLock } from "./lock.ts";
import { runReview } from "./review.ts";
import type { ReviewConfig, ReviewResult } from "./review.ts";
import { RunControl, stopFilePath } from "./run_control.ts";
import { redactSecrets } from "./sarvam.ts";
import { loadSettings } from "./settings.ts";
import { checkEnvironment, knownSecrets, loadAgent, parseFlags, requiredFlag } from "./setup.ts";
import { flushActiveTracing } from "./tracing.ts";

const EXIT = {
  error: 1,
  noDailyCap: 3,
  alreadyRunning: 4,
  ledgerInUse: 5,
  /** The run ended, but not every item was reviewed without a failure. */
  notAllReviewed: 6,
};

type Status = ReviewResult["status"] | "not_started" | "running" | "error";

/** A review that ends like this did not do its work. Too many in a row end the run. */
const FAILED: ReadonlySet<Status> = new Set<Status>([
  "guard_unreachable", "provider_error", "time_limit", "turn_limit", "cost_limit", "broken_tool_calls",
  "verifier_failed", "agent_check_failed", "outcome_unknown", "ran_not_logged", "error",
]);

/** A rerun on the same day reviews these again. None of the others is reviewed twice. */
const UNFINISHED: ReadonlySet<Status> = new Set<Status>([
  "not_started", "running", "error", "guard_unreachable", "stopped", "daily_cost_limit", "time_limit",
  "provider_error",
]);

/** The review's saved state holds this end for good, so reviewing again takes a new review. Nothing was sent. */
const NEEDS_NEW_REVIEW: ReadonlySet<Status> = new Set<Status>([
  "stopped", "daily_cost_limit", "time_limit", "provider_error",
]);

/** What a review that was cut off may report when it is resumed, when it sent nothing. */
const CUT_OFF: ReadonlySet<Status> = new Set<Status>([...NEEDS_NEW_REVIEW, "verifier_failed"]);

type Item = { sku: string; site: string };

type ItemRecord = Item & {
  review_id: string | null;
  /** How many reviews this item has had today. */
  attempt: number;
  status: Status;
  hold_id: number | null;
  cost_inr: number;
  to_do: string;
};

type Summary = {
  date: string;
  started_at: string;
  ended_at: string | null;
  stopped_because: string | null;
  items: ItemRecord[];
};

const NAME = /^[A-Za-z0-9_-]+$/;

function loadItems(path: string): { request: string; items: Item[] } {
  const list = JSON.parse(readFileSync(path, "utf-8")) as { request?: unknown; items?: unknown };
  const items = Array.isArray(list.items) ? list.items as Item[] : [];
  // The names go into file names.
  const named = items.every((item) =>
    typeof item?.sku === "string" && NAME.test(item.sku) && typeof item.site === "string" && NAME.test(item.site)
  );
  const unique = new Set(items.map((item) => `${item?.sku} ${item?.site}`)).size === items.length;
  if (typeof list.request !== "string" || list.request.trim() === "" || items.length === 0 || !named || !unique) {
    throw new Error(`${path} must hold a "request" text and a list of different "items", each with "sku" and "site"`);
  }
  return { request: list.request, items };
}

function toDo(status: Status, holdId: number | null): string {
  switch (status) {
    case "held":
      return `Decide hold #${holdId ?? "unknown"}.`;
    case "allowed":
      return "Nothing. The change was made.";
    case "no_change_proposed":
      return "Nothing.";
    case "blocked":
      return "Nothing changed. The guard blocked the change; the audit log says why.";
    case "verifier_objected":
      return "Nothing was sent.";
    case "outcome_unknown":
    case "ran_not_logged":
      return "Check the planning system, then close the change with resolve-change.";
    case "error":
      return "The review failed. Read the log and the audit log, then run again.";
    case "not_started":
      return "Not reviewed. Run again.";
    default:
      return UNFINISHED.has(status)
        ? "Nothing was sent. Run again."
        : "Nothing was sent. Find out why; it is not reviewed again today.";
  }
}

function freshRecord(item: Item): ItemRecord {
  return {
    sku: item.sku,
    site: item.site,
    review_id: null,
    attempt: 0,
    status: "not_started",
    hold_id: null,
    cost_inr: 0,
    to_do: toDo("not_started", null),
  };
}

/** Today's summary, with a record for every item on the list. A file that cannot be read ends the run. */
function openSummary(path: string, date: string, items: Item[]): Summary {
  const before = existsSync(path) ? (JSON.parse(readFileSync(path, "utf-8")) as Summary).items : [];
  const same = (a: Item, b: Item) => a.sku === b.sku && a.site === b.site;
  return {
    date,
    started_at: new Date().toISOString(),
    ended_at: null,
    stopped_because: null,
    items: [
      ...items.map((item) => before.find((record) => same(record, item)) ?? freshRecord(item)),
      // Kept, so that an item taken off the list and put back is not reviewed twice.
      ...before.filter((record) => !items.some((item) => same(record, item))),
    ],
  };
}

/** Written to a second file first, so that a kill never leaves half a summary. */
function save(path: string, summary: Summary): void {
  writeFileSync(`${path}.new`, `${JSON.stringify(summary, null, 2)}\n`);
  renameSync(`${path}.new`, path);
}

function reviewId(date: string, item: Item, attempt: number): string {
  // Names hold no ".", so no two items or attempts can share an ID.
  return `scheduled-${date}.${item.sku}.${item.site}${attempt > 1 ? `.${attempt}` : ""}`;
}

type Run = {
  date: string;
  folder: string;
  guardUrl: string;
  request: string;
  summary: Summary;
  summaryPath: string;
  ledger: SpendLedger;
  reviewConfig: ReturnType<typeof loadAgent>["reviewConfig"];
  control: RunControl;
  stop: AbortSignal;
};

/** Runs one item's review to its end and records it. */
async function reviewItem(run: Run, record: ItemRecord, attempt: number): Promise<void> {
  const id = reviewId(run.date, record, attempt);
  Object.assign(record, { review_id: id, attempt, status: "running", hold_id: null, to_do: toDo("running", null) });
  save(run.summaryPath, run.summary);

  let status: Status = "error";
  let holdId: number | null = null;
  try {
    // Held until the process ends, so a review started by hand cannot open this file meanwhile.
    const claim = claimStateFile(join(run.folder, `${id}.sqlite`));
    if (claim.kind !== "taken") {
      throw new Error(
        claim.kind === "refused" ? `the state file cannot be used: ${claim.why}` : `another process is using the state file ${claim.path}`,
      );
    }
    const config: ReviewConfig = {
      ...run.reviewConfig({
        guardUrl: run.guardUrl,
        sku: record.sku,
        site: record.site,
        requestText: run.request,
        statePath: claim.path,
        reviewId: id,
      }),
      stop: run.stop,
    };
    ({ status, hold_id: holdId } = await runReview(config));
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    process.stderr.write(`${id}: ${redactSecrets(message, ...knownSecrets())}\n`);
  }
  await flushActiveTracing();

  const ids = new Set(Array.from({ length: attempt }, (_, i) => reviewId(run.date, record, i + 1)));
  const cost = Number(run.ledger.costOf(ids).toFixed(6));
  Object.assign(record, { status, hold_id: holdId, cost_inr: cost, to_do: toDo(status, holdId) });
  save(run.summaryPath, run.summary);
}

/** Why no other item may be taken, or null. */
function mayNotGoOn(run: Run, cap: number): string | null {
  if (run.control.cause() !== null) {
    return "a stop was asked for";
  }
  try {
    return run.ledger.spentOn(new Date()) >= cap ? `the daily cost cap of ${cap} INR is reached` : null;
  } catch {
    return "the daily cost cap cannot be checked: the spend ledger cannot be read";
  }
}

/** Goes through the list. Returns why it ended early, or null. */
async function reviewAll(run: Run, items: Item[], cap: number, maxFailures: number): Promise<string | null> {
  let failures = 0;
  for (const [index] of items.entries()) {
    const record = run.summary.items[index];
    if (!UNFINISHED.has(record.status)) {
      continue;
    }
    const reason = mayNotGoOn(run, cap);
    if (reason !== null) {
      return reason;
    }
    const cutOff = record.status === "running";
    const next = record.attempt === 0 || NEEDS_NEW_REVIEW.has(record.status) ? record.attempt + 1 : record.attempt;
    await reviewItem(run, record, next);
    // Its saved state can say no more than that it was cut off, for example that its time has run out.
    if (cutOff && CUT_OFF.has(record.status) && mayNotGoOn(run, cap) === null) {
      await reviewItem(run, record, record.attempt + 1);
    }
    if (run.control.cause() !== null) {
      return "a stop was asked for";
    }
    if (record.status === "daily_cost_limit") {
      return "a review reached the daily cost cap";
    }
    failures = FAILED.has(record.status) ? failures + 1 : 0;
    if (failures >= maxFailures) {
      return `${failures} reviews in a row failed`;
    }
  }
  return null;
}

function report(summary: Summary, path: string): string {
  return [
    `Scheduled review ${summary.date} (UTC)`,
    summary.stopped_because === null ? "Went through the list." : `Ended early: ${summary.stopped_because}.`,
    ...summary.items.map((item) => [
      `${item.sku} ${item.site}: ${item.status}`,
      ...(item.hold_id === null ? [] : [`hold #${item.hold_id}`]),
      `${item.cost_inr} INR. ${item.to_do}`,
    ].join(", ")),
    `Summary: ${path}`,
  ].join("\n");
}

function refuse(code: number, why: string): never {
  process.stderr.write(`refusing to start: ${why}\n`);
  process.exit(code);
}

const reported = watchForSilentEnd("the scheduled run");

async function main(): Promise<void> {
  checkEnvironment();

  const flags = parseFlags(process.argv.slice(2));
  const guardUrl = requiredFlag(flags, "--guard-url");
  const scriptDir = dirname(fileURLToPath(import.meta.url));
  const settings = loadSettings(flags.get("--settings") ?? join(scriptDir, "settings.json"));
  const cap = settings.dailyCostInr;
  if (cap === "no_limit") {
    refuse(EXIT.noDailyCap, 'a scheduled run needs a daily cost cap, and "dailyCostInr" is "no_limit"');
  }
  const list = loadItems(flags.get("--items") ?? join(scriptDir, "scheduled-items.json"));
  const stateDir = flags.get("--state-dir") ?? join(scriptDir, "state", "scheduled");
  const agent = loadAgent(scriptDir, settings, flags.get("--script"));

  // Both locks are held until the process ends.
  const runLock = join(stateDir, "run.lock");
  if (!takeLock(runLock, "alone")) {
    refuse(EXIT.alreadyRunning, "a scheduled run is already running");
  }
  if (!takeLock(ledgerLockPath(agent.ledger.path), "alone")) {
    refuse(EXIT.ledgerInUse, "another review is using the spend ledger, and two could both pass the daily cap");
  }

  // A stop left from an earlier run is not meant for this one.
  rmSync(stopFilePath(runLock), { force: true });
  const stop = new AbortController();
  const control = new RunControl(runLock);
  control.signal.addEventListener("abort", () => stop.abort(), { once: true });

  const date = new Date().toISOString().slice(0, 10);
  const folder = join(stateDir, date);
  mkdirSync(folder, { recursive: true });
  const summaryPath = join(stateDir, `${date}.json`);
  const summary = openSummary(summaryPath, date, list.items);
  const run: Run = {
    date,
    folder,
    guardUrl,
    request: list.request,
    summary,
    summaryPath,
    ledger: agent.ledger,
    reviewConfig: agent.reviewConfig,
    control,
    stop: stop.signal,
  };

  summary.stopped_because = await reviewAll(run, list.items, cap, settings.maxFailuresInARow);
  summary.ended_at = new Date().toISOString();
  save(summaryPath, summary);
  control.clearStopRequest();
  control.dispose();
  process.stdout.write(`${redactSecrets(report(summary, summaryPath), ...knownSecrets())}\n`);

  const clean = summary.stopped_because === null &&
    summary.items.every((item) => !UNFINISHED.has(item.status) && !FAILED.has(item.status));
  if (!clean) {
    process.exitCode = EXIT.notAllReviewed;
  }
  reported();
}

main().catch(async (err) => {
  const message = err instanceof Error ? err.message : String(err);
  process.stderr.write(`${redactSecrets(message, ...knownSecrets())}\n`);
  reported();
  await flushActiveTracing();
  process.exit(EXIT.error);
});
