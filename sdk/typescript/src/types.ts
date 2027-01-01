export type Dialect = "openai" | "responses" | "anthropic" | "gemini";

export interface Usage {
  inputTokens: number;
  outputTokens: number;
  totalTokens: number;
}

export interface ToolCall {
  id: string;
  name: string;
  arguments: string;
}

export interface Message {
  role: "system" | "user" | "assistant" | "tool" | string;
  content: unknown;
  name?: string;
  toolCallId?: string;
  toolCalls?: ToolCall[];
}

export interface Tool {
  name: string;
  description?: string;
  parameters?: Record<string, unknown>;
}

export type ToolLike = Tool | Record<string, unknown>;

export interface Request {
  messages?: Message[];
  system?: string;
  maxTokens?: number;
  temperature?: number;
  topP?: number;
  tools?: ToolLike[];
  toolChoice?: unknown;
  schema?: Record<string, unknown>;
  schemaName?: string;
  responseFormat?: Record<string, unknown>;
  reasoningEffort?: string;
  extra?: Record<string, unknown>;
  headers?: Record<string, string>;
}

export interface Capabilities {
  streaming: boolean;
  tools: boolean;
  structuredOutput: boolean;
  reasoning: boolean;
  images: boolean;
  files: boolean;
  webSearch: boolean;
}

export type CapabilityOverrides = Partial<Capabilities>;

export function defaultCapabilities(overrides: Partial<Capabilities> = {}): Capabilities {
  return {
    streaming: true,
    tools: true,
    structuredOutput: true,
    reasoning: true,
    images: true,
    files: false,
    webSearch: false,
    ...overrides,
  };
}

export interface GatewayMetadata {
  requestId?: string;
  errorCode?: string;
  shouldRetry?: boolean;
  budgetRemainingUsd?: number;
  budgetLimitUsd?: number;
  budgetScope?: string;
  budgetWindow?: string;
  budgetReset?: string;
  degradation?: Record<string, unknown>;
  modelTrust?: string;
  structuredOutputFailed: boolean;
  availableProviders: string[];
  limitScope?: string;
  limitKind?: string;
}

function parseNumber(value: string | undefined): number | undefined {
  if (value === undefined) return undefined;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
}

function parseBoolean(value: string | undefined): boolean | undefined {
  if (value === undefined) return undefined;
  const lower = value.trim().toLowerCase();
  if (["true", "1", "yes"].includes(lower)) return true;
  if (["false", "0", "no"].includes(lower)) return false;
  return undefined;
}

export function gatewayMetadataFromHeaders(
  headers: Record<string, string> = {},
): GatewayMetadata {
  const h: Record<string, string> = {};
  for (const [key, value] of Object.entries(headers)) h[key.toLowerCase()] = String(value);
  let degradation: Record<string, unknown> | undefined;
  if (h["x-og-degradation"]) {
    try {
      const parsed = JSON.parse(h["x-og-degradation"]);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        degradation = parsed as Record<string, unknown>;
      }
    } catch {
      degradation = undefined;
    }
  }
  const providers = (h["x-og-available-providers"] ?? "")
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
  return {
    requestId: h["x-request-id"] || h["request-id"] || h["x-og-request-id"] || undefined,
    errorCode: h["x-og-error-code"] || undefined,
    shouldRetry: parseBoolean(h["x-should-retry"]),
    budgetRemainingUsd: parseNumber(h["x-og-budget-remaining-usd"]),
    budgetLimitUsd: parseNumber(h["x-og-budget-limit-usd"]),
    budgetScope: h["x-og-budget-scope"] || undefined,
    budgetWindow: h["x-og-budget-window"] || undefined,
    budgetReset: h["x-og-budget-reset"] || undefined,
    degradation,
    modelTrust: h["x-og-model-trust"] || undefined,
    structuredOutputFailed: h["x-og-structured-output"] === "failed",
    availableProviders: providers,
    limitScope: h["x-og-limit-scope"] || undefined,
    limitKind: h["x-og-limit-kind"] || undefined,
  };
}

