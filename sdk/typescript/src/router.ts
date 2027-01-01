import * as fs from "node:fs";
import * as path from "node:path";
import {
  AnthropicClient,
  GatewayClient,
  GoogleClient,
  LocalClient,
  OpenAIClient,
  OpenAICompatibleClient,
  ProviderClient,
} from "./clients";
import {
  AllRoutesFailedError,
  AttemptFailure,
  GatewayError,
  StructuredOutputParseError,
  metadataOfError,
} from "./errors";
import {
  computeDelayMs,
  exceptionToGatewayError,
  resolveRetryPolicy,
  RetryPolicy,
  RetryPolicyOptions,
  shouldRetryError,
} from "./retry";
import {
  Capabilities,
  Completion,
  Dialect,
  LimitsResult,
  ModelsResult,
  Request,
  StreamEvent,
  StructuredResult,
  coerceRequest,
  gatewayMetadataFromHeaders,
  requiredCapabilities,
} from "./types";
import { runBatch, runToolLoop } from "./features";

export interface HookContext {
  route: string;
  provider?: string;
  model: string;
  dialect: Dialect;
  attempt: number;
  request: Request;
  stream: boolean;
}

export interface Hooks {
  beforeRequest?: (context: HookContext) => Request | void | Promise<Request | void>;
  afterResponse?: (context: HookContext, completion: Completion) => void | Promise<void>;
  onError?: (context: HookContext, error: GatewayError) => void | Promise<void>;
  afterAttempt?: (context: HookContext, error?: GatewayError) => void | Promise<void>;
}

export type ObserverLike =
  | { onEvent: (event: Record<string, unknown>) => void }
  | { write: (event: Record<string, unknown>) => void }
  | ((event: Record<string, unknown>) => void);

export class MemorySink {
  events: Array<Record<string, unknown>> = [];

  onEvent(event: Record<string, unknown>): void {
    this.events.push({ ...event });
  }
}

export class JsonlSink {
  filePath: string;

  constructor(filePath: string) {
    this.filePath = filePath;
  }

  onEvent(event: Record<string, unknown>): void {
    fs.mkdirSync(path.dirname(this.filePath), { recursive: true });
    fs.appendFileSync(this.filePath, `${JSON.stringify(event)}\n`, "utf8");
  }
}

function deliver(target: ObserverLike, event: Record<string, unknown>): void {
  try {
    if (typeof target === "function") target(event);
    else if ("onEvent" in target) target.onEvent(event);
    else if ("write" in target) target.write(event);
  } catch {
    // Observability must never break a model call.
  }
}

export interface RouteOptions {
  client: ProviderClient;
  model: string;
  name?: string;
  provider?: string;
  dialect?: Dialect;
  capabilities?: Partial<Capabilities>;
}

export class Route {
  client: ProviderClient;
  model: string;
  name: string;
  provider: string;
  dialect?: Dialect;
  capabilities?: Partial<Capabilities>;

  constructor(options: RouteOptions) {
    this.client = options.client;
    this.model = options.model;
    this.provider = options.provider ?? options.client.provider;
    this.name = options.name ?? `${this.provider}:${this.model}`;
    this.dialect = options.dialect;
    this.capabilities = options.capabilities;
  }

  capabilitiesFor(dialect: Dialect): Capabilities {
    const base = this.client.capabilitiesFor(dialect);
    if (!this.capabilities) return base;
    return { ...base, ...this.capabilities };
  }
}

export interface CoreRouterOptions {
  retryPolicy?: RetryPolicyOptions;
  observers?: ObserverLike[];
  sinks?: ObserverLike[];
  hooks?: Hooks;
  sleep?: (ms: number) => void | Promise<void>;
  random?: () => number;
  clock?: () => number;
}

export class CoreRouter {
  routes: Route[];
  retryPolicy: RetryPolicy;
  observers: ObserverLike[];
  sinks: ObserverLike[];
  hooks?: Hooks;
  sleepFn: (ms: number) => void | Promise<void>;
  randomFn?: () => number;
  clockFn: () => number;

