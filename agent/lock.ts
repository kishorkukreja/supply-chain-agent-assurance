// File locks through flock(1). The kernel drops a lock when its process dies, so there is no file to clean up.
import { spawnSync } from "node:child_process";
import { closeSync, mkdirSync, openSync } from "node:fs";
import { dirname } from "node:path";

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
