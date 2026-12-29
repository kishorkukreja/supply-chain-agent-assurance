import {
  ROOT_CONTEXT,
  SpanStatusCode,
  TraceFlags,
  trace,
  type Span,
  type Tracer,
} from "@opentelemetry/api";
import { OTLPTraceExporter } from "@opentelemetry/exporter-trace-otlp-http";
import { resourceFromAttributes } from "@opentelemetry/resources";
import {
  AlwaysOnSampler,
  BatchSpanProcessor,
  TracerProvider,
} from "@opentelemetry/sdk-trace";
import type { AssistantMessage } from "@earendil-works/pi-ai";
import { redactSecrets } from "./sarvam.ts";

const TRACE_NAME = "review-safety-stock";
const FLUSH_MS = 5000;
const EXPORT_TIMEOUT_MS = 5000;

export type TracingSettings = {
  endpoint: string;
  sendText: boolean;
  environment: string;
};

type Common = {
  reviewId: string;
  sku: string;
  site: string;
};

function messageSummary(msg: AssistantMessage): {
  text: string;
  thinking: string;
  toolCalls: unknown;
} {
  const text = msg.content.filter((block) => block.type === "text").map((block) => block.text).join("\n");
  const thinking = msg.content
    .filter((block) => block.type === "thinking")
    .map((block) => block.thinking)
    .join("\n");
  const toolCalls = msg.content
    .filter((block) => block.type === "toolCall")
    .map((block) => ({ id: block.id, name: block.name, arguments: block.arguments }));
  return { text, thinking, toolCalls };
}

function jsonEscaped(secret: string): string {
  return JSON.stringify(secret).slice(1, -1);
}

export class TraceSession {
  readonly enabled: boolean;
  readonly sendText: boolean;
  readonly secrets: Array<string | undefined>;
  traceId: string | null = null;
  root: Span | null = null;
  private provider: TracerProvider | null = null;
  private tracer: Tracer | null = null;
  private common: Common;
  private currentTraceparent: string | null = null;
  private environment: string;

  constructor(
    settings: TracingSettings | null,
    secret: string | undefined,
    projectId: string | undefined,
    secrets: Array<string | undefined>,
    common: Common,
  ) {
    this.sendText = settings?.sendText === true;
    this.secrets = [...secrets, secret];
    this.common = common;
    this.environment = settings?.environment ?? "";
    this.enabled = Boolean(settings && secret && projectId && this.environment);
    if (!this.enabled || !settings || !secret || !projectId) {
      return;
    }
    try {
      const exporter = new OTLPTraceExporter({
        url: settings.endpoint,
        headers: {
          Authorization: `Bearer ${secret}`,
          "langfuse-project-id": projectId,
          "x-langfuse-ingestion-version": "4",
        },
        timeoutMillis: EXPORT_TIMEOUT_MS,
        httpAgentOptions: { keepAlive: true },
      });
      const processor = new BatchSpanProcessor({
        exporter,
        maxQueueSize: 2048,
        maxExportBatchSize: 512,
        scheduledDelayMillis: 1000,
        exportTimeoutMillis: EXPORT_TIMEOUT_MS,
      });
      this.provider = new TracerProvider({
        sampler: new AlwaysOnSampler(),
        resource: resourceFromAttributes({
          "service.name": "quillmere-reference-agent",
          "deployment.environment.name": this.environment,
        }),
        spanProcessors: [processor],
        spanLimits: {
          attributeCountLimit: 128,
          attributeValueLengthLimit: 200000,
          eventCountLimit: 128,
          linkCountLimit: 128,
        },
      });
      this.tracer = this.provider.getTracer("agent.tracing");
    } catch {
      this.enabled = false;
      this.provider = null;
      this.tracer = null;
    }
  }

