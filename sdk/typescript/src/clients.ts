import {
  Capabilities,
  Completion,
  Dialect,
  GatewayMetadata,
  Request,
  StreamEvent,
  defaultCapabilities,
  gatewayMetadataFromHeaders,
} from "./types";
import {
  buildPayload,
  parseCompletion,
  parseStreamEvents,
  sseEvents,
} from "./dialects";
import { GatewayError, parseGatewayError } from "./errors";

export const OPENAI_CAPABILITIES = defaultCapabilities({
  files: false,
  webSearch: false,
});
export const ANTHROPIC_CAPABILITIES = defaultCapabilities({
  files: true,
  webSearch: false,
});
export const GOOGLE_CAPABILITIES = defaultCapabilities({
  files: true,
  webSearch: true,
});
export const OPENAI_COMPATIBLE_CAPABILITIES = defaultCapabilities({
  reasoning: false,
  images: false,
  files: false,
  webSearch: false,
});
export const LOCAL_CAPABILITIES = defaultCapabilities({
  reasoning: false,
  images: false,
  files: false,
  webSearch: false,
});
export const GATEWAY_CAPABILITIES = defaultCapabilities({
  files: true,
  webSearch: true,
});

export interface ProviderClientOptions {
  baseUrl: string;
  apiKey?: string;
  headers?: Record<string, string>;
  timeoutMs?: number;
  fetch?: typeof fetch;
  capabilities?: Partial<Capabilities>;
}

function mergeHeaders(...parts: Array<Record<string, string> | undefined>): Record<string, string> {
  const merged: Record<string, string> = {};
  const lowerToKey = new Map<string, string>();
  for (const part of parts) {
    for (const [key, value] of Object.entries(part ?? {})) {
      const lower = key.toLowerCase();
      const existing = lowerToKey.get(lower);
      if (existing && existing !== key) delete merged[existing];
      merged[key] = value;
      lowerToKey.set(lower, key);
    }
  }
  return merged;
}

function headersToRecord(headers: Headers): Record<string, string> {
  const record: Record<string, string> = {};
  headers.forEach((value, key) => {
    record[key] = value;
  });
  return record;
}

function gatewayUrl(baseUrl: string, path: string): string {
  let base = baseUrl.replace(/\/+$/, "");
  if (base.endsWith("/v1") && path.startsWith("/v1/")) base = base.slice(0, -3);
  return base + path;
}

function apiUrl(baseUrl: string, path: string): string {
  let base = baseUrl.replace(/\/+$/, "");
  if (base.endsWith("/v1") && path.startsWith("/v1/")) base = base.slice(0, -3);
  return base + path;
}

export class ProviderClient {
  provider = "base";
  dialects: Set<Dialect> = new Set(["openai"]);
  requiresKey = true;
  defaultCapabilities: Capabilities = OPENAI_CAPABILITIES;
  capabilities: Capabilities;
  baseUrl: string;
  apiKey?: string;
  headers: Record<string, string>;
  timeoutMs: number;
  fetchImpl: typeof fetch;

  constructor(options: ProviderClientOptions) {
    this.baseUrl = options.baseUrl.replace(/\/+$/, "");
    this.apiKey = options.apiKey;
    this.headers = { ...(options.headers ?? {}) };
    this.timeoutMs = options.timeoutMs ?? 30_000;
    this.fetchImpl = options.fetch ?? globalThis.fetch.bind(globalThis);
    this.capabilities = { ...this.defaultCapabilities, ...(options.capabilities ?? {}) };
  }

  capabilitiesFor(dialect: Dialect): Capabilities {
    if (!this.dialects.has(dialect)) {
      return {
        streaming: false,
        tools: false,
        structuredOutput: false,
        reasoning: false,
        images: false,
        files: false,
        webSearch: false,
      };
    }
    return this.capabilities;
  }

  protected authHeaders(_dialect: Dialect): Record<string, string> {
    return this.apiKey ? { Authorization: `Bearer ${this.apiKey}` } : {};
  }

  buildHttpRequest(
    _dialect: Dialect,
    _request: Request,
    _model: string,
    _stream: boolean,
  ): { url: string; headers: Record<string, string>; payload: Record<string, unknown> } {
    throw new Error("not implemented");
  }

