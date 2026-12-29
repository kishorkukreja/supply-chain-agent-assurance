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
    cachedInput: number;
    output: number;
  };
  contextWindow: number;
};

export function redactSecrets(text: string, ...secrets: Array<string | undefined>): string {
  let out = text;
  for (const secret of secrets) {
    if (secret) {
      out = out.split(secret).join("[REDACTED]");
    }
  }
  return out;
}

export function createSarvamProvider(config: SarvamSettings): {
  provider: Provider;
  model: Model<"openai-completions">;
} {
  const baseApi = openAICompletionsApi();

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
      cacheRead: config.costInrPerMillion.cachedInput,
      cacheWrite: config.costInrPerMillion.input,
    },
    contextWindow: config.contextWindow,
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
        // Disable pi-ai's broader retry policy (408/409/500+/network); model_calls.ts retries.
        maxRetries: 0,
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
