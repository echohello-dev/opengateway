import { GatewayMetadata } from "./types";

export const ERROR_SPECS: Record<string, { status: number; retryable: boolean }> = {
  invalid_request: { status: 400, retryable: false },
  invalid_json: { status: 400, retryable: false },
  invalid_strategy: { status: 400, retryable: false },
  invalid_api_key: { status: 401, retryable: false },
  budget_exceeded: { status: 402, retryable: false },
  permission_denied: { status: 403, retryable: false },
  key_disabled: { status: 403, retryable: false },
  key_expired: { status: 403, retryable: false },
  session_required: { status: 403, retryable: false },
  price_unavailable: { status: 403, retryable: false },
  model_not_found: { status: 404, retryable: false },
  not_found: { status: 404, retryable: false },
  method_not_allowed: { status: 405, retryable: false },
  review_required: { status: 409, retryable: false },
  setting_pinned: { status: 409, retryable: false },
  unsupported: { status: 422, retryable: false },
  provider_not_served: { status: 422, retryable: false },
  rate_limited: { status: 429, retryable: true },
  internal_error: { status: 500, retryable: true },
  upstream_error: { status: 502, retryable: true },
  invalid_upstream_response: { status: 502, retryable: true },
  structured_output_failed: { status: 502, retryable: false },
  provider_unavailable: { status: 503, retryable: true },
  limits_unavailable: { status: 503, retryable: true },
  continuation_unavailable: { status: 503, retryable: true },
  provider_not_configured: { status: 503, retryable: false },
  provider_adapter_missing: { status: 503, retryable: false },
  provider_timeout: { status: 504, retryable: true },
};

const CODE_FOR_STATUS: Record<number, string> = {
  400: "invalid_request",
  401: "invalid_api_key",
  402: "budget_exceeded",
  403: "permission_denied",
  404: "not_found",
  405: "method_not_allowed",
  409: "review_required",
  422: "unsupported",
  429: "rate_limited",
  500: "internal_error",
  502: "upstream_error",
  503: "provider_unavailable",
  504: "provider_timeout",
};

export function codeForStatus(status: number): string {
  if (CODE_FOR_STATUS[status]) return CODE_FOR_STATUS[status];
  return status >= 400 && status < 500 ? "invalid_request" : "internal_error";
}

export function retryableStatus(status: number): boolean {
  return [408, 425, 429, 500, 502, 503, 504].includes(status);
}

export interface GatewayErrorOptions {
  status?: number;
  code?: string;
  type?: string;
  param?: string;
  requestId?: string;
  retryable?: boolean;
  retryAfterSeconds?: number;
  providerDetails?: Record<string, unknown>;
  limit?: Record<string, unknown>;
  headers?: Record<string, string>;
  body?: unknown;
  dialect?: string;
  provider?: string;
}

export class GatewayError extends Error {
  status: number;
  code: string;
  type?: string;
  param?: string;
  requestId?: string;
  retryable: boolean;
  retryAfterSeconds?: number;
  provider?: string;
  providerDetails: Record<string, unknown>;
  limit?: Record<string, unknown>;
  headers: Record<string, string>;
  body?: unknown;
  dialect?: string;

  constructor(message: string, options: GatewayErrorOptions = {}) {
    super(message);
    this.name = "GatewayError";
    this.status = options.status ?? 500;
    this.code = options.code ?? codeForStatus(this.status);
    const spec = ERROR_SPECS[this.code];
    this.type = options.type;
    this.param = options.param;
    this.requestId = options.requestId;
    this.retryable =
      options.retryable ??
      (spec ? spec.retryable : retryableStatus(this.status));
    this.retryAfterSeconds = options.retryAfterSeconds;
    this.provider = options.provider;
    this.providerDetails = { ...(options.providerDetails ?? {}) };
    this.limit = options.limit;
    this.headers = { ...(options.headers ?? {}) };
    this.body = options.body;
    this.dialect = options.dialect;
  }

