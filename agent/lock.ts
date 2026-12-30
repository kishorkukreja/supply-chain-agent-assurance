// File locks through flock(1). The kernel drops a lock when its process dies, so there is no file to clean up.
import { spawnSync } from "node:child_process";
import { closeSync, lstatSync, mkdirSync, openSync, realpathSync, statSync } from "node:fs";
import { basename, dirname, join } from "node:path";

/** Many may hold a lock "shared" at once. "alone" means no one else holds it in either way. */
export type LockMode = "shared" | "alone";

const HELD_BY_ANOTHER = 75;

/** Every review holds this shared while it may spend into the ledger. A scheduled run needs it alone. */
export function ledgerLockPath(ledgerPath: string): string {
  return `${ledgerPath}.lock`;
}

/** Takes the lock without waiting and keeps it until this process ends. False when another process holds it. */
export function takeLock(path: string, mode: LockMode): boolean {
  mkdirSync(dirname(path), { recursive: true });
  const file = openSync(path, "a");
  // flock locks the open file, which this process shares with the child, so the lock stays after the child ends.
  const done = spawnSync(
    "flock",
    ["--nonblock", mode === "alone" ? "--exclusive" : "--shared", "--conflict-exit-code", `${HELD_BY_ANOTHER}`, "3"],
    { stdio: ["ignore", "ignore", "ignore", file] },
  );
  if (done.status === 0) {
    return true;
  }
  closeSync(file);
  if (done.status === HELD_BY_ANOTHER) {
    return false;
  }
  throw new Error(`the lock at ${path} cannot be taken: flock failed`);
}

/**
 * The name a state file goes by, whatever link it was reached through: the real path of the file, or, when there is
 * none yet, the real path of its folder plus its name. The database, its -wal file, its lock and its stop file all
 * belong to this one name. Throws when the file is a link that leads nowhere.
 */
export function realStatePath(statePath: string): string {
  try {
    lstatSync(statePath);
  } catch {
    return join(realpathSync(dirname(statePath)), basename(statePath));
  }
  try {
    return realpathSync(statePath);
  } catch {
    throw new Error(`${statePath} is a link that leads nowhere`);
  }
}

/** What taking a state file came to. "refused" means the file cannot be used, "in use" that another process has it. */
export type StateClaim =
  | { kind: "taken"; path: string }
  | { kind: "refused"; why: string }
  | { kind: "in_use"; path: string };

/**
 * Takes a state file for this process until it ends. Two processes can reach one file by two names, and a lock on
 * each name would not stop them, so the lock is on the real path, and a file with a second hard link is refused.
 */
export function claimStateFile(statePath: string): StateClaim {
  let path: string;
  try {
    mkdirSync(dirname(statePath), { recursive: true });
    path = realStatePath(statePath);
    const found = statSync(path, { throwIfNoEntry: false });
    if (found && !found.isFile()) {
      return { kind: "refused", why: `${path} is not a file` };
    }
    if (found && found.nlink > 1) {
      return { kind: "refused", why: `${path} has more than one hard link, so another name could reach it` };
    }
  } catch (err) {
    return { kind: "refused", why: err instanceof Error ? err.message : String(err) };
  }
  return takeLock(`${path}.lock`, "alone") ? { kind: "taken", path } : { kind: "in_use", path };
}