  constructor(routes: Route[], options: CoreRouterOptions = {}) {
    this.routes = routes;
    this.retryPolicy = resolveRetryPolicy(options.retryPolicy);
    this.observers = options.observers ?? [];
    this.sinks = options.sinks ?? [];
    this.hooks = options.hooks;
    this.sleepFn =
      options.sleep ??
      ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
    this.randomFn = options.random;
    this.clockFn = options.clock ?? (() => Date.now());
  }

  private emit(
    kind: string,
    route: Route,
    dialect: Dialect,
    attempt: number,
    fields: Record<string, unknown> = {},
  ): void {
    const event: Record<string, unknown> = {
      event: kind,
      timestamp: Date.now() / 1000,
      route: route.name,
      provider: route.provider,
      model: route.model,
      dialect,
      attempt,
      ...fields,
    };
    for (const target of [...this.observers, ...this.sinks]) {
      deliver(target, event);
    }
  }

  private capabilityError(
    route: Route,
    dialect: Dialect,
    required: Array<keyof Capabilities>,
  ): GatewayError | undefined {
    const caps = route.capabilitiesFor(dialect);
    const missing: string[] = [];
    if (!route.client.dialects.has(dialect)) missing.push("dialect");
    for (const name of required) {
      if (!caps[name]) missing.push(name);
    }
    if (!missing.length) return undefined;
    return new GatewayError(`route ${route.name} does not support: ${missing.join(", ")}`, {
      status: 422,
      code: "unsupported",
      retryable: false,
      param: missing[0],
      dialect,
      provider: route.provider,
    });
  }

  private async applyBeforeHook(context: HookContext): Promise<Request> {
    if (this.hooks?.beforeRequest) {
      const updated = await this.hooks.beforeRequest(context);
      if (updated) return updated;
    }
    return context.request;
  }

  private emitRequestFailed(
    attempts: AttemptFailure[],
    dialect: Dialect,
    stream: boolean,
  ): void {
    const event = {
      event: "request_failed",
      timestamp: Date.now() / 1000,
      dialect,
      stream,
      attemptCount: attempts.length,
      attempts: attempts.map((attempt) => attempt.toJSON()),
    };
    for (const target of [...this.observers, ...this.sinks]) deliver(target, event);
  }