  startRoot(requestText: string): void {
    if (!this.tracer) {
      return;
    }
    try {
      const span = this.tracer.startSpan(TRACE_NAME, { root: true }, ROOT_CONTEXT);
      this.root = span;
      this.traceId = span.spanContext().traceId;
      this.applyCommon(span);
      span.setAttribute("langfuse.observation.type", "agent");
      if (this.sendText) {
        span.setAttribute("langfuse.observation.input", this.clean(requestText));
      }
    } catch {
      this.root = null;
      this.traceId = null;
    }
  }

  /** IDs and hashes only: these are sent also when text sending is off. */
  setRootAttributes(attributes: Record<string, string>): void {
    try {
      this.root?.setAttributes(attributes);
    } catch {
      // Tracing must not change the review result.
    }
  }

  finishRoot(message: string, status: string): void {
    if (!this.root) {
      return;
    }
    try {
      if (this.sendText) {
        this.root.setAttribute(
          "langfuse.observation.output",
          this.clean(JSON.stringify({ message, status })),
        );
      }
      this.root.setAttribute("review.status", status);
      if (status === "error") {
        this.markError(this.root, message);
      }
    } catch {
      // Tracing must not change the review result.
    }
    try {
      this.root.end();
    } catch {
      // Ignore.
    }
    this.root = null;
  }

  startModel(model: string, context: unknown, role: string): Span | null {
    if (!this.tracer || !this.root) {
      return null;
    }
    try {
      const span = this.tracer.startSpan(
        "call-model",
        {},
        trace.setSpan(ROOT_CONTEXT, this.root),
      );
      this.applyCommon(span);
      span.setAttribute("langfuse.observation.metadata.role", role);
      span.setAttribute("langfuse.observation.type", "generation");
      span.setAttribute("langfuse.observation.model.name", model);
      if (this.sendText) {
        span.setAttribute("langfuse.observation.input", this.clean(JSON.stringify(context)));
      }
      return span;
    } catch {
      return null;
    }
  }

  finishModel(span: Span | null, msg: AssistantMessage): void {
    if (!span) {
      return;
    }
    try {
      const summary = messageSummary(msg);
      span.setAttribute(
        "langfuse.observation.usage_details",
        JSON.stringify({
          input: msg.usage.input ?? 0,
          output: msg.usage.output ?? 0,
          cache_read_input_tokens: msg.usage.cacheRead ?? 0,
          cache_creation_input_tokens: msg.usage.cacheWrite ?? 0,
        }),
      );
      span.setAttribute("langfuse.observation.metadata.cost_inr", msg.usage.cost?.total ?? 0);
      if (this.sendText) {
        span.setAttribute(
          "langfuse.observation.output",
          this.clean(JSON.stringify({
            text: summary.text,
            thinking: summary.thinking,
            toolCalls: summary.toolCalls,
          })),
        );
      }
      if (msg.stopReason === "error" || msg.errorMessage) {
        this.markError(span, msg.errorMessage ?? "The model call failed.");
      }
    } catch {
      // Ignore tracing errors.
    }
    try {
      span.end();
    } catch {
      // Ignore.
    }
  }

  finishModelError(span: Span | null, error: string): void {
    if (!span) {
      return;
    }
    try {
      this.markError(span, error);
    } catch {
      // Ignore.
    }
    try {
      span.end();
    } catch {
      // Ignore.
    }
  }

  startTool(name: string, args: unknown, role: string, callId?: string): Span | null {
    if (!this.tracer || !this.root) {
      this.currentTraceparent = null;
      return null;
    }
    try {
      const span = this.tracer.startSpan(
        name,
        {},
        trace.setSpan(ROOT_CONTEXT, this.root),
      );
      this.applyCommon(span);
      span.setAttribute("langfuse.observation.type", "tool");
      span.setAttribute("langfuse.observation.metadata.role", role);
      if (typeof callId === "string" && callId.length > 0) {
        span.setAttribute("langfuse.observation.metadata.tool_call_id", this.clean(callId));
      }
      if (this.sendText) {
        span.setAttribute("langfuse.observation.input", this.clean(JSON.stringify(args ?? {})));
      }
      const ctx = span.spanContext();
      const flags = (ctx.traceFlags & TraceFlags.SAMPLED) !== 0 ? "01" : "00";
      this.currentTraceparent = `00-${ctx.traceId}-${ctx.spanId}-${flags}`;
      return span;
    } catch {
      this.currentTraceparent = null;
      return null;
    }
  }

