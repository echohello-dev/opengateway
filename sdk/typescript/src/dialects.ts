import {
  Completion,
  GatewayMetadata,
  Message,
  StreamEvent,
  Tool,
  ToolCall,
  Usage,
  contentToText,
  gatewayMetadataFromHeaders,
} from "./types";
import { errorFromPayload, parseGatewayError } from "./errors";

const DEFAULT_ANTHROPIC_MAX_TOKENS = 1024;

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function parseArguments(value: unknown): Record<string, unknown> {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  if (typeof value === "string") {
    try {
      const parsed = JSON.parse(value.trim() ? value : "{}");
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as Record<string, unknown>;
      }
      return { value: parsed };
    } catch {
      return { _raw: value };
    }
  }
  return {};
}

function argsString(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value ?? {});
}

function structuredFormat(request: {
  schema?: Record<string, unknown>;
  responseFormat?: Record<string, unknown>;
}): { kind?: string; schema?: Record<string, unknown> } {
  if (request.schema) return { kind: "json_schema", schema: request.schema };
  const rf = request.responseFormat;
  if (!rf) return {};
  const fmtType = rf.type;
  if (fmtType === undefined || fmtType === "object") {
    return { kind: "json_schema", schema: rf };
  }
  if (fmtType === "text") return {};
  if (fmtType === "json_object") return { kind: "json_object" };
  if (fmtType === "json_schema") {
    const nested = asRecord(rf.json_schema);
    const schema =
      (nested.schema && typeof nested.schema === "object"
        ? (nested.schema as Record<string, unknown>)
        : undefined) ??
      (rf.schema && typeof rf.schema === "object"
        ? (rf.schema as Record<string, unknown>)
        : undefined);
    return { kind: "json_schema", schema };
  }
  if (fmtType === "grammar") return { kind: "grammar" };
  throw new Error(`unsupported responseFormat type: ${String(fmtType)}`);
}

function schemaName(request: {
  schemaName?: string;
  responseFormat?: Record<string, unknown>;
}): string {
  if (request.schemaName) return request.schemaName;
  const rf = request.responseFormat;
  if (rf) {
    const nested = asRecord(rf.json_schema);
    if (typeof nested.name === "string") return nested.name;
    if (typeof rf.name === "string") return rf.name;
  }
  return "response";
}

function systemText(request: { system?: string; messages?: Message[] }): string {
  const pieces: string[] = [];
  if (request.system) pieces.push(request.system);
  for (const message of request.messages ?? []) {
    if (message.role === "system") pieces.push(contentToText(message.content));
  }
  return pieces.filter(Boolean).join("\n\n");
}

function nonSystemMessages(request: { messages?: Message[] }): Message[] {
  return (request.messages ?? []).filter((message) => message.role !== "system");
}

function isWebSearch(tool: unknown): boolean {
  const obj = asRecord(tool);
  const toolType = String(obj.type ?? "");
  return (
    toolType.startsWith("web_search") ||
    "googleSearch" in obj ||
    "google_search" in obj
  );
}

function isTool(tool: unknown): tool is Tool {
  const obj = asRecord(tool);
  return (
    typeof obj.name === "string" &&
    !("type" in obj) &&
    !("input_schema" in obj) &&
    !("function" in obj)
  );
}

function toolParams(tool: Record<string, unknown>): Record<string, unknown> {
  return asRecord(tool.parameters ?? tool.input_schema ?? { type: "object", properties: {} });
}

function chatToolChoice(choice: unknown): unknown {
  if (typeof choice === "string") return choice;
  const obj = asRecord(choice);
  const name =
    typeof obj.name === "string"
      ? obj.name
      : typeof asRecord(obj.function).name === "string"
        ? (asRecord(obj.function).name as string)
        : undefined;
  if (name) return { type: "function", function: { name } };
  return choice;
}

function responsesToolChoice(choice: unknown): unknown {
  if (typeof choice === "string") return choice;
  const obj = asRecord(choice);
  const name =
    typeof obj.name === "string"
      ? obj.name
      : typeof asRecord(obj.function).name === "string"
        ? (asRecord(obj.function).name as string)
        : undefined;
  if (name) return { type: "function", name };
  return choice;
}

function anthropicToolChoice(choice: unknown): unknown {
  if (typeof choice === "string") {
    return (
      {
        auto: { type: "auto" },
        required: { type: "any" },
        any: { type: "any" },
        none: { type: "none" },
      } as Record<string, unknown>
    )[choice] ?? choice;
  }
  const obj = asRecord(choice);
  const name =
    typeof obj.name === "string"
      ? obj.name
      : typeof asRecord(obj.function).name === "string"
        ? (asRecord(obj.function).name as string)
        : undefined;
  if (name) return { type: "tool", name };
  return choice;
}

