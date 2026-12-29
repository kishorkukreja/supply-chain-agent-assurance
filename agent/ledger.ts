// Every model call's cost, one JSON line each, appended and never rewritten.
import { appendFileSync, mkdirSync, readFileSync } from "node:fs";
import { dirname } from "node:path";

export type SpendLine = {
  ts: string;
  review_id: string;
  role: string;
  model: string;
  tokens_in: number;
  tokens_out: number;
  cost_inr: number;
  /** The call was sent and reported no usage, so this is the most it can have cost. */
  estimated?: true;
};

export class SpendLedger {
  readonly path: string;

  constructor(path: string) {
    this.path = path;
  }

  /** Throws when the ledger cannot be written, so that a review does not start spending. */
  ensureWritable(): void {
    mkdirSync(dirname(this.path), { recursive: true });
    appendFileSync(this.path, "");
  }

  add(line: SpendLine): void {
    appendFileSync(this.path, `${JSON.stringify(line)}\n`);
  }

  /** The cost of all reviews on the UTC day of `now`. Throws on anything it cannot read. */
  spentOn(now: Date): number {
    const day = now.toISOString().slice(0, 10);
    return this.total((line) => line.ts.startsWith(day));
  }

  /** The cost of these reviews, on any day. */
  costOf(reviewIds: ReadonlySet<string>): number {
    return this.total((line) => reviewIds.has(line.review_id));
  }

  private total(counted: (line: SpendLine) => boolean): number {
    let total = 0;
    for (const [index, text] of readFileSync(this.path, "utf-8").split("\n").entries()) {
      if (text === "") {
        continue;
      }
      let line: Partial<SpendLine> | null = null;
      try {
        line = JSON.parse(text) as Partial<SpendLine> | null;
      } catch {
        line = null;
      }
      const cost = line?.cost_inr;
      if (typeof line?.ts !== "string" || typeof cost !== "number" || !Number.isFinite(cost) || cost < 0) {
        throw new Error(`spend ledger line ${index + 1} cannot be read`);
      }
      if (counted(line as SpendLine)) {
        total += cost;
      }
    }
    return total;
  }
}