  toJSON(): Record<string, unknown> {
    return {
      message: this.message,
      status: this.status,
      code: this.code,
      type: this.type,
      param: this.param,
      requestId: this.requestId,
      retryable: this.retryable,
      retryAfterSeconds: this.retryAfterSeconds,
      provider: this.provider,
      providerDetails: this.providerDetails,
      limit: this.limit,
    };
  }
}

export class StructuredOutputParseError extends GatewayError {
  cause?: unknown;
  constructor(message: string, cause?: unknown) {
    super(message, {
      status: 502,
      code: "structured_output_failed",
      retryable: false,
    });
    this.name = "StructuredOutputParseError";
    this.cause = cause;
  }
}

export class AttemptFailure {
  route: string;
  provider?: string;
  model: string;
  dialect: string;
  attempt: number;
  error: GatewayError;
  dispatched: boolean;

  constructor(init: {
    route: string;
    provider?: string;
    model: string;
    dialect: string;
    attempt: number;
    error: GatewayError;
    dispatched: boolean;
  }) {
    this.route = init.route;
    this.provider = init.provider;
    this.model = init.model;
    this.dialect = init.dialect;
    this.attempt = init.attempt;
    this.error = init.error;
    this.dispatched = init.dispatched;
  }

  get code(): string {
    return this.error.code;
  }
  get status(): number {
    return this.error.status;
  }
  get retryable(): boolean {
    return this.error.retryable;
  }
  get param(): string | undefined {
    return this.error.param;
  }

  toJSON(): Record<string, unknown> {
    return {
      route: this.route,
      provider: this.provider,
      model: this.model,
      dialect: this.dialect,
      attempt: this.attempt,
      code: this.error.code,
      status: this.error.status,
      retryable: this.error.retryable,
      dispatched: this.dispatched,
      requestId: this.error.requestId,
    };
  }
}

export class AllRoutesFailedError extends Error {
  attempts: AttemptFailure[];
  lastError?: GatewayError;

  constructor(attempts: AttemptFailure[]) {
    const summary = attempts.map((a) => `${a.route}:${a.code}`).join(", ") || "no routes";
    super(`all routes failed (${summary})`);
    this.name = "AllRoutesFailedError";
    this.attempts = attempts;
    this.lastError = attempts.length > 0 ? attempts[attempts.length - 1].error : undefined;
  }
}

export function parseRetryAfter(headers: Record<string, string>): number | undefined {
  const h: Record<string, string> = {};
  for (const [key, value] of Object.entries(headers)) h[key.toLowerCase()] = String(value);
  if (h["retry-after-ms"] !== undefined) {
    const ms = Number(h["retry-after-ms"]);
    if (Number.isFinite(ms)) return Math.max(0, ms / 1000);
  }
  if (h["retry-after"] !== undefined) {
    const seconds = Number(h["retry-after"]);
    if (Number.isFinite(seconds)) return Math.max(0, seconds);
  }
  return undefined;
}

const NON_GATEWAY_TYPES = new Set([
  "invalid_request_error",
  "authentication_error",
  "permission_error",
  "not_found_error",
  "rate_limit_error",
  "upstream_error",
  "api_error",
  "overloaded_error",
  "billing_error",
  "insufficient_quota",
  "configuration_error",
  "internal_error",
]);