function geminiToolConfig(choice: unknown): Record<string, unknown> | undefined {
  if (typeof choice === "string") {
    const mode = ({ auto: "AUTO", required: "ANY", any: "ANY", none: "NONE" } as Record<
      string,
      string
    >)[choice];
    return mode ? { functionCallingConfig: { mode } } : undefined;
  }
  const obj = asRecord(choice);
  const name =
    typeof obj.name === "string"
      ? obj.name
      : typeof asRecord(obj.function).name === "string"
        ? (asRecord(obj.function).name as string)
        : undefined;
  if (name) {
    return { functionCallingConfig: { mode: "ANY", allowedFunctionNames: [name] } };
  }
  return undefined;
}

function chatResponseFormat(request: {
  schema?: Record<string, unknown>;
  responseFormat?: Record<string, unknown>;
  schemaName?: string;
}): Record<string, unknown> | undefined {
  const { kind, schema } = structuredFormat(request);
  if (!kind) return undefined;
  if (kind === "json_schema") {
    if (!schema) throw new Error("json_schema structured output requires a schema");
    return { type: "json_schema", json_schema: { name: schemaName(request), schema } };
  }
  if (kind === "grammar") {
    const rf = request.responseFormat ?? {};
    return { type: "grammar", grammar: rf.grammar ?? rf };
  }
  return { type: kind };
}

function openaiChatPayload(
  model: string,
  request: {
    system?: string;
    messages?: Message[];
    maxTokens?: number;
    temperature?: number;
    topP?: number;
    tools?: unknown[];
    toolChoice?: unknown;
    reasoningEffort?: string;
    schema?: Record<string, unknown>;
    responseFormat?: Record<string, unknown>;
    schemaName?: string;
    extra?: Record<string, unknown>;
  },
  stream: boolean,
): Record<string, unknown> {
  const messages: Array<Record<string, unknown>> = [];
  if (request.system) messages.push({ role: "system", content: request.system });
  for (const message of request.messages ?? []) {
    if (message.role === "system") {
      messages.push({ role: "system", content: contentToText(message.content) });
    } else if (message.role === "tool") {
      messages.push({
        role: "tool",
        tool_call_id: message.toolCallId ?? message.name ?? "",
        content: contentToText(message.content),
      });
    } else if (message.role === "assistant" && message.toolCalls && message.toolCalls.length) {
      messages.push({
        role: "assistant",
        content: contentToText(message.content) || null,
        tool_calls: message.toolCalls.map((call) => ({
          id: call.id,
          type: "function",
          function: { name: call.name, arguments: call.arguments || "{}" },
        })),
      });
    } else {
      const entry: Record<string, unknown> = {
        role: message.role,
        content: message.content,
      };
      if (message.name) entry.name = message.name;
      messages.push(entry);
    }
  }
  const payload: Record<string, unknown> = {
    ...(request.extra ?? {}),
    model,
    messages,
  };
  if (request.maxTokens !== undefined) payload.max_tokens = request.maxTokens;
  if (request.temperature !== undefined) payload.temperature = request.temperature;
  if (request.topP !== undefined) payload.top_p = request.topP;
  if (request.reasoningEffort !== undefined) payload.reasoning_effort = request.reasoningEffort;
  if (request.tools && request.tools.length) {
    payload.tools = request.tools.map((tool) => {
      if (isWebSearch(tool)) return { type: "web_search" };
      if (isTool(tool)) {
        return {
          type: "function",
          function: {
            name: tool.name,
            description: tool.description ?? "",
            parameters: tool.parameters ?? { type: "object", properties: {} },
          },
        };
      }
      const obj = asRecord(tool);
      if ("function" in obj || obj.type === "web_search" || obj.type === "web_search_preview") {
        return tool;
      }
      return {
        type: "function",
        function: {
          name: obj.name ?? "",
          description: obj.description ?? "",
          parameters: toolParams(obj),
        },
      };
    });
  }
  if (request.toolChoice !== undefined) payload.tool_choice = chatToolChoice(request.toolChoice);
  const rf = chatResponseFormat(request);
  if (rf) payload.response_format = rf;
  payload.stream = stream;
  return payload;
}