  async complete(
    input: Request | string | Record<string, unknown>,
    dialect: Dialect = "openai",
  ): Promise<Completion> {
    const baseRequest = coerceRequest(input);
    const attempts: AttemptFailure[] = [];
    const required = requiredCapabilities(baseRequest, false);
    const deadline = this.clockFn() + this.retryPolicy.maxElapsedMs;
    let deadlineExceeded = false;

    for (const route of this.routes) {
      const routeDialect = route.dialect ?? dialect;
      const capError = this.capabilityError(route, routeDialect, required);
      if (capError) {
        attempts.push(
          new AttemptFailure({
            route: route.name,
            provider: route.provider,
            model: route.model,
            dialect: routeDialect,
            attempt: 1,
            error: capError,
            dispatched: false,
          }),
        );
        this.emit("route_skipped", route, routeDialect, 1, {
          code: capError.code,
          status: capError.status,
          dispatched: false,
        });
        continue;
      }

      let currentRequest = baseRequest;
      for (let attempt = 1; attempt <= this.retryPolicy.maxAttempts; attempt += 1) {
        const baseContext: HookContext = {
          route: route.name,
          provider: route.provider,
          model: route.model,
          dialect: routeDialect,
          attempt,
          request: currentRequest,
          stream: false,
        };
        currentRequest = await this.applyBeforeHook(baseContext);
        const context = { ...baseContext, request: currentRequest };
        this.emit("attempt_started", route, routeDialect, attempt, { stream: false });
        const started = Date.now();
        try {
          const completion = await route.client.request(
            routeDialect,
            currentRequest,
            route.model,
          );
          const durationMs = Date.now() - started;
          this.emit("attempt_succeeded", route, routeDialect, attempt, {
            stream: false,
            durationMs,
            status: completion.status,
            usage: completion.usage,
            gateway: completion.gateway,
          });
          await this.hooks?.afterAttempt?.(context);
          await this.hooks?.afterResponse?.(context, completion);
          return completion;
        } catch (caught) {
          const error = exceptionToGatewayError(caught, {
            dialect: routeDialect,
            providerHint: route.provider,
          });
          const durationMs = Date.now() - started;
          attempts.push(
            new AttemptFailure({
              route: route.name,
              provider: route.provider,
              model: route.model,
              dialect: routeDialect,
              attempt,
              error,
              dispatched: true,
            }),
          );
          this.emit("attempt_failed", route, routeDialect, attempt, {
            stream: false,
            durationMs,
            dispatched: true,
            ...metadataOfError(error),
          });
          await this.hooks?.afterAttempt?.(context, error);
          await this.hooks?.onError?.(context, error);
          if (attempt >= this.retryPolicy.maxAttempts || !shouldRetryError(error)) {
            break;
          }
          const delayMs = computeDelayMs(attempt, this.retryPolicy, {
            retryAfterSeconds: error.retryAfterSeconds,
            random: this.randomFn?.(),
          });
          const remainingMs = deadline - this.clockFn();
          if (delayMs > remainingMs) {
            // Do not sleep past the caller's retry deadline; surface the
            // retryable error with its timing metadata untouched.
            deadlineExceeded = true;
            break;
          }
          this.emit("retry_scheduled", route, routeDialect, attempt + 1, {
            stream: false,
            delayMs,
            code: error.code,
          });
          if (delayMs > 0) await this.sleepFn(delayMs);
        }
      }
      if (deadlineExceeded) break;
    }
    this.emitRequestFailed(attempts, dialect, false);
    throw new AllRoutesFailedError(attempts);
  }

  async *stream(
    input: Request | string | Record<string, unknown>,
    dialect: Dialect = "openai",
  ): AsyncGenerator<StreamEvent> {
    const baseRequest = coerceRequest(input);
    const attempts: AttemptFailure[] = [];
    const required = requiredCapabilities(baseRequest, true);

    for (const route of this.routes) {
      const routeDialect = route.dialect ?? dialect;
      const capError = this.capabilityError(route, routeDialect, required);
      if (capError) {
        attempts.push(
          new AttemptFailure({
            route: route.name,
            provider: route.provider,
            model: route.model,
            dialect: routeDialect,
            attempt: 1,
            error: capError,
            dispatched: false,
          }),
        );
        this.emit("route_skipped", route, routeDialect, 1, {
          stream: true,
          code: capError.code,
          status: capError.status,
          dispatched: false,
        });
        continue;
      }
      const baseContext: HookContext = {
        route: route.name,
        provider: route.provider,
        model: route.model,
        dialect: routeDialect,
        attempt: 1,
        request: baseRequest,
        stream: true,
      };
      const currentRequest = await this.applyBeforeHook(baseContext);
      const context = { ...baseContext, request: currentRequest };
      this.emit("attempt_started", route, routeDialect, 1, { stream: true });
      const started = Date.now();
      const generator = route.client.stream(routeDialect, currentRequest, route.model);
      let first: StreamEvent | undefined;
      try {
        const next = await generator.next();
        if (!next.done) first = next.value;
      } catch (caught) {
        const error = exceptionToGatewayError(caught, {
          dialect: routeDialect,
          providerHint: route.provider,
        });
        const durationMs = Date.now() - started;
        attempts.push(
          new AttemptFailure({
            route: route.name,
            provider: route.provider,
            model: route.model,
            dialect: routeDialect,
            attempt: 1,
            error,
            dispatched: true,
          }),
        );
        this.emit("attempt_failed", route, routeDialect, 1, {
          stream: true,
          durationMs,
          dispatched: true,
          ...metadataOfError(error),
        });
        await this.hooks?.afterAttempt?.(context, error);
        await this.hooks?.onError?.(context, error);
        continue;
      }
      this.emit("stream_started", route, routeDialect, 1, { stream: true });
      await this.hooks?.afterAttempt?.(context);
      let emitted = false;
      try {
        if (first !== undefined) {
          emitted = true;
          yield first;
          for await (const event of generator) yield event;
        }
        this.emit("stream_completed", route, routeDialect, 1, {
          stream: true,
          durationMs: Date.now() - started,
        });
        return;
      } catch (caught) {
        const error = exceptionToGatewayError(caught, {
          dialect: routeDialect,
          providerHint: route.provider,
        });
        const durationMs = Date.now() - started;
        attempts.push(
          new AttemptFailure({
            route: route.name,
            provider: route.provider,
            model: route.model,
            dialect: routeDialect,
            attempt: 1,
            error,
            dispatched: true,
          }),
        );
        if (emitted) {
          this.emit("stream_failed", route, routeDialect, 1, {
            stream: true,
            durationMs,
            emitted: true,
            ...metadataOfError(error),
          });
          await this.hooks?.onError?.(context, error);
          throw error;
        }
        this.emit("attempt_failed", route, routeDialect, 1, {
          stream: true,
          durationMs,
          dispatched: true,
          ...metadataOfError(error),
        });
        await this.hooks?.onError?.(context, error);
      }
    }
    this.emitRequestFailed(attempts, dialect, true);
    throw new AllRoutesFailedError(attempts);
  }