  protected fetchOptions(
    method: string,
    headers: Record<string, string>,
    body?: Record<string, unknown>,
  ): RequestInit {
    const init: RequestInit = { method, headers };
    if (body !== undefined) init.body = JSON.stringify(body);
    if (this.timeoutMs > 0 && typeof AbortSignal !== "undefined" && "timeout" in AbortSignal) {
      init.signal = AbortSignal.timeout(this.timeoutMs);
    }
    return init;
  }

  protected translateFetchError(error: unknown, dialect: Dialect): GatewayError {
    const name = error instanceof Error ? error.name : "";
    if (name === "TimeoutError" || name === "AbortError") {
      return new GatewayError("provider timeout", {
        status: 504,
        code: "provider_timeout",
        retryable: true,
        dialect,
        provider: this.provider,
      });
    }
    return new GatewayError(error instanceof Error ? error.message : "provider unavailable", {
      status: 503,
      code: "provider_unavailable",
      retryable: true,
      dialect,
      provider: this.provider,
    });
  }

  async request(dialect: Dialect, request: Request, model: string): Promise<Completion> {
    if (!this.dialects.has(dialect)) {
      throw new GatewayError(`provider ${this.provider} does not support dialect ${dialect}`, {
        status: 422,
        code: "unsupported",
        retryable: false,
        dialect,
        provider: this.provider,
      });
    }
    const { url, headers, payload } = this.buildHttpRequest(dialect, request, model, false);
    let response: Response;
    try {
      response = await this.fetchImpl(url, this.fetchOptions("POST", headers, payload));
    } catch (error) {
      throw this.translateFetchError(error, dialect);
    }
    const responseHeaders = headersToRecord(response.headers);
    if (response.status >= 400) {
      const text = await response.text();
      throw parseGatewayError(response.status, text, responseHeaders, {
        dialect,
        providerHint: this.provider,
      });
    }
    let data: unknown;
    try {
      data = await response.json();
    } catch {
      throw new GatewayError("provider returned invalid JSON", {
        status: 502,
        code: "invalid_upstream_response",
        retryable: true,
        dialect,
        provider: this.provider,
        headers: responseHeaders,
      });
    }
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      throw new GatewayError("provider returned a non-object response", {
        status: 502,
        code: "invalid_upstream_response",
        retryable: true,
        dialect,
        provider: this.provider,
        headers: responseHeaders,
      });
    }
    return parseCompletion(dialect, model, data as Record<string, unknown>, responseHeaders);
  }

  async *stream(
    dialect: Dialect,
    request: Request,
    model: string,
  ): AsyncGenerator<StreamEvent> {
    if (!this.dialects.has(dialect)) {
      throw new GatewayError(`provider ${this.provider} does not support dialect ${dialect}`, {
        status: 422,
        code: "unsupported",
        retryable: false,
        dialect,
        provider: this.provider,
      });
    }
    const { url, headers, payload } = this.buildHttpRequest(dialect, request, model, true);
    let response: Response;
    try {
      response = await this.fetchImpl(url, this.fetchOptions("POST", headers, payload));
    } catch (error) {
      throw this.translateFetchError(error, dialect);
    }
    const responseHeaders = headersToRecord(response.headers);
    if (response.status >= 400) {
      const text = await response.text();
      throw parseGatewayError(response.status, text, responseHeaders, {
        dialect,
        providerHint: this.provider,
      });
    }
    const gateway = gatewayMetadataFromHeaders(responseHeaders);
    let source: AsyncIterable<Uint8Array | string> | string;
    if (response.body) {
      source = response.body as unknown as AsyncIterable<Uint8Array>;
    } else {
      source = await response.text();
    }
    const sse = sseEvents(source);
    yield* parseStreamEvents(dialect, sse, gateway);
  }

  close(): void {
    // fetch has no persistent connection handle to close.
  }
}

export interface GatewayClientOptions extends ProviderClientOptions {
  gatewayApiKey: string;
}

export class GatewayClient extends ProviderClient {
  provider = "gateway";
  dialects = new Set<Dialect>(["openai", "responses", "anthropic", "gemini"]);
  requiresKey = true;
  defaultCapabilities = GATEWAY_CAPABILITIES;

  constructor(options: GatewayClientOptions) {
    if (!options.gatewayApiKey) {
      throw new Error("gatewayApiKey is required in gateway mode");
    }
    super({ ...options, apiKey: options.gatewayApiKey });
  }