function responsesPayload(
  model: string,
  request: Parameters<typeof openaiChatPayload>[1],
  stream: boolean,
): Record<string, unknown> {
  const instructions = systemText(request);
  const items: Array<Record<string, unknown>> = [];
  for (const message of nonSystemMessages(request)) {
    if (message.role === "tool") {
      items.push({
        type: "function_call_output",
        call_id: message.toolCallId ?? message.name ?? "",
        output: contentToText(message.content),
      });
    } else if (message.role === "assistant") {
      const text = contentToText(message.content);
      if (text) items.push({ role: "assistant", content: text });
      for (const call of message.toolCalls ?? []) {
        items.push({
          type: "function_call",
          call_id: call.id,
          name: call.name,
          arguments: call.arguments || "{}",
        });
      }
    } else {
      const item: Record<string, unknown> = { role: message.role, content: message.content };
      if (message.name) item.name = message.name;
      items.push(item);
    }
  }
  const payload: Record<string, unknown> = {
    ...(request.extra ?? {}),
    model,
    input: items,
  };
  if (instructions) payload.instructions = instructions;
  if (request.maxTokens !== undefined) payload.max_output_tokens = request.maxTokens;
  if (request.temperature !== undefined) payload.temperature = request.temperature;
  if (request.topP !== undefined) payload.top_p = request.topP;
  if (request.reasoningEffort !== undefined) {
    payload.reasoning = { effort: request.reasoningEffort };
  }
  if (request.tools && request.tools.length) {
    payload.tools = request.tools.map((tool) => {
      if (isWebSearch(tool)) return { type: "web_search" };
      if (isTool(tool)) {
        return {
          type: "function",
          name: tool.name,
          description: tool.description ?? "",
          parameters: tool.parameters ?? { type: "object", properties: {} },
        };
      }
      const obj = asRecord(tool);
      if (obj.type === "web_search" || obj.type === "web_search_preview" || "function" in obj) {
        return tool;
      }
      return {
        type: "function",
        name: obj.name ?? "",
        description: obj.description ?? "",
        parameters: toolParams(obj),
      };
    });
  }
  if (request.toolChoice !== undefined) {
    payload.tool_choice = responsesToolChoice(request.toolChoice);
  }
  const { kind, schema } = structuredFormat(request);
  if (kind === "json_object") {
    payload.text = { format: { type: "json_object" } };
  } else if (kind === "json_schema") {
    if (!schema) throw new Error("json_schema structured output requires a schema");
    payload.text = {
      format: { type: "json_schema", name: schemaName(request), schema },
    };
  } else if (kind === "grammar") {
    const rf = request.responseFormat ?? {};
    payload.text = { format: { type: "grammar", grammar: rf.grammar ?? rf } };
  }
  payload.stream = stream;
  return payload;
}

function anthropicPayload(
  model: string,
  request: Parameters<typeof openaiChatPayload>[1],
  stream: boolean,
): Record<string, unknown> {
  const messages: Array<Record<string, unknown>> = [];
  for (const message of nonSystemMessages(request)) {
    if (message.role === "tool") {
      const block = {
        type: "tool_result",
        tool_use_id: message.toolCallId ?? message.name ?? "",
        content: contentToText(message.content),
      };
      const last = messages[messages.length - 1];
      if (last && last.role === "user" && Array.isArray(last.content)) {
        (last.content as unknown[]).push(block);
      } else {
        messages.push({ role: "user", content: [block] });
      }
    } else if (message.role === "assistant") {
      if (message.toolCalls && message.toolCalls.length) {
        const blocks: Array<Record<string, unknown>> = [];
        const text = contentToText(message.content);
        if (text) blocks.push({ type: "text", text });
        for (const call of message.toolCalls) {
          blocks.push({
            type: "tool_use",
            id: call.id,
            name: call.name,
            input: parseArguments(call.arguments),
          });
        }
        messages.push({ role: "assistant", content: blocks });
      } else {
        messages.push({ role: "assistant", content: contentToText(message.content) });
      }
    } else if (message.role === "user") {
      messages.push({ role: "user", content: message.content });
    } else {
      throw new Error(`unsupported Anthropic message role: ${message.role}`);
    }
  }
  const payload: Record<string, unknown> = {
    ...(request.extra ?? {}),
    model,
    messages,
  };
  const system = systemText(request);
  if (system) payload.system = system;
  payload.max_tokens = request.maxTokens ?? DEFAULT_ANTHROPIC_MAX_TOKENS;
  if (request.temperature !== undefined) payload.temperature = request.temperature;
  if (request.topP !== undefined) payload.top_p = request.topP;
  if (request.tools && request.tools.length) {
    payload.tools = request.tools.map((tool) => {
      if (isWebSearch(tool)) return { type: "web_search" };
      if (isTool(tool)) {
        return {
          name: tool.name,
          description: tool.description ?? "",
          input_schema: tool.parameters ?? { type: "object", properties: {} },
        };
      }
      const obj = asRecord(tool);
      if ("input_schema" in obj || (obj.type === "custom" && typeof obj.name === "string")) {
        return {
          name: obj.name ?? "",
          description: obj.description ?? "",
          input_schema: toolParams(obj),
        };
      }
      if (obj.type === "web_search" || obj.type === "web_search_20250305") return tool;
      return {
        name: obj.name ?? "",
        description: obj.description ?? "",
        input_schema: toolParams(obj),
      };
    });
  }
  if (request.toolChoice !== undefined) {
    payload.tool_choice = anthropicToolChoice(request.toolChoice);
  }
  const { kind, schema } = structuredFormat(request);
  const outputConfig = { ...asRecord(payload.output_config) };
  if (kind === "json_object") outputConfig.format = { type: "json_object" };
  else if (kind === "json_schema") {
    if (!schema) throw new Error("json_schema structured output requires a schema");
    outputConfig.format = {
      type: "json_schema",
      schema,
      name: schemaName(request),
    };
  } else if (kind === "grammar") {
    const rf = request.responseFormat ?? {};
    outputConfig.format = { type: "grammar", grammar: rf.grammar ?? rf };
  }
  if (request.reasoningEffort !== undefined) {
    outputConfig.effort = request.reasoningEffort;
  }
  if (Object.keys(outputConfig).length) payload.output_config = outputConfig;
  payload.stream = stream;
  return payload;
}