  close(): void {
    for (const route of this.routes) route.client.close();
  }
}

export interface RouterOptions {
  mode?: "gateway" | "direct";
  baseUrl?: string;
  gatewayApiKey?: string;
  provider?: string;
  providerApiKey?: string;
  dialect?: Dialect;
  retryPolicy?: RetryPolicyOptions;
  capabilities?: Partial<Capabilities>;
  observers?: ObserverLike[];
  sinks?: ObserverLike[];
  hooks?: Hooks;
  headers?: Record<string, string>;
  timeoutMs?: number;
  fetch?: typeof fetch;
  sleep?: (ms: number) => void | Promise<void>;
  random?: () => number;
  clock?: () => number;
}

export class Router {
  model: string;
  mode: "gateway" | "direct";
  dialect: Dialect;
  provider?: string;
  private client: ProviderClient;
  private route: Route;
  private core: CoreRouter;

  constructor(model: string, options: RouterOptions = {}) {
    const mode = options.mode ?? "gateway";
    if (mode !== "gateway" && mode !== "direct") {
      throw new Error("mode must be 'gateway' or 'direct'");
    }
    const dialect = options.dialect ?? "openai";
    if (!["openai", "responses", "anthropic", "gemini"].includes(dialect)) {
      throw new Error(`unsupported dialect: ${dialect}`);
    }
    this.model = model;
    this.mode = mode;
    this.dialect = dialect;
    let client: ProviderClient;
    let routeModel: string;

    if (mode === "gateway") {
      if (options.providerApiKey !== undefined) {
        throw new Error(
          "providerApiKey is only accepted in direct mode; gateway mode uses gatewayApiKey",
        );
      }
      if (!options.gatewayApiKey) {
        throw new Error("gatewayApiKey is required in gateway mode");
      }
      client = new GatewayClient({
        baseUrl: options.baseUrl ?? "http://localhost:8080",
        gatewayApiKey: options.gatewayApiKey,
        headers: options.headers,
        timeoutMs: options.timeoutMs,
        fetch: options.fetch,
        capabilities: options.capabilities,
      });
      routeModel = model;
    } else {
      if (options.gatewayApiKey !== undefined) {
        throw new Error(
          "gatewayApiKey is only accepted in gateway mode; direct mode uses providerApiKey",
        );
      }
      if (!options.provider) throw new Error("provider is required in direct mode");
      const normalized = options.provider.toLowerCase().replace(/_/g, "-");
      const aliases: Record<string, string> = {
        "openai-compatible": "openai-compatible",
        "openai-compat": "openai-compatible",
        compatible: "openai-compatible",
        local: "local",
        ollama: "local",
        openai: "openai",
        anthropic: "anthropic",
        google: "google",
        gemini: "google",
      };
      const provider = aliases[normalized];
      if (!provider) throw new Error(`unsupported direct provider: ${options.provider}`);
      this.provider = provider;
      const common = {
        apiKey: options.providerApiKey,
        headers: options.headers,
        timeoutMs: options.timeoutMs,
        fetch: options.fetch,
        capabilities: options.capabilities,
      };
      if (provider === "openai") {
        if (!options.providerApiKey) {
          throw new Error("providerApiKey is required for the openai provider");
        }
        client = new OpenAIClient({
          ...common,
          baseUrl: options.baseUrl ?? "https://api.openai.com/v1",
        });
      } else if (provider === "anthropic") {
        if (!options.providerApiKey) {
          throw new Error("providerApiKey is required for the anthropic provider");
        }
        client = new AnthropicClient({
          ...common,
          baseUrl: options.baseUrl ?? "https://api.anthropic.com",
        });
      } else if (provider === "google") {
        if (!options.providerApiKey) {
          throw new Error("providerApiKey is required for the google provider");
        }
        client = new GoogleClient({
          ...common,
          baseUrl: options.baseUrl ?? "https://generativelanguage.googleapis.com",
        });
      } else if (provider === "openai-compatible") {
        if (!options.baseUrl) {
          throw new Error("baseUrl is required for the openai-compatible provider");
        }
        client = new OpenAICompatibleClient({ ...common, baseUrl: options.baseUrl });
      } else {
        if (!options.baseUrl) {
          throw new Error("baseUrl is required for the local provider");
        }
        client = new LocalClient({ ...common, baseUrl: options.baseUrl });
      }
      routeModel = Router.directModel(model, provider);
    }
    this.client = client;
    this.route = new Route({
      client,
      model: routeModel,
      name: "router",
      provider: client.provider,
      capabilities: options.capabilities,
    });
    this.core = new CoreRouter([this.route], {
      retryPolicy: options.retryPolicy,
      observers: options.observers,
      sinks: options.sinks,
      hooks: options.hooks,
      sleep: options.sleep,
      random: options.random,
      clock: options.clock,
    });
  }

