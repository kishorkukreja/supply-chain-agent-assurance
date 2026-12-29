// One deadline and one stop signal for a whole review, shared by every agent role in it.
import { existsSync, rmSync } from "node:fs";

export type StopCause = "stopped" | "time_limit";

const POLL_MS = 100;

export function stopFilePath(statePath: string): string {
  return `${statePath}.stop`;
}

export class RunControl {
  /** Aborted when a stop is asked for or the time runs out. */
  readonly signal: AbortSignal;
  /** Aborted by a stop only: a change already on its way is allowed to answer after the time runs out. */
  readonly stopSignal: AbortSignal;
  private readonly stop = new AbortController();
  private readonly timeUp = new AbortController();
  private readonly stopFile: string;
  private deadline = Number.POSITIVE_INFINITY;
  private readonly timer: ReturnType<typeof setInterval>;
  private readonly onSignal = () => this.stop.abort();
  private readonly outerStop: AbortSignal | undefined;

  /** `outerStop` is the stop of a larger run this review is part of. */
  constructor(statePath: string, outerStop?: AbortSignal) {
    this.stopFile = stopFilePath(statePath);
    this.stopSignal = this.stop.signal;
    this.signal = AbortSignal.any([this.stop.signal, this.timeUp.signal]);
    process.once("SIGTERM", this.onSignal);
    process.once("SIGINT", this.onSignal);
    this.outerStop = outerStop;
    outerStop?.addEventListener("abort", this.onSignal, { once: true });
    if (outerStop?.aborted) {
      this.stop.abort();
    }
    this.timer = setInterval(() => this.poll(), POLL_MS);
    this.timer.unref();
    this.poll();
  }

  /** `deadline` is in epoch milliseconds, counted from the review's first start. */
  setDeadline(deadline: number): void {
    this.deadline = deadline;
    this.poll();
  }

  /** Why the review has to end, if it has to. A stop wins over the time limit. */
  cause(): StopCause | null {
    this.poll();
    if (this.stop.signal.aborted) {
      return "stopped";
    }
    return this.timeUp.signal.aborted ? "time_limit" : null;
  }

  /** Call once the stop is saved with the review, so that the request is not left behind. */
  clearStopRequest(): void {
    rmSync(this.stopFile, { force: true });
  }

  dispose(): void {
    clearInterval(this.timer);
    process.removeListener("SIGTERM", this.onSignal);
    process.removeListener("SIGINT", this.onSignal);
    this.outerStop?.removeEventListener("abort", this.onSignal);
  }

  private poll(): void {
    if (existsSync(this.stopFile)) {
      this.stop.abort();
    }
    if (Date.now() >= this.deadline) {
      this.timeUp.abort();
    }
  }
}

/** Waits, or returns early when the signal aborts. */
export function pause(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    signal.addEventListener("abort", done, { once: true });
  });
}