function geminiPayload(
  model: string,
  request: Parameters<typeof openaiChatPayload>[1],
): Record<string, unknown> {
  const contents: Array<Record<string, unknown>> = [];
  const callNames: Record<string, string> = {};
  for (const message of nonSystemMessages(request)) {
    if (message.role === "tool") {
      let name = message.name;
      if (!name && message.toolCallId) name = callNames[message.toolCallId];
      const text = contentToText(message.content);
      let responseValue = parseArguments(text);
      if (!Object.keys(responseValue).length && text) responseValue = { content: text };
      contents.push({
        role: "user",
        parts: [
          {
            functionResponse: {
              name: name ?? message.toolCallId ?? "tool",
              response: responseValue,
            },
          },
        ],
      });
    } else if (message.role === "assistant") {
      const parts: Array<Record<string, unknown>> = [];
      const text = contentToText(message.content);
      if (text) parts.push({ text });
      for (const call of message.toolCalls ?? []) {
        callNames[call.id] = call.name;
        parts.push({
          functionCall: { name: call.name, args: parseArguments(call.arguments) },
        });
      }
      if (!parts.length) parts.push({ text: "" });
      contents.push({ role: "model", parts });
    } else if (message.role === "user") {
      let parts: Array<Record<string, unknown>>;
      if (typeof message.content === "string") {
        parts = [{ text: message.content }];
      } else if (Array.isArray(message.content)) {
        parts = [];
        for (const part of message.content) {
          if (typeof part === "string") parts.push({ text: part });
          else {
            const obj = asRecord(part);
            if (obj.type === "text") parts.push({ text: String(obj.text ?? "") });
          }
        }
        if (!parts.length) parts = [{ text: contentToText(message.content) }];
      } else {
        parts = [{ text: contentToText(message.content) }];
      }
      contents.push({ role: "user", parts });
    } else {
      throw new Error(`unsupported Gemini message role: ${message.role}`);
    }
  }
  const payload: Record<string, unknown> = {
    ...(request.extra ?? {}),
    contents,
  };
  const system = systemText(request);
  if (system) payload.systemInstruction = { parts: [{ text: system }] };
  const generationConfig = { ...asRecord(payload.generationConfig) };
  if (request.maxTokens !== undefined) generationConfig.maxOutputTokens = request.maxTokens;
  if (request.temperature !== undefined) generationConfig.temperature = request.temperature;
  if (request.topP !== undefined) generationConfig.topP = request.topP;
  const { kind, schema } = structuredFormat(request);
  if (kind === "json_schema") {
    if (!schema) throw new Error("json_schema structured output requires a schema");
    generationConfig.responseMimeType = "application/json";
    generationConfig.responseSchema = schema;
  } else if (kind === "json_object") {
    generationConfig.responseMimeType = "application/json";
  }
  if (request.reasoningEffort !== undefined) {
    generationConfig.thinkingConfig = { thinkingLevel: request.reasoningEffort };
  }
  if (Object.keys(generationConfig).length) payload.generationConfig = generationConfig;
  if (request.tools && request.tools.length) {
    const declarations: Array<Record<string, unknown>> = [];
    let hasGoogleSearch = false;
    for (const tool of request.tools) {
      if (isWebSearch(tool)) {
        hasGoogleSearch = true;
      } else if (isTool(tool)) {
        declarations.push({
          name: tool.name,
          description: tool.description ?? "",
          parameters: tool.parameters ?? { type: "object", properties: {} },
        });
      } else {
        const obj = asRecord(tool);
        if (Array.isArray(obj.functionDeclarations)) {
          declarations.push(...(obj.functionDeclarations as Array<Record<string, unknown>>));
        } else if (obj.type === "function" && obj.function) {
          const fn = asRecord(obj.function);
          declarations.push({
            name: fn.name ?? "",
            description: fn.description ?? "",
            parameters: fn.parameters ?? { type: "object", properties: {} },
          });
        } else {
          declarations.push({
            name: obj.name ?? "",
            description: obj.description ?? "",
            parameters: toolParams(obj),
          });
        }
      }
    }
    const toolsPayload: Array<Record<string, unknown>> = [];
    if (declarations.length) toolsPayload.push({ functionDeclarations: declarations });
    if (hasGoogleSearch) toolsPayload.push({ googleSearch: {} });
    if (toolsPayload.length) payload.tools = toolsPayload;
  }
  if (request.toolChoice !== undefined) {
    const config = geminiToolConfig(request.toolChoice);
    if (config) payload.toolConfig = config;
  }
  return payload;
}

export function buildPayload(
  dialect: string,
  model: string,
  request: Parameters<typeof openaiChatPayload>[1],
  stream = false,
): Record<string, unknown> {
  if (dialect === "openai") return openaiChatPayload(model, request, stream);
  if (dialect === "responses") return responsesPayload(model, request, stream);
  if (dialect === "anthropic") return anthropicPayload(model, request, stream);
  if (dialect === "gemini") return geminiPayload(model, request);
  throw new Error(`unsupported dialect: ${dialect}`);
}