  private static directModel(model: string, provider: string): string {
    const prefixes: Record<string, string[]> = {
      openai: ["openai"],
      anthropic: ["anthropic"],
      google: ["google", "gemini"],
      "openai-compatible": ["openai-compatible", "openai"],
      local: ["local"],
    };
    const parts = model.split("/");
    if (parts.length > 1) {
      const prefix = parts[0].toLowerCase();
      if ((prefixes[provider] ?? [provider]).includes(prefix)) {
        return model.slice(parts[0].length + 1);
      }
    }
    return model;
  }

  async complete(
    input: Request | string | Record<string, unknown>,
    dialect: Dialect = this.dialect,
  ): Promise<Completion> {
    try {
      return await this.core.complete(input, dialect);
    } catch (error) {
      if (error instanceof AllRoutesFailedError) {
        if (error.lastError) throw error.lastError;
      }
      throw error;
    }
  }

  chat(input: Request | string | Record<string, unknown>): Promise<Completion> {
    return this.complete(input, "openai");
  }

  responses(input: Request | string | Record<string, unknown>): Promise<Completion> {
    return this.complete(input, "responses");
  }

  messages(input: Request | string | Record<string, unknown>): Promise<Completion> {
    return this.complete(input, "anthropic");
  }

  generateContent(input: Request | string | Record<string, unknown>): Promise<Completion> {
    return this.complete(input, "gemini");
  }