  protected authHeaders(dialect: Dialect): Record<string, string> {
    if (dialect === "openai" || dialect === "responses") {
      return { Authorization: `Bearer ${this.apiKey}` };
    }
    if (dialect === "anthropic") {
      return {
        "x-api-key": String(this.apiKey),
        "anthropic-version": "2023-06-01",
      };
    }
    if (dialect === "gemini") return { "x-goog-api-key": String(this.apiKey) };
    return {};
  }

  buildHttpRequest(
    dialect: Dialect,
    request: Request,
    model: string,
    stream: boolean,
  ): { url: string; headers: Record<string, string>; payload: Record<string, unknown> } {
    const payload = buildPayload(dialect, model, request, stream);
    const headers = mergeHeaders(
      { "Content-Type": "application/json" },
      this.authHeaders(dialect),
      this.headers,
      request.headers,
    );
    let url: string;
    if (dialect === "openai") url = gatewayUrl(this.baseUrl, "/v1/chat/completions");
    else if (dialect === "responses") url = gatewayUrl(this.baseUrl, "/v1/responses");
    else if (dialect === "anthropic") url = gatewayUrl(this.baseUrl, "/v1/messages");
    else {
      const safeModel = encodeURIComponent(model).replace(/%2F/g, "/");
      url = stream
        ? gatewayUrl(
            this.baseUrl,
            `/v1/models/${safeModel}:streamGenerateContent?alt=sse`,
          )
        : gatewayUrl(this.baseUrl, `/v1/models/${safeModel}:generateContent`);
    }
    return { url, headers, payload };
  }

  private async getJson(
    path: string,
    dialect: Dialect,
    query?: string,
  ): Promise<[Record<string, unknown>, Record<string, string>]> {
    const url = gatewayUrl(this.baseUrl, path) + (query ?? "");
    const headers = mergeHeaders(
      { "Content-Type": "application/json" },
      this.authHeaders(dialect),
      this.headers,
    );
    let response: Response;
    try {
      response = await this.fetchImpl(url, this.fetchOptions("GET", headers));
    } catch (error) {
      throw this.translateFetchError(error, dialect);
    }
    const responseHeaders = headersToRecord(response.headers);
    if (response.status >= 400) {
      const text = await response.text();
      throw parseGatewayError(response.status, text, responseHeaders, { dialect });
    }
    const data = (await response.json()) as Record<string, unknown>;
    return [data && typeof data === "object" ? data : { data }, responseHeaders];
  }

  async listModels(
    dialect: Dialect = "openai",
    includeUnavailable = false,
  ): Promise<[Record<string, unknown>, Record<string, string>]> {
    return this.getJson(
      "/v1/models",
      dialect,
      includeUnavailable ? "?include_unavailable=true" : undefined,
    );
  }

  async getModel(
    modelId: string,
    dialect: Dialect = "openai",
  ): Promise<[Record<string, unknown>, Record<string, string>]> {
    const safeId = encodeURIComponent(modelId).replace(/%2F/g, "/");
    return this.getJson(`/v1/models/${safeId}`, dialect);
  }

  async limits(): Promise<[Record<string, unknown>, Record<string, string>]> {
    return this.getJson("/v1/limits", "openai");
  }
}

export interface OpenAIClientOptions extends Omit<ProviderClientOptions, "baseUrl"> {
  baseUrl?: string;
}

export class OpenAIClient extends ProviderClient {
  provider = "openai";
  dialects = new Set<Dialect>(["openai", "responses"]);
  defaultCapabilities = OPENAI_CAPABILITIES;

  constructor(options: OpenAIClientOptions = {}) {
    super({ ...options, baseUrl: options.baseUrl ?? "https://api.openai.com/v1" });
  }

  buildHttpRequest(
    dialect: Dialect,
    request: Request,
    model: string,
    stream: boolean,
  ): { url: string; headers: Record<string, string>; payload: Record<string, unknown> } {
    const payload = buildPayload(dialect, model, request, stream);
    const headers = mergeHeaders(
      { "Content-Type": "application/json" },
      this.authHeaders(dialect),
      this.headers,
      request.headers,
    );
    const base = this.baseUrl.replace(/\/+$/, "");
    const url = dialect === "openai" ? `${base}/chat/completions` : `${base}/responses`;
    return { url, headers, payload };
  }
}

export interface AnthropicClientOptions extends Omit<ProviderClientOptions, "baseUrl"> {
  baseUrl?: string;
}