function usageFromAny(raw: unknown): Usage {
  const obj = asRecord(raw);
  if ("prompt_tokens" in obj || "completion_tokens" in obj) {
    const input = Number(obj.prompt_tokens ?? 0);
    const output = Number(obj.completion_tokens ?? 0);
    return {
      inputTokens: input,
      outputTokens: output,
      totalTokens: Number(obj.total_tokens ?? input + output),
    };
  }
  if ("input_tokens" in obj || "output_tokens" in obj) {
    const input = Number(obj.input_tokens ?? 0);
    const output = Number(obj.output_tokens ?? 0);
    return {
      inputTokens: input,
      outputTokens: output,
      totalTokens: Number(obj.total_tokens ?? input + output),
    };
  }
  if ("promptTokenCount" in obj || "candidatesTokenCount" in obj) {
    const input = Number(obj.promptTokenCount ?? 0);
    const output = Number(obj.candidatesTokenCount ?? 0);
    return {
      inputTokens: input,
      outputTokens: output,
      totalTokens: Number(obj.totalTokenCount ?? input + output),
    };
  }
  return { inputTokens: 0, outputTokens: 0, totalTokens: 0 };
}

function finishCompletion(
  partial: Omit<Completion, "headers" | "gateway" | "json" | "parse">,
  headers: Record<string, string>,
): Completion {
  const completion = partial as Completion;
  completion.headers = headers;
  completion.gateway = gatewayMetadataFromHeaders(headers);
  completion.json = () => JSON.parse(completion.text);
  completion.parse = <T>(parser: (value: unknown) => T): T => parser(completion.json());
  return completion;
}

function parseOpenAI(data: Record<string, unknown>, model: string): Completion {
  const choices = Array.isArray(data.choices) ? data.choices : [];
  const choice = asRecord(choices[0]);
  const message = asRecord(choice.message);
  const toolCalls: ToolCall[] = [];
  for (const call of (message.tool_calls as unknown[]) ?? []) {
    const obj = asRecord(call);
    const fn = asRecord(obj.function);
    toolCalls.push({
      id: String(obj.id ?? ""),
      name: String(fn.name ?? obj.name ?? ""),
      arguments: argsString(fn.arguments ?? obj.arguments),
    });
  }
  return {
    text: contentToText(message.content),
    toolCalls,
    finishReason: choice.finish_reason ? String(choice.finish_reason) : undefined,
    usage: usageFromAny(data.usage),
    model: data.model ? String(data.model) : model,
    responseId: data.id ? String(data.id) : undefined,
    dialect: "openai",
    raw: data,
    headers: {},
    gateway: gatewayMetadataFromHeaders(),
    status: 200,
    json: () => JSON.parse(""),
    parse: () => {
      throw new Error("uninitialized");
    },
  };
}

function parseResponses(data: Record<string, unknown>, model: string): Completion {
  const texts: string[] = [];
  const calls: ToolCall[] = [];
  for (const item of (data.output as unknown[]) ?? []) {
    const obj = asRecord(item);
    if (obj.type === "message") {
      for (const part of (obj.content as unknown[]) ?? []) {
        const block = asRecord(part);
        if (["output_text", "text", "refusal"].includes(String(block.type))) {
          const value = block.text ?? block.refusal;
          if (typeof value === "string") texts.push(value);
        }
      }
    } else if (obj.type === "function_call") {
      calls.push({
        id: String(obj.call_id ?? obj.id ?? ""),
        name: String(obj.name ?? ""),
        arguments: argsString(obj.arguments),
      });
    }
  }
  let finishReason = "stop";
  const status = data.status;
  if (status === "incomplete") {
    const reason = asRecord(data.incomplete_details).reason;
    finishReason = reason === "max_output_tokens" ? "length" : String(reason ?? "stop");
  } else if (status === "failed") {
    if (data.error && typeof data.error === "object") {
      throw errorFromPayload({ error: data.error }, "responses");
    }
    finishReason = "error";
  }
  if (calls.length && finishReason === "stop") finishReason = "tool_calls";
  return {
    text: texts.join(""),
    toolCalls: calls,
    finishReason,
    usage: usageFromAny(data.usage),
    model: data.model ? String(data.model) : model,
    responseId: data.id ? String(data.id) : undefined,
    dialect: "responses",
    raw: data,
    headers: {},
    gateway: gatewayMetadataFromHeaders(),
    status: 200,
    json: () => JSON.parse(""),
    parse: () => {
      throw new Error("uninitialized");
    },
  };
}

function parseAnthropic(data: Record<string, unknown>, model: string): Completion {
  const texts: string[] = [];
  const calls: ToolCall[] = [];
  for (const block of (data.content as unknown[]) ?? []) {
    const obj = asRecord(block);
    if (obj.type === "text") texts.push(String(obj.text ?? ""));
    else if (obj.type === "tool_use") {
      calls.push({
        id: String(obj.id ?? ""),
        name: String(obj.name ?? ""),
        arguments: argsString(obj.input ?? {}),
      });
    }
  }
  const stopReason = data.stop_reason ? String(data.stop_reason) : undefined;
  const finishReason =
    (
      {
        end_turn: "stop",
        max_tokens: "length",
        tool_use: "tool_calls",
        stop_sequence: "stop",
        pause_turn: "stop",
        refusal: "content_filter",
      } as Record<string, string>
    )[stopReason ?? ""] ?? stopReason;
  return {
    text: texts.join(""),
    toolCalls: calls,
    finishReason,
    usage: usageFromAny(data.usage),
    model: data.model ? String(data.model) : model,
    responseId: data.id ? String(data.id) : undefined,
    dialect: "anthropic",
    raw: data,
    headers: {},
    gateway: gatewayMetadataFromHeaders(),
    status: 200,
    json: () => JSON.parse(""),
    parse: () => {
      throw new Error("uninitialized");
    },
  };
}

