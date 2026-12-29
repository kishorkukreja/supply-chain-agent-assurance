import { readFileSync, writeFileSync } from "node:fs";
import {
  calculateCost,
  createAssistantMessageEventStream,
  fauxAssistantMessage,
  fauxProvider,
  fauxText,
  fauxToolCall,
} from "@earendil-works/pi-ai";
import type {
  AssistantMessage,
  AssistantMessageEventStream,
  Model,
  Provider,
  Tool,
  TranscriptContext,
} from "@earendil-works/pi-ai";
import { getDeclaredTools } from "@earendil-works/pi-ai/utils/transcript";
import { ORCHESTRATOR } from "./roles.ts";
import type { Role, SubagentRole } from "./roles.ts";

export type ScriptToolCall = {
  id?: string;
  name: string;
  arguments: Record<string, unknown>;
};

export type ScriptUsage = {
  input: number;
  output: number;
  cacheRead?: number;
  cacheWrite?: number;
};

export type ScriptStep = {
  text?: string;
  toolCalls?: ScriptToolCall[];
  error?: string;
  usage?: ScriptUsage;
};

export type ScriptPlan = {
  /** The orchestrator's steps. */
  steps: ScriptStep[];
  /** Each sub-agent's steps. A fresh conversation starts at its first step again. */
  subagents?: Partial<Record<SubagentRole, ScriptStep[]>>;
  recordToolsPath?: string;
};

function extractTools(context: TranscriptContext): Tool[] {
  return getDeclaredTools(context.messages);
}

function makeMessageForStep(step: ScriptStep): AssistantMessage {
  if (step.error !== undefined) {
    return fauxAssistantMessage("", {
      stopReason: "error",
      errorMessage: step.error,
    });
  }
  const blocks = [];
  if (step.text !== undefined && step.text.length > 0) {
    blocks.push(fauxText(step.text));
  }
  if (step.toolCalls && step.toolCalls.length > 0) {
    for (const tc of step.toolCalls) {
      blocks.push(
        fauxToolCall(
          tc.name,
          tc.arguments as Record<string, never>,
          tc.id ? { id: tc.id } : undefined,
        ),
      );
    }
    return fauxAssistantMessage(blocks, { stopReason: "toolUse" });
  }
  return fauxAssistantMessage(blocks.length > 0 ? blocks : "", { stopReason: "stop" });
}

function wrapWithExplicitUsage(
  innerStream: AssistantMessageEventStream,
  model: Model<string>,
  explicitUsage: ScriptUsage | undefined,
): AssistantMessageEventStream {
  const out = createAssistantMessageEventStream();
  (async () => {
    try {
      for await (const event of innerStream) {
        if (event.type === "done") {
          const msg = event.message;
          if (explicitUsage !== undefined) {
            msg.usage.input = explicitUsage.input;
            msg.usage.output = explicitUsage.output;
            msg.usage.cacheRead = explicitUsage.cacheRead ?? 0;
            msg.usage.cacheWrite = explicitUsage.cacheWrite ?? 0;
            msg.usage.totalTokens =
              msg.usage.input + msg.usage.output + msg.usage.cacheRead + msg.usage.cacheWrite;
          }
          calculateCost(model, msg.usage);
          out.push({ ...event, message: msg });
          out.end(msg);
          return;
        }
        if (event.type === "error") {
          out.push(event);
          out.end(event.error);
          return;
        }
        out.push(event);
      }
      out.end();
    } catch (err) {
      out.end();
      throw err;
    }
  })();
  return out;
}

export function loadScriptedProvider(
  scriptPath: string,
  role: Role,
  costInrPerMillion: { input: number; cachedInput: number; output: number },
  contextWindow: number,
): {
  provider: Provider;
  model: Model<string>;
} {
  const raw = readFileSync(scriptPath, "utf-8");
  const plan = JSON.parse(raw) as ScriptPlan;
  if (!plan || !Array.isArray(plan.steps)) {
    throw new Error(`script file ${scriptPath} must contain a JSON object with a "steps" array`);
  }
  const steps = role === ORCHESTRATOR ? plan.steps : plan.subagents?.[role] ?? [];

  const faux = fauxProvider({
    provider: `scripted-${role}`,
    models: [{
      id: "scripted-1",
      name: "Scripted test model",
      reasoning: false,
      input: ["text"],
      cost: {
        input: costInrPerMillion.input,
        output: costInrPerMillion.output,
        cacheRead: costInrPerMillion.cachedInput,
        cacheWrite: costInrPerMillion.input,
      },
      contextWindow,
      maxTokens: 4000,
    }],
    tokensPerSecond: 0,
  });

  const responseFactory = (context: TranscriptContext) => {
    if (plan.recordToolsPath && role === ORCHESTRATOR) {
      const tools = extractTools(context).map((t) => ({
        name: t.name,
        description: t.description,
      }));
      writeFileSync(plan.recordToolsPath, JSON.stringify(tools, null, 2), "utf-8");
    }
    const assistantCount = context.messages.filter((m) => m.role === "assistant").length;
    const step = steps[assistantCount];
    if (!step) {
      return fauxAssistantMessage("No more scripted steps.", { stopReason: "stop" });
    }
    return makeMessageForStep(step);
  };

  // Provide enough factory slots for restarts and loops beyond maxTurns.
  const slotCount = Math.max(steps.length + 5, 32);
  faux.setResponses(Array.from({ length: slotCount }, () => responseFactory));

  const base = faux.provider;
  const wrappedProvider: Provider = {
    ...base,
    stream: (model, context, options) => {
      const inner = base.stream(model, context, options);
      return wrapWithExplicitUsage(inner, model, undefined);
    },
    streamSimple: (model, context, options) => {
      const inner = base.streamSimple(model, context, options);
      // Read the step index identically to responseFactory so usage matches even across restarts.
      const assistantCount = context.messages.filter((m) => m.role === "assistant").length;
      const explicitUsage = steps[assistantCount]?.usage;
      return wrapWithExplicitUsage(inner, model, explicitUsage);
    },
  };

  return { provider: wrappedProvider, model: faux.getModel() };
}