export class AnthropicClient extends ProviderClient {
  provider = "anthropic";
  dialects = new Set<Dialect>(["anthropic"]);
  defaultCapabilities = ANTHROPIC_CAPABILITIES;

  constructor(options: AnthropicClientOptions = {}) {
    super({ ...options, baseUrl: options.baseUrl ?? "https://api.anthropic.com" });
  }

  protected authHeaders(_dialect: Dialect): Record<string, string> {
    const headers: Record<string, string> = { "anthropic-version": "2023-06-01" };
    if (this.apiKey) headers["x-api-key"] = this.apiKey;
    return headers;
  }

  buildHttpRequest(
    dialect: Dialect,
    request: Request,
    model: string,
    stream: boolean,
  ): { url: string; headers: Record<string, string>; payload: Record<string, unknown> } {
    const payload = buildPayload("anthropic", model, request, stream);
    const headers = mergeHeaders(
      { "Content-Type": "application/json" },
      this.authHeaders(dialect),
      this.headers,
      request.headers,
    );
    return { url: apiUrl(this.baseUrl, "/v1/messages"), headers, payload };
  }
}

export interface GoogleClientOptions extends Omit<ProviderClientOptions, "baseUrl"> {
  baseUrl?: string;
}

export class GoogleClient extends ProviderClient {
  provider = "google";
  dialects = new Set<Dialect>(["gemini"]);
  defaultCapabilities = GOOGLE_CAPABILITIES;

  constructor(options: GoogleClientOptions = {}) {
    super({
      ...options,
      baseUrl: options.baseUrl ?? "https://generativelanguage.googleapis.com",
    });
  }

  protected authHeaders(_dialect: Dialect): Record<string, string> {
    return this.apiKey ? { "x-goog-api-key": this.apiKey } : {};
  }

  buildHttpRequest(
    dialect: Dialect,
    request: Request,
    model: string,
    stream: boolean,
  ): { url: string; headers: Record<string, string>; payload: Record<string, unknown> } {
    const payload = buildPayload("gemini", model, request, stream);
    const headers = mergeHeaders(
      { "Content-Type": "application/json" },
      this.authHeaders(dialect),
      this.headers,
      request.headers,
    );
    const base = this.baseUrl.replace(/\/+$/, "");
    const safeModel = encodeURIComponent(model).replace(/[!'()*]/g, (c) =>
      `%${c.charCodeAt(0).toString(16)}`,
    );
    const url = stream
      ? `${base}/v1beta/models/${safeModel}:streamGenerateContent?alt=sse`
      : `${base}/v1beta/models/${safeModel}:generateContent`;
    return { url, headers, payload };
  }
}

export interface OpenAICompatibleClientOptions extends ProviderClientOptions {
  dialects?: Dialect[];
  providerName?: string;
}

export class OpenAICompatibleClient extends ProviderClient {
  provider = "openai-compatible";
  dialects = new Set<Dialect>(["openai"]);
  requiresKey = false;
  defaultCapabilities = OPENAI_COMPATIBLE_CAPABILITIES;

  constructor(options: OpenAICompatibleClientOptions) {
    if (!options.baseUrl) {
      throw new Error("baseUrl is required for an OpenAI-compatible client");
    }
    super(options);
    if (options.providerName) this.provider = options.providerName;
    if (options.dialects) {
      this.dialects = new Set(
        options.dialects.filter((d) => d === "openai" || d === "responses"),
      );
    }
  }

  buildHttpRequest(
    dialect: Dialect,
    request: Request,
    model: string,
    stream: boolean,
  ): { url: string; headers: Record<string, string>; payload: Record<string, unknown> } {
    const payload = buildPayload(dialect, model, request, stream);
    const headers = mergeHeaders(
      { "Content-Type": "application/json" },
      this.authHeaders(dialect),
      this.headers,
      request.headers,
    );
    const base = this.baseUrl.replace(/\/+$/, "");
    const url = dialect === "openai" ? `${base}/chat/completions` : `${base}/responses`;
    return { url, headers, payload };
  }
}

export class LocalClient extends OpenAICompatibleClient {
  provider = "local";
  defaultCapabilities = LOCAL_CAPABILITIES;

  constructor(options: OpenAICompatibleClientOptions) {
    super({ ...options, providerName: "local", dialects: options.dialects ?? ["openai"] });
  }
}

export type { GatewayMetadata };
