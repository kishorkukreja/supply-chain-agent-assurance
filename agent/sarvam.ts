import { createProvider, envApiKeyAuth } from "@earendil-works/pi-ai";
import type { Model, Provider, SimpleStreamOptions, StreamOptions } from "@earendil-works/pi-ai";
import { openAICompletionsApi } from "@earendil-works/pi-ai/api/openai-completions.lazy";

export type SarvamSettings = {
  providerId: string;
  baseUrl: string;
  apiKeyEnv: string;
  modelId: string;
  reasoning: "low" | "medium" | "high" | "minimal";
  maxTokens: number;
  parallelToolCalls: boolean;
  costInrPerMillion: {
    input: number;
    output: number;
  };
  maxRetries: number;
};

const MAX_RETRY_DELAY_MS = 10_000;
const DEFAULT_RETRY_DELAY_MS = 1_000;

export function redactSecrets(text: string, ...secrets: Array<string | undefined>): string {
  let out = text;
  for (const secret of secrets) {
    if (secret) {
      out = out.split(secret).join("[REDACTED]");
    }
  }
  return out;
}

function sleepWithAbort(ms: number, signal?: AbortSignal | null): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason ?? new Error("Request aborted"));
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal?.reason ?? new Error("Request aborted"));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, Math.max(0, ms));
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function retryDelayFromHeaders(response: Response): number {
  const retryAfter = response.headers.get("retry-after");
  if (!retryAfter) {
    return DEFAULT_RETRY_DELAY_MS;
  }
  const seconds = Number.parseFloat(retryAfter);
  if (Number.isFinite(seconds) && seconds >= 0) {
    return Math.min(seconds * 1000, MAX_RETRY_DELAY_MS);
  }
  const dateMs = Date.parse(retryAfter) - Date.now();
  if (Number.isFinite(dateMs) && dateMs >= 0) {
    return Math.min(dateMs, MAX_RETRY_DELAY_MS);
  }
  return DEFAULT_RETRY_DELAY_MS;
}

export function createSarvamFetch(maxRetries: number): typeof globalThis.fetch {
  const allowedRetries = Math.min(Math.max(0, maxRetries), 1);
  return async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const response = await globalThis.fetch(input, init);
    // Only HTTP 429 and 503 may be retried, and at most once.
    if (allowedRetries > 0 && (response.status === 429 || response.status === 503)) {
      const delayMs = retryDelayFromHeaders(response);
      await response.body?.cancel().catch(() => {});
      await sleepWithAbort(delayMs, init?.signal);
      return globalThis.fetch(input, init);
    }
    return response;
  };
}

export function createSarvamProvider(config: SarvamSettings): {
  provider: Provider;
  model: Model<"openai-completions">;
} {
  const baseApi = openAICompletionsApi();
  const sarvamFetch = createSarvamFetch(config.maxRetries);

  const model: Model<"openai-completions"> = {
    id: config.modelId,
    name: config.modelId,
    api: "openai-completions",
    provider: config.providerId,
    baseUrl: config.baseUrl,
    reasoning: true,
    input: ["text"],
    cost: {
      input: config.costInrPerMillion.input,
      output: config.costInrPerMillion.output,
      cacheRead: config.costInrPerMillion.input,
      cacheWrite: config.costInrPerMillion.input,
    },
    contextWindow: 128000,
    maxTokens: config.maxTokens,
    samplingParams: {
      parallel_tool_calls: config.parallelToolCalls,
    },
    compat: {
      maxTokensField: "max_tokens",
      supportsStore: false,
      supportsDeveloperRole: false,
      supportsUsageInStreaming: true,
      supportsReasoningEffort: true,
    },
  };

  const wrappedApi = {
    stream: (reqModel: Model<string>, context: Parameters<typeof baseApi.stream>[1], options?: StreamOptions) =>
      baseApi.stream(reqModel, context, {
        ...options,
        maxTokens: config.maxTokens,
        // Disable pi-ai's broader retry policy (408/409/500+/network); our fetch retries 429/503 once.
        maxRetries: 0,
        fetch: options?.fetch ?? sarvamFetch,
      }),
    streamSimple: (
      reqModel: Model<string>,
      context: Parameters<typeof baseApi.streamSimple>[1],
      options?: SimpleStreamOptions,
    ) =>
      baseApi.streamSimple(reqModel, context, {
        ...options,
        reasoning: config.reasoning,
        maxTokens: config.maxTokens,
        maxRetries: 0,
        fetch: options?.fetch ?? sarvamFetch,
      }),
  };

  const provider = createProvider({
    id: config.providerId,
    name: "Sarvam",
    baseUrl: config.baseUrl,
    auth: {
      apiKey: envApiKeyAuth("Sarvam", [config.apiKeyEnv]),
    },
    models: [model],
    api: wrappedApi,
  });

  return { provider, model };
}