  async *stream(
    input: Request | string | Record<string, unknown>,
    dialect: Dialect = this.dialect,
  ): AsyncGenerator<StreamEvent> {
    try {
      yield* this.core.stream(input, dialect);
    } catch (error) {
      if (error instanceof AllRoutesFailedError) {
        if (error.lastError) throw error.lastError;
      }
      throw error;
    }
  }

  streamChat(input: Request | string | Record<string, unknown>): AsyncGenerator<StreamEvent> {
    return this.stream(input, "openai");
  }

  streamResponses(
    input: Request | string | Record<string, unknown>,
  ): AsyncGenerator<StreamEvent> {
    return this.stream(input, "responses");
  }

  streamMessages(
    input: Request | string | Record<string, unknown>,
  ): AsyncGenerator<StreamEvent> {
    return this.stream(input, "anthropic");
  }

  streamGenerateContent(
    input: Request | string | Record<string, unknown>,
  ): AsyncGenerator<StreamEvent> {
    return this.stream(input, "gemini");
  }

  async structured<T = unknown>(
    input: Request | string | Record<string, unknown>,
    options: {
      schema?: Record<string, unknown>;
      parser?: (value: unknown) => T;
      dialect?: Dialect;
    } = {},
  ): Promise<StructuredResult<T>> {
    const request = coerceRequest(input);
    if (options.schema !== undefined) request.schema = options.schema;
    if (request.schema === undefined && request.responseFormat === undefined) {
      throw new Error("structured output requires a schema or responseFormat");
    }
    const completion = await this.complete(request, options.dialect ?? this.dialect);
    let parsed: unknown;
    try {
      parsed = JSON.parse(completion.text);
    } catch (error) {
      throw new StructuredOutputParseError(
        `structured output is not valid JSON: ${error instanceof Error ? error.message : String(error)}`,
        error,
      );
    }
    let data = parsed as T;
    if (options.parser) {
      try {
        data = options.parser(parsed);
      } catch (error) {
        throw new StructuredOutputParseError(
          `structured output failed typed parsing: ${error instanceof Error ? error.message : String(error)}`,
          error,
        );
      }
    }
    return { data, text: completion.text, response: completion };
  }

  toolLoop(
    input: Request | string | Record<string, unknown>,
    handlers: Record<string, (args: Record<string, unknown>) => unknown>,
    options: { dialect?: Dialect; maxIterations?: number } = {},
  ) {
    return runToolLoop(this, input, handlers, options);
  }

  batch(
    requests: Array<Request | string | Record<string, unknown>>,
    options: { dialect?: Dialect; concurrency?: number; raiseErrors?: boolean } = {},
  ) {
    return runBatch(this, requests, options);
  }

  async listModels(
    dialect: Dialect = this.dialect,
    includeUnavailable = false,
  ): Promise<ModelsResult> {
    if (!(this.client instanceof GatewayClient)) {
      throw new Error("model listing requires gateway mode");
    }
    const [raw, headers] = await this.client.listModels(dialect, includeUnavailable);
    const models = Array.isArray(raw.data)
      ? (raw.data as Array<Record<string, unknown>>)
      : Array.isArray(raw.models)
        ? (raw.models as Array<Record<string, unknown>>)
        : [];
    return { models, raw, headers, gateway: gatewayMetadataFromHeaders(headers) };
  }

  async getModel(
    modelId: string,
    dialect: Dialect = this.dialect,
  ): Promise<Record<string, unknown>> {
    if (!(this.client instanceof GatewayClient)) {
      throw new Error("model lookup requires gateway mode");
    }
    const [raw] = await this.client.getModel(modelId, dialect);
    return raw;
  }

  async limits(): Promise<LimitsResult> {
    if (!(this.client instanceof GatewayClient)) {
      throw new Error("limits lookup requires gateway mode");
    }
    const [raw, headers] = await this.client.limits();
    return { data: raw, raw, headers, gateway: gatewayMetadataFromHeaders(headers) };
  }

  close(): void {
    this.core.close();
  }
}
