// Every model call goes through here: the checks before it, its own time limit, its retries,
// its cost and its trace span.
import { calculateCost, createAssistantMessageEventStream } from "@earendil-works/pi-ai";
import type {
  AssistantMessage,
  AssistantMessageEventStream,
  Model,
  Provider,
  StreamOptions,
  Usage,
} from "@earendil-works/pi-ai";
import { pause } from "./run_control.ts";
import { redactSecrets } from "./sarvam.ts";
import type { TraceSession } from "./tracing.ts";

const RETRY_STEP_MS = 1_000;
const MAX_RETRY_AFTER_MS = 30_000;
const NO_USAGE = "The model reported no token usage, so its cost could not be counted against the limit.";

export type ModelCallHooks = {
  /** Why no call may be made, or null. `carriedInr` is what earlier attempts of this call cost. */
  before: (carriedInr: number) => Promise<string | null>;
  /** Told about every call that reported usage, also a failed one. */
  spent: (message: AssistantMessage) => Promise<void>;
  /** Told about a call that was sent and reported no usage, with the most it can have used and cost. */
  unreported: (model: string, worstCase: Usage) => Promise<void>;
  signal: AbortSignal;
  timeoutMs: number;
  retries: number;
  secrets: Array<string | undefined>;
  tracing: TraceSession | null;
  /** Which agent is calling, for the trace. */
  role: string;
};

function emptyUsage(): Usage {
  return {
    input: 0,
    output: 0,
    cacheRead: 0,
    cacheWrite: 0,
    totalTokens: 0,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
  };
}

function addUsage(a: Usage, b: Usage): Usage {
  return {
    input: a.input + b.input,
    output: a.output + b.output,
    cacheRead: a.cacheRead + b.cacheRead,
    cacheWrite: a.cacheWrite + b.cacheWrite,
    totalTokens: a.totalTokens + b.totalTokens,
    cost: {
      input: a.cost.input + b.cost.input,
      output: a.cost.output + b.cost.output,
      cacheRead: a.cost.cacheRead + b.cost.cacheRead,
      cacheWrite: a.cost.cacheWrite + b.cost.cacheWrite,
      total: a.cost.total + b.cost.total,
    },
  };
}

function reportedTokens(usage: Usage): number {
  return usage.input + usage.output + usage.cacheRead + usage.cacheWrite;
}

function failure(model: Model<string>, message: string, usage: Usage): AssistantMessage {
  return {
    role: "assistant",
    content: [],
    api: model.api,
    provider: model.provider,
    model: model.id,
    usage,
    stopReason: "error",
    errorMessage: message,
    timestamp: Date.now(),
  };
}

/** One token for every 2 characters of the request, which is high, and all the tokens the model may answer with. */
function worstCase(model: Model<string>, context: unknown, maxTokens: number | undefined): Usage {
  const usage = emptyUsage();
  usage.input = Math.ceil(JSON.stringify(context).length / 2);
  usage.output = Math.max(model.maxTokens, maxTokens ?? 0);
  usage.totalTokens = usage.input + usage.output;
  calculateCost(model, usage);
  return usage;
}

/** The wait before a retry, or null when the provider asks for longer than the agent will wait. */
function retryDelay(retryAfter: string | undefined, retry: number): number | null {
  if (retryAfter === undefined) {
    return RETRY_STEP_MS * retry;
  }
  const seconds = Number(retryAfter);
  const ms = Number.isFinite(seconds) ? seconds * 1000 : Date.parse(retryAfter) - Date.now();
  if (!Number.isFinite(ms)) {
    return RETRY_STEP_MS * retry;
  }
  return ms > MAX_RETRY_AFTER_MS ? null : Math.max(0, ms);
}