function parseGemini(data: Record<string, unknown>, model: string): Completion {
  const candidates = Array.isArray(data.candidates) ? data.candidates : [];
  const candidate = asRecord(candidates[0]);
  const content = asRecord(candidate.content);
  const texts: string[] = [];
  const calls: ToolCall[] = [];
  const parts = (content.parts as unknown[]) ?? [];
  parts.forEach((part, index) => {
    const obj = asRecord(part);
    if (typeof obj.text === "string" && !obj.thought) texts.push(obj.text);
    if (obj.functionCall && typeof obj.functionCall === "object") {
      const func = asRecord(obj.functionCall);
      calls.push({
        id: String(func.id ?? `call_${index}`),
        name: String(func.name ?? ""),
        arguments: argsString(func.args ?? {}),
      });
    }
  });
  const finish = String(candidate.finishReason ?? "");
  const finishReason =
    (
      {
        STOP: calls.length ? "tool_calls" : "stop",
        MAX_TOKENS: "length",
        SAFETY: "content_filter",
        RECITATION: "content_filter",
      } as Record<string, string>
    )[finish] ?? (finish || undefined);
  return {
    text: texts.join(""),
    toolCalls: calls,
    finishReason,
    usage: usageFromAny(data.usageMetadata),
    model: data.modelVersion ? String(data.modelVersion) : model,
    responseId: data.responseId ? String(data.responseId) : undefined,
    dialect: "gemini",
    raw: data,
    headers: {},
    gateway: gatewayMetadataFromHeaders(),
    status: 200,
    json: () => JSON.parse(""),
    parse: () => {
      throw new Error("uninitialized");
    },
  };
}

export function parseCompletion(
  dialect: string,
  model: string,
  data: Record<string, unknown>,
  headers: Record<string, string> = {},
): Completion {
  if (data.error && typeof data.error === "object") {
    throw errorFromPayload(data, dialect);
  }
  let completion: Completion;
  if (dialect === "openai") completion = parseOpenAI(data, model);
  else if (dialect === "responses") completion = parseResponses(data, model);
  else if (dialect === "anthropic") completion = parseAnthropic(data, model);
  else if (dialect === "gemini") completion = parseGemini(data, model);
  else throw new Error(`unsupported dialect: ${dialect}`);
  return finishCompletion(completion, headers);
}

export async function* sseEvents(
  body: AsyncIterable<Uint8Array | string> | Iterable<string> | string,
): AsyncGenerator<[string, string]> {
  let buffer = "";
  let eventName = "";
  let dataLines: string[] = [];

  function* parseLine(raw: string): Generator<[string, string]> {
    const line = raw.replace(/\r$/, "");
    if (line === "") {
      if (dataLines.length) {
        yield [eventName, dataLines.join("\n")];
      }
      eventName = "";
      dataLines = [];
      return;
    }
    if (line.startsWith(":")) return;
    if (line.startsWith("event:")) {
      eventName = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      let value = line.slice(5);
      if (value.startsWith(" ")) value = value.slice(1);
      dataLines.push(value);
    }
  }

  async function* chunks(): AsyncGenerator<string> {
    if (typeof body === "string") {
      yield body;
    } else if (Symbol.asyncIterator in Object(body)) {
      for await (const chunk of body as AsyncIterable<Uint8Array | string>) {
        yield typeof chunk === "string" ? chunk : new TextDecoder().decode(chunk);
      }
    } else {
      for (const chunk of body as Iterable<string>) yield chunk;
    }
  }

  for await (const chunk of chunks()) {
    buffer += chunk;
    let index: number;
    while ((index = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, index);
      buffer = buffer.slice(index + 1);
      yield* parseLine(line);
    }
  }
  if (buffer.length) yield* parseLine(buffer);
  if (dataLines.length) yield [eventName, dataLines.join("\n")];
}

function maybeJson(data: string): Record<string, unknown> | undefined {
  try {
    const parsed = JSON.parse(data);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : undefined;
  } catch {
    return undefined;
  }
}

function doneEvent(
  finishReason: string | undefined,
  usage: Usage | undefined,
  gateway: GatewayMetadata | undefined,
  raw?: Record<string, unknown>,
): StreamEvent {
  const event: StreamEvent = { type: "done" };
  if (finishReason !== undefined) event.finishReason = finishReason;
  if (usage !== undefined) event.usage = usage;
  if (gateway !== undefined) event.gateway = gateway;
  if (raw !== undefined) event.raw = raw;
  return event;
}