export interface Completion {
  text: string;
  toolCalls: ToolCall[];
  finishReason?: string;
  usage: Usage;
  model?: string;
  responseId?: string;
  dialect: Dialect;
  raw: Record<string, unknown>;
  headers: Record<string, string>;
  gateway: GatewayMetadata;
  status: number;
  json(): unknown;
  parse<T>(parser: (value: unknown) => T): T;
}

export interface StreamEvent {
  type:
    | "text_delta"
    | "thinking_delta"
    | "tool_call_delta"
    | "usage"
    | "done"
    | "error"
    | "raw";
  text?: string;
  toolCall?: Partial<ToolCall>;
  toolIndex?: number;
  argumentsDelta?: string;
  usage?: Usage;
  finishReason?: string;
  gateway?: GatewayMetadata;
  raw?: Record<string, unknown>;
}

export interface StructuredResult<T> {
  data: T;
  text: string;
  response: Completion;
}

export interface ToolLoopResult {
  messages: Message[];
  response: Completion;
  iterations: number;
}

export interface BatchItem {
  index: number;
  response?: Completion;
  error?: Error;
  ok: boolean;
}

export interface ModelsResult {
  models: Array<Record<string, unknown>>;
  raw: Record<string, unknown>;
  headers: Record<string, string>;
  gateway: GatewayMetadata;
}

export interface LimitsResult {
  data: Record<string, unknown>;
  raw: Record<string, unknown>;
  headers: Record<string, string>;
  gateway: GatewayMetadata;
}

export function contentToText(content: unknown): string {
  if (content === null || content === undefined) return "";
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    const pieces: string[] = [];
    for (const part of content) {
      if (typeof part === "string") pieces.push(part);
      else if (part && typeof part === "object") {
        const obj = part as Record<string, unknown>;
        if (typeof obj.text === "string") pieces.push(obj.text);
        else if (typeof obj.content === "string") pieces.push(obj.content);
      }
    }
    return pieces.join("\n");
  }
  return JSON.stringify(content);
}

export function normalizeToolCall(raw: Record<string, unknown>): ToolCall {
  const fn =
    raw.function && typeof raw.function === "object"
      ? (raw.function as Record<string, unknown>)
      : raw;
  const rawArgs = fn.arguments ?? fn.input ?? {};
  return {
    id: String(raw.id ?? raw.callId ?? raw.call_id ?? ""),
    name: String(fn.name ?? raw.name ?? ""),
    arguments:
      typeof rawArgs === "string" ? rawArgs : JSON.stringify(rawArgs ?? {}),
  };
}