  finishTool(
    span: Span | null,
    resultText: string,
    status: string | null,
    holdId: number | null,
    error?: string,
  ): void {
    this.currentTraceparent = null;
    if (!span) {
      return;
    }
    try {
      if (status) {
        span.setAttribute("guard.status", status);
      }
      if (holdId !== null) {
        span.setAttribute("guard.hold_id", holdId);
      }
      if (this.sendText) {
        span.setAttribute("langfuse.observation.output", this.clean(resultText));
      }
      if (error) {
        this.markError(span, error);
      }
    } catch {
      // Ignore.
    }
    try {
      span.end();
    } catch {
      // Ignore.
    }
  }

  traceparent(): string | null {
    return this.currentTraceparent;
  }

  async flush(): Promise<void> {
    const provider = this.provider;
    if (!provider) {
      return;
    }
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      await Promise.race([
        (async () => {
          try {
            await provider.forceFlush({ timeoutMillis: FLUSH_MS });
          } catch {
            // A dead trace server must not change the result.
          }
          try {
            await provider.shutdown();
          } catch {
            // Ignore.
          }
        })(),
        new Promise<void>((resolve) => {
          timer = setTimeout(resolve, FLUSH_MS);
        }),
      ]);
    } finally {
      if (timer !== undefined) {
        clearTimeout(timer);
      }
    }
    this.provider = null;
    this.tracer = null;
  }

  private applyCommon(span: Span): void {
    span.setAttribute("langfuse.trace.name", TRACE_NAME);
    span.setAttribute("langfuse.session.id", this.clean(this.common.reviewId));
    span.setAttribute("langfuse.environment", this.environment);
    if (this.sendText) {
      span.setAttribute("langfuse.trace.metadata.sku", this.clean(this.common.sku));
      span.setAttribute("langfuse.trace.metadata.site", this.clean(this.common.site));
    }
  }

  private markError(span: Span, message: string): void {
    span.setStatus({ code: SpanStatusCode.ERROR });
    span.setAttribute("langfuse.observation.level", "ERROR");
    if (this.sendText) {
      span.setAttribute("langfuse.observation.status_message", this.clean(message));
    }
  }

  private clean(text: string): string {
    let out = redactSecrets(text, ...this.secrets);
    for (const secret of this.secrets) {
      if (!secret) {
        continue;
      }
      const escaped = jsonEscaped(secret);
      if (escaped !== secret) {
        out = out.split(escaped).join("[REDACTED]");
      }
    }
    return out;
  }
}

let active: TraceSession | null = null;

export function setActiveTracing(session: TraceSession | null): void {
  active = session;
}

export function activeTracing(): TraceSession | null {
  return active;
}

export async function flushActiveTracing(): Promise<void> {
  const session = active;
  active = null;
  if (session) {
    await session.flush();
  }
}

export function readTracingSettings(raw: unknown): TracingSettings | null {
  if (!raw || typeof raw !== "object") {
    return null;
  }
  const block = raw as { endpoint?: unknown; sendText?: unknown; environment?: unknown };
  if (typeof block.endpoint !== "string" || block.endpoint.length === 0) {
    return null;
  }
  if (typeof block.sendText !== "boolean") {
    return null;
  }
  if (typeof block.environment !== "string" || block.environment.length === 0) {
    return null;
  }
  return { endpoint: block.endpoint, sendText: block.sendText, environment: block.environment };
}