export async function* parseStreamEvents(
  dialect: string,
  sse: AsyncIterable<[string, string]>,
  gateway?: GatewayMetadata,
): AsyncGenerator<StreamEvent> {
  if (dialect === "openai") yield* parseOpenAIStream(sse, gateway);
  else if (dialect === "responses") yield* parseResponsesStream(sse, gateway);
  else if (dialect === "anthropic") yield* parseAnthropicStream(sse, gateway);
  else if (dialect === "gemini") yield* parseGeminiStream(sse, gateway);
  else throw new Error(`unsupported dialect: ${dialect}`);
}

async function* parseOpenAIStream(
  sse: AsyncIterable<[string, string]>,
  gateway?: GatewayMetadata,
): AsyncGenerator<StreamEvent> {
  let finishReason: string | undefined;
  let usage: Usage | undefined;
  for await (const [, data] of sse) {
    if (data.trim() === "[DONE]") break;
    const payload = maybeJson(data);
    if (!payload) continue;
    if (payload.error && typeof payload.error === "object") {
      throw parseGatewayError(502, payload, {}, { dialect: "openai" });
    }
    if (payload.usage) {
      usage = usageFromAny(payload.usage);
      yield { type: "usage", usage, gateway, raw: payload };
    }
    const choices = Array.isArray(payload.choices) ? payload.choices : [];
    if (choices.length) {
      const choice = asRecord(choices[0]);
      const delta = asRecord(choice.delta);
      if (typeof delta.content === "string" && delta.content) {
        yield { type: "text_delta", text: delta.content, gateway, raw: payload };
      }
      if (typeof delta.reasoning_content === "string" && delta.reasoning_content) {
        yield {
          type: "thinking_delta",
          text: delta.reasoning_content,
          gateway,
          raw: payload,
        };
      }
      for (const call of (delta.tool_calls as unknown[]) ?? []) {
        const obj = asRecord(call);
        const fn = asRecord(obj.function);
        yield {
          type: "tool_call_delta",
          toolCall: {
            id: String(obj.id ?? ""),
            name: String(fn.name ?? ""),
            arguments: "",
          },
          toolIndex: Number(obj.index ?? 0),
          argumentsDelta:
            typeof fn.arguments === "string" ? fn.arguments : undefined,
          gateway,
          raw: payload,
        };
      }
      if (choice.finish_reason !== null && choice.finish_reason !== undefined) {
        finishReason = String(choice.finish_reason);
      }
    }
  }
  yield doneEvent(finishReason, usage, gateway);
}

async function* parseResponsesStream(
  sse: AsyncIterable<[string, string]>,
  gateway?: GatewayMetadata,
): AsyncGenerator<StreamEvent> {
  let usage: Usage | undefined;
  let finishReason: string | undefined;
  let finalResponse: Record<string, unknown> | undefined;
  for await (const [eventName, data] of sse) {
    const payload = maybeJson(data);
    if (!payload) continue;
    const eventType = String(payload.type ?? eventName);
    if (eventType === "error" || eventName === "error") {
      throw errorFromPayload(payload, "responses");
    }
    if (eventType === "response.output_text.delta") {
      if (typeof payload.delta === "string" && payload.delta) {
        yield { type: "text_delta", text: payload.delta, gateway, raw: payload };
      }
    } else if (eventType === "response.function_call_arguments.delta") {
      const item = asRecord(payload.item);
      yield {
        type: "tool_call_delta",
        toolCall: {
          id: String(item.call_id ?? item.id ?? payload.item_id ?? ""),
          name: String(item.name ?? ""),
          arguments: "",
        },
        toolIndex: payload.output_index as number | undefined,
        argumentsDelta: typeof payload.delta === "string" ? payload.delta : undefined,
        gateway,
        raw: payload,
      };
    } else if (eventType === "response.output_item.added") {
      const item = asRecord(payload.item);
      if (item.type === "function_call") {
        yield {
          type: "tool_call_delta",
          toolCall: {
            id: String(item.call_id ?? item.id ?? ""),
            name: String(item.name ?? ""),
            arguments: "",
          },
          toolIndex: payload.output_index as number | undefined,
          argumentsDelta: "",
          gateway,
          raw: payload,
        };
      }
    } else if (
      ["response.completed", "response.incomplete", "response.failed"].includes(eventType)
    ) {
      const response = asRecord(payload.response);
      finalResponse = response;
      usage = usageFromAny(response.usage);
      if (eventType === "response.failed") {
        if (response.error && typeof response.error === "object") {
          throw errorFromPayload({ error: response.error }, "responses");
        }
      }
      if (eventType === "response.incomplete") {
        const reason = asRecord(response.incomplete_details).reason;
        finishReason = reason === "max_output_tokens" ? "length" : String(reason ?? "stop");
      } else {
        finishReason = "stop";
      }
      if (usage.totalTokens || usage.inputTokens || usage.outputTokens) {
        yield { type: "usage", usage, gateway, raw: payload };
      }
    }
  }
  yield doneEvent(finishReason, usage, gateway, finalResponse);
}