export function coerceRequest(input: Request | string | Record<string, unknown>): Request {
  if (typeof input === "string") {
    return { messages: [{ role: "user", content: input }] };
  }
  const raw = input as Record<string, unknown>;
  let messages: Message[];
  if (typeof raw.messages === "string") {
    messages = [{ role: "user", content: raw.messages }];
  } else if (Array.isArray(raw.messages)) {
    messages = raw.messages.map((item) => {
      if (!item || typeof item !== "object") {
        return { role: "user", content: item };
      }
      const obj = item as Record<string, unknown>;
      const message: Message = {
        role: String(obj.role ?? "user"),
        content: obj.content ?? "",
      };
      if (typeof obj.name === "string") message.name = obj.name;
      if (typeof obj.tool_call_id === "string") message.toolCallId = obj.tool_call_id;
      else if (typeof obj.toolCallId === "string") message.toolCallId = obj.toolCallId;
      if (Array.isArray(obj.tool_calls)) {
        message.toolCalls = obj.tool_calls.map((call) =>
          normalizeToolCall((call ?? {}) as Record<string, unknown>),
        );
      } else if (Array.isArray(obj.toolCalls)) {
        message.toolCalls = obj.toolCalls.map((call) =>
          typeof call === "object" && call
            ? normalizeToolCall(call as Record<string, unknown>)
            : { id: "", name: "", arguments: "{}" },
        );
      }
      return message;
    });
  } else {
    messages = [];
  }
  const known = new Set([
    "messages",
    "system",
    "maxTokens",
    "max_tokens",
    "temperature",
    "topP",
    "top_p",
    "tools",
    "toolChoice",
    "tool_choice",
    "schema",
    "schemaName",
    "schema_name",
    "responseFormat",
    "response_format",
    "reasoningEffort",
    "reasoning_effort",
    "extra",
    "headers",
  ]);
  const extra: Record<string, unknown> = {
    ...((raw.extra && typeof raw.extra === "object" ? raw.extra : {}) as Record<string, unknown>),
  };
  for (const [key, value] of Object.entries(raw)) {
    if (!known.has(key)) extra[key] = value;
  }
  const tools = Array.isArray(raw.tools) ? (raw.tools as ToolLike[]) : [];
  const result: Request = {
    messages,
    tools,
    extra,
  };
  if (typeof raw.system === "string") result.system = raw.system;
  const maxTokens = raw.maxTokens ?? raw.max_tokens;
  if (typeof maxTokens === "number") result.maxTokens = maxTokens;
  if (typeof raw.temperature === "number") result.temperature = raw.temperature;
  const topP = raw.topP ?? raw.top_p;
  if (typeof topP === "number") result.topP = topP;
  if (raw.toolChoice !== undefined) result.toolChoice = raw.toolChoice;
  else if (raw.tool_choice !== undefined) result.toolChoice = raw.tool_choice;
  if (raw.schema && typeof raw.schema === "object") {
    result.schema = raw.schema as Record<string, unknown>;
  }
  const schemaName = raw.schemaName ?? raw.schema_name;
  if (typeof schemaName === "string") result.schemaName = schemaName;
  const responseFormat = raw.responseFormat ?? raw.response_format;
  if (responseFormat && typeof responseFormat === "object") {
    result.responseFormat = responseFormat as Record<string, unknown>;
  }
  const reasoning = raw.reasoningEffort ?? raw.reasoning_effort;
  if (typeof reasoning === "string") result.reasoningEffort = reasoning;
  if (raw.headers && typeof raw.headers === "object") {
    result.headers = raw.headers as Record<string, string>;
  }
  return result;
}

export function requiredCapabilities(
  request: Request,
  stream: boolean,
): Array<keyof Capabilities> {
  const required = new Set<keyof Capabilities>();
  if (stream) required.add("streaming");
  if (request.tools && request.tools.length > 0) {
    required.add("tools");
    for (const tool of request.tools) {
      const obj = tool as Record<string, unknown>;
      const toolType = String(obj.type ?? "");
      if (
        toolType.startsWith("web_search") ||
        "googleSearch" in obj ||
        "google_search" in obj
      ) {
        required.add("webSearch");
      }
    }
  }
  if (request.schema !== undefined) required.add("structuredOutput");
  if (request.responseFormat !== undefined && request.responseFormat.type !== "text") {
    required.add("structuredOutput");
  }
  if (request.reasoningEffort !== undefined) required.add("reasoning");
  if (request.extra) {
    for (const key of ["reasoning", "thinking", "reasoning_effort"]) {
      if (key in request.extra) required.add("reasoning");
    }
  }
  for (const message of request.messages ?? []) {
    const content = message.content;
    if (Array.isArray(content)) {
      for (const part of content) {
        if (!part || typeof part !== "object") continue;
        const partType = (part as Record<string, unknown>).type;
        if (partType === "image" || partType === "image_url" || partType === "input_image") {
          required.add("images");
        }
        if (partType === "file" || partType === "input_file") required.add("files");
      }
    }
  }
  return [...required];
}