export function wrapProvider(inner: Provider, hooks: ModelCallHooks): Provider {
  const clean = (text: string) => redactSecrets(text, ...hooks.secrets);

  const redact = (message: AssistantMessage): AssistantMessage => ({
    ...message,
    content: message.content.map((block) =>
      block.type === "text" ? { ...block, text: clean(block.text) } : block
    ),
    errorMessage: message.errorMessage === undefined ? undefined : clean(message.errorMessage),
  });

  const runStream = <Options extends StreamOptions>(
    model: Model<string>,
    context: { messages: unknown; systemPrompt?: string },
    options: Options | undefined,
    invoke: (options: Options) => AssistantMessageEventStream,
  ): AssistantMessageEventStream => {
    const out = createAssistantMessageEventStream();
    let carried = emptyUsage();

    const fail = (message: AssistantMessage): void => {
      out.push({ type: "error", reason: "error", error: message });
      out.end(message);
    };

    /** One attempt. Partial output is not passed on, so that an attempt can be tried again. */
    const attempt = async () => {
      let status: number | undefined;
      let retryAfter: string | undefined;
      const timeout = AbortSignal.timeout(hooks.timeoutMs);
      const signals = [hooks.signal, timeout, ...(options?.signal ? [options.signal] : [])];
      const span = hooks.tracing?.startModel(model.id, context, hooks.role) ?? null;
      let message: AssistantMessage | undefined;
      // A call whose signal has already fired is never sent.
      const sent = !signals.some((signal) => signal.aborted);
      try {
        const stream = invoke({
          ...(options as Options),
          signal: AbortSignal.any(signals),
          onResponse: async (response: { status: number; headers: Record<string, string> }) => {
            status = response.status;
            retryAfter = response.headers["retry-after"];
          },
        });
        for await (const event of stream) {
          if (event.type === "done") {
            message = event.message;
          } else if (event.type === "error") {
            message = event.error;
          }
        }
        message ??= failure(model, "The model stream ended without a result.", emptyUsage());
      } catch (err) {
        message = failure(model, err instanceof Error ? err.message : String(err), emptyUsage());
      }
      const timedOut = timeout.aborted && !hooks.signal.aborted;
      if (timedOut && (message.stopReason === "aborted" || message.stopReason === "error")) {
        message = failure(model, `The model call timed out after ${hooks.timeoutMs} ms.`, message.usage);
      }
      message = message.stopReason === "error" || message.stopReason === "aborted" ? redact(message) : message;
      if ((message.usage.cost?.total ?? 0) === 0 && reportedTokens(message.usage) > 0) {
        calculateCost(model, message.usage);
      }
      const failed = message.stopReason === "error" || message.stopReason === "aborted";
      if (reportedTokens(message.usage) > 0) {
        await hooks.spent(message);
      } else {
        // Billed or not, nothing came back to say: it was cut off, or the answer had started.
        if (sent && (signals.some((signal) => signal.aborted) || status === 200 || !failed)) {
          await hooks.unreported(model.id, worstCase(model, context, options?.maxTokens));
        }
        if (!failed) {
          message = failure(model, NO_USAGE, message.usage);
        }
      }
      hooks.tracing?.finishModel(span, message);
      return { message, retryable: timedOut || status === 429 || status === 503, retryAfter };
    };

    (async () => {
      for (let retry = 0;; retry += 1) {
        const refused = await hooks.before(carried.cost.total);
        if (refused !== null) {
          fail(failure(model, clean(refused), carried));
          return;
        }
        const { message, retryable, retryAfter } = await attempt();
        const usage = addUsage(carried, message.usage);
        if (message.stopReason !== "error" && message.stopReason !== "aborted") {
          const done = { ...message, usage };
          out.push({ type: "done", reason: done.stopReason as "stop" | "length" | "toolUse", message: done });
          out.end(done);
          return;
        }
        const delay = retryable && retry < hooks.retries ? retryDelay(retryAfter, retry + 1) : null;
        if (delay === null || hooks.signal.aborted) {
          // A call cut off by a stop or the time limit: let before() record why the review ended.
          const ended = hooks.signal.aborted ? await hooks.before(usage.cost.total) : null;
          fail({ ...message, stopReason: "error", errorMessage: ended ?? message.errorMessage, usage });
          return;
        }
        carried = usage;
        await pause(delay, hooks.signal);
      }
    })().catch((err) => {
      const text = clean(err instanceof Error ? err.message : String(err));
      fail(failure(model, text, carried));
    });
    return out;
  };

  return {
    ...inner,
    stream: (model, context, options) => runStream(model, context, options, (o) => inner.stream(model, context, o)),
    streamSimple: (model, context, options) =>
      runStream(model, context, options, (o) => inner.streamSimple(model, context, o)),
  };
}
