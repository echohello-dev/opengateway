import { AllRoutesFailedError, GatewayError } from "./errors";

export interface RetryPolicyOptions {
  maxAttempts?: number;
  baseDelayMs?: number;
  maxDelayMs?: number;
  jitter?: number;
  maxElapsedMs?: number;
}

export interface RetryPolicy {
  maxAttempts: number;
  baseDelayMs: number;
  maxDelayMs: number;
  jitter: number;
  maxElapsedMs: number;
}

export function resolveRetryPolicy(options: RetryPolicyOptions = {}): RetryPolicy {
  const policy: RetryPolicy = {
    maxAttempts: options.maxAttempts ?? 3,
    baseDelayMs: options.baseDelayMs ?? 250,
    maxDelayMs: options.maxDelayMs ?? 8000,
    jitter: options.jitter ?? 0.25,
    maxElapsedMs: options.maxElapsedMs ?? 30000,
  };
  if (!Number.isInteger(policy.maxAttempts) || policy.maxAttempts < 1) {
    throw new Error("maxAttempts must be an integer >= 1");
  }
  if (policy.baseDelayMs < 0 || policy.maxDelayMs < 0) {
    throw new Error("delays must be >= 0");
  }
  if (policy.jitter < 0 || policy.jitter > 1) {
    throw new Error("jitter must be between 0 and 1");
  }
  if (!Number.isFinite(policy.maxElapsedMs) || policy.maxElapsedMs < 0) {
    throw new Error("maxElapsedMs must be >= 0");
  }
  return policy;
}

export function computeDelayMs(
  attempt: number,
  policy: RetryPolicy,
  options: { retryAfterSeconds?: number; random?: number } = {},
): number {
  if (options.retryAfterSeconds !== undefined) {
    return Math.max(0, options.retryAfterSeconds * 1000);
  }
  const raw = Math.min(policy.maxDelayMs, policy.baseDelayMs * 2 ** (attempt - 1));
  const sample = options.random ?? Math.random();
  const factor = 1 + policy.jitter * (sample * 2 - 1);
  return Math.max(0, Math.min(policy.maxDelayMs, raw * factor));
}

export function shouldRetryError(error: unknown): boolean {
  if (error instanceof GatewayError) return error.retryable;
  if (error instanceof AllRoutesFailedError) return error.lastError?.retryable ?? false;
  if (error instanceof Error) {
    return (
      error.name === "TimeoutError" ||
      error.name === "AbortError" ||
      error.name === "TypeError" // fetch network failures surface as TypeError
    );
  }
  return false;
}

export function exceptionToGatewayError(
  error: unknown,
  options: { dialect?: string; providerHint?: string } = {},
): GatewayError {
  if (error instanceof GatewayError) return error;
  if (error instanceof AllRoutesFailedError && error.lastError) return error.lastError;
  const message = error instanceof Error ? error.message : String(error);
  const name = error instanceof Error ? error.name : "";
  if (name === "TimeoutError" || name === "AbortError") {
    return new GatewayError(message || "request timed out", {
      status: 504,
      code: "provider_timeout",
      retryable: true,
      dialect: options.dialect,
      provider: options.providerHint,
    });
  }
  if (name === "TypeError" || name === "FetchError") {
    return new GatewayError(message || "connection error", {
      status: 503,
      code: "provider_unavailable",
      retryable: true,
      dialect: options.dialect,
      provider: options.providerHint,
    });
  }
  return new GatewayError(message || "internal error", {
    status: 500,
    code: "internal_error",
    retryable: false,
    dialect: options.dialect,
    provider: options.providerHint,
  });
}