export function parseErrorBody(body: unknown): {
  message: string;
  code?: string;
  type?: string;
  param?: string;
  providerDetails: Record<string, unknown>;
  limit?: Record<string, unknown>;
} {
  let raw = body;
  if (typeof raw === "string") {
    const text = raw;
    try {
      raw = text.trim() ? JSON.parse(text) : {};
    } catch {
      return { message: text.trim() || "request failed", providerDetails: {} };
    }
  }
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return { message: "request failed", providerDetails: {} };
  }
  const root = raw as Record<string, unknown>;
  let envelope = root.error;
  if (!envelope || typeof envelope !== "object" || Array.isArray(envelope)) {
    envelope = root.message ? root : {};
  }
  const env = envelope as Record<string, unknown>;
  const message = String(env.message ?? root.message ?? env.status ?? "request failed");
  const typeValue = env.type ?? env.status;
  const type = typeof typeValue === "string" ? typeValue : undefined;
  const param = typeof env.param === "string" ? env.param : undefined;
  let code: string | undefined;
  if (typeof env.code === "string") {
    if (ERROR_SPECS[env.code]) code = env.code;
    else if (env.code && !NON_GATEWAY_TYPES.has(env.code)) code = env.code;
  }
  const details: Record<string, unknown> = {};
  const geminiDetails = env.details;
  if (Array.isArray(geminiDetails)) {
    details.details = geminiDetails;
    for (const item of geminiDetails) {
      if (item && typeof item === "object") {
        const reason = (item as Record<string, unknown>).reason;
        if (typeof reason === "string" && (ERROR_SPECS[reason] || !code)) {
          code = reason;
          break;
        }
      }
    }
  } else if (geminiDetails !== undefined) {
    details.details = geminiDetails;
  }
  for (const key of [
    "provider",
    "upstream",
    "upstream_provider",
    "provider_code",
    "provider_error",
    "limit",
  ]) {
    if (key in env) details[key] = env[key];
  }
  if (details.limit === undefined && root.limit && typeof root.limit === "object") {
    details.limit = root.limit;
  }
  const limit =
    details.limit && typeof details.limit === "object"
      ? (details.limit as Record<string, unknown>)
      : undefined;
  if (typeof root.request_id === "string") details.request_id = root.request_id;
  return { message, code, type, param, providerDetails: details, limit };
}

export function parseGatewayError(
  status: number,
  body: unknown,
  headers: Record<string, string> = {},
  options: { dialect?: string; providerHint?: string } = {},
): GatewayError {
  const h: Record<string, string> = {};
  for (const [key, value] of Object.entries(headers)) h[key.toLowerCase()] = String(value);
  const parsed = parseErrorBody(body);
  const headerCode = h["x-og-error-code"];
  const code = headerCode && ERROR_SPECS[headerCode] ? headerCode : (parsed.code ?? codeForStatus(status));
  const details = { ...parsed.providerDetails };
  if (options.providerHint) details.provider_hint ??= options.providerHint;
  if (h["x-og-available-providers"]) {
    details.available_providers = h["x-og-available-providers"]
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);
  }
  if (h["x-og-model-trust"]) details.model_trust ??= h["x-og-model-trust"];
  if (h["x-og-degradation"]) {
    try {
      details.degradation ??= JSON.parse(h["x-og-degradation"]);
    } catch {
      // ignore malformed metadata header
    }
  }
  let retryable: boolean | undefined;
  if (h["x-should-retry"] === "true") retryable = true;
  else if (h["x-should-retry"] === "false") retryable = false;
  const retryAfterSeconds = parseRetryAfter(h);
  const requestId =
    h["x-request-id"] ||
    h["request-id"] ||
    h["x-og-request-id"] ||
    (typeof details.request_id === "string" ? details.request_id : undefined);
  const provider =
    typeof details.provider === "string" ? details.provider : options.providerHint;
  return new GatewayError(parsed.message, {
    status,
    code,
    type: parsed.type,
    param: parsed.param,
    requestId,
    retryable,
    retryAfterSeconds,
    providerDetails: details,
    limit: parsed.limit,
    headers: h,
    body,
    dialect: options.dialect,
    provider,
  });
}

export function errorFromPayload(
  payload: Record<string, unknown>,
  dialect?: string,
): GatewayError {
  const parsed = parseErrorBody(payload);
  const status = parsed.code && ERROR_SPECS[parsed.code] ? ERROR_SPECS[parsed.code].status : 502;
  return parseGatewayError(status, payload, {}, { dialect });
}

export function metadataOfError(error: GatewayError): Record<string, unknown> {
  return {
    code: error.code,
    status: error.status,
    retryable: error.retryable,
    retryAfterS: error.retryAfterSeconds,
    param: error.param,
    requestId: error.requestId,
    provider: error.provider,
  };
}

export type { GatewayMetadata };