async function* parseAnthropicStream(
  sse: AsyncIterable<[string, string]>,
  gateway?: GatewayMetadata,
): AsyncGenerator<StreamEvent> {
  let inputTokens = 0;
  let outputTokens = 0;
  let finishReason: string | undefined;
  for await (const [eventName, data] of sse) {
    const payload = maybeJson(data);
    if (!payload) continue;
    const eventType = String(payload.type ?? eventName);
    if (eventType === "error" || eventName === "error") {
      throw errorFromPayload(payload, "anthropic");
    }
    if (eventType === "message_start") {
      const message = asRecord(payload.message);
      const usage = usageFromAny(message.usage);
      inputTokens = usage.inputTokens;
      if (usage.inputTokens || usage.outputTokens || usage.totalTokens) {
        yield { type: "usage", usage, gateway, raw: payload };
      }
    } else if (eventType === "content_block_start") {
      const block = asRecord(payload.content_block);
      if (block.type === "tool_use") {
        yield {
          type: "tool_call_delta",
          toolCall: { id: String(block.id ?? ""), name: String(block.name ?? ""), arguments: "" },
          toolIndex: payload.index as number | undefined,
          argumentsDelta: "",
          gateway,
          raw: payload,
        };
      }
    } else if (eventType === "content_block_delta") {
      const delta = asRecord(payload.delta);
      if (delta.type === "text_delta" && typeof delta.text === "string") {
        yield { type: "text_delta", text: delta.text, gateway, raw: payload };
      } else if (delta.type === "thinking_delta" && typeof delta.thinking === "string") {
        yield { type: "thinking_delta", text: delta.thinking, gateway, raw: payload };
      } else if (
        delta.type === "input_json_delta" &&
        typeof delta.partial_json === "string"
      ) {
        yield {
          type: "tool_call_delta",
          toolIndex: payload.index as number | undefined,
          argumentsDelta: delta.partial_json,
          gateway,
          raw: payload,
        };
      }
    } else if (eventType === "message_delta") {
      const delta = asRecord(payload.delta);
      const stopReason = delta.stop_reason;
      if (stopReason) {
        finishReason =
          (
            {
              end_turn: "stop",
              max_tokens: "length",
              tool_use: "tool_calls",
              stop_sequence: "stop",
            } as Record<string, string>
          )[String(stopReason)] ?? String(stopReason);
      }
      const usageRaw = asRecord(payload.usage);
      if ("output_tokens" in usageRaw) {
        outputTokens = Number(usageRaw.output_tokens ?? 0);
      }
      if (Object.keys(usageRaw).length) {
        const usage = {
          inputTokens,
          outputTokens,
          totalTokens: inputTokens + outputTokens,
        };
        yield { type: "usage", usage, gateway, raw: payload };
      }
    } else if (eventType === "message_stop") {
      const usage =
        inputTokens || outputTokens
          ? { inputTokens, outputTokens, totalTokens: inputTokens + outputTokens }
          : undefined;
      yield doneEvent(finishReason, usage, gateway);
      return;
    }
  }
  const usage =
    inputTokens || outputTokens
      ? { inputTokens, outputTokens, totalTokens: inputTokens + outputTokens }
      : undefined;
  yield doneEvent(finishReason, usage, gateway);
}

async function* parseGeminiStream(
  sse: AsyncIterable<[string, string]>,
  gateway?: GatewayMetadata,
): AsyncGenerator<StreamEvent> {
  let finishReason: string | undefined;
  let usage: Usage | undefined;
  for await (const [, data] of sse) {
    const payload = maybeJson(data);
    if (!payload) continue;
    if (payload.error && typeof payload.error === "object") {
      throw parseGatewayError(502, payload, {}, { dialect: "gemini" });
    }
    const candidates = Array.isArray(payload.candidates) ? payload.candidates : [];
    const candidate = asRecord(candidates[0]);
    const content = asRecord(candidate.content);
    const parts = (content.parts as unknown[]) ?? [];
    for (let index = 0; index < parts.length; index += 1) {
      const part = asRecord(parts[index]);
      if (typeof part.text === "string" && !part.thought) {
        yield { type: "text_delta", text: part.text, gateway, raw: payload };
      }
      if (part.functionCall && typeof part.functionCall === "object") {
        const func = asRecord(part.functionCall);
        yield {
          type: "tool_call_delta",
          toolIndex: index,
          toolCall: {
            id: String(func.id ?? `call_${index}`),
            name: String(func.name ?? ""),
            arguments: "",
          },
          argumentsDelta: argsString(func.args ?? {}),
          gateway,
          raw: payload,
        };
      }
    }
    if (candidate.finishReason) {
      const finish = String(candidate.finishReason);
      finishReason =
        (
          {
            STOP: "stop",
            MAX_TOKENS: "length",
            SAFETY: "content_filter",
          } as Record<string, string>
        )[finish] ?? finish;
    }
    if (payload.usageMetadata) {
      usage = usageFromAny(payload.usageMetadata);
      yield { type: "usage", usage, gateway, raw: payload };
    }
  }
  yield doneEvent(finishReason, usage, gateway);
}
