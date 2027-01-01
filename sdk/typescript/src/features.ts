import type { Router } from "./router";
import {
  BatchItem,
  Completion,
  Dialect,
  Message,
  Request,
  ToolLoopResult,
  coerceRequest,
} from "./types";

export async function runToolLoop(
  router: Router,
  input: Request | string | Record<string, unknown>,
  handlers: Record<string, (args: Record<string, unknown>) => unknown>,
  options: { dialect?: Dialect; maxIterations?: number } = {},
): Promise<ToolLoopResult> {
  const maxIterations = options.maxIterations ?? 8;
  if (!Number.isInteger(maxIterations) || maxIterations < 1) {
    throw new Error("maxIterations must be an integer >= 1");
  }
  const base = coerceRequest(input);
  const messages: Message[] = [...(base.messages ?? [])];
  let lastResponse: Completion | undefined;
  for (let iteration = 1; iteration <= maxIterations; iteration += 1) {
    const current: Request = { ...base, messages: [...messages] };
    const response = await router.complete(current, options.dialect);
    lastResponse = response;
    if (response.toolCalls.length === 0) {
      messages.push({ role: "assistant", content: response.text });
      return { messages, response, iterations: iteration };
    }
    messages.push({
      role: "assistant",
      content: response.text,
      toolCalls: response.toolCalls,
    });
    for (const call of response.toolCalls) {
      const handler = handlers[call.name];
      if (!handler) throw new Error(`no handler registered for tool '${call.name}'`);
      let args: Record<string, unknown>;
      try {
        args = call.arguments.trim()
          ? (JSON.parse(call.arguments) as Record<string, unknown>)
          : {};
      } catch {
        throw new Error(`tool '${call.name}' arguments are not valid JSON`);
      }
      const result = await handler(args);
      const content = typeof result === "string" ? result : JSON.stringify(result ?? null);
      messages.push({
        role: "tool",
        content,
        name: call.name,
        toolCallId: call.id,
      });
    }
  }
  throw new Error(
    `tool loop did not finish within ${maxIterations} iterations` +
      (lastResponse?.finishReason ? ` (last finish: ${lastResponse.finishReason})` : ""),
  );
}

export async function runBatch(
  router: Router,
  requests: Array<Request | string | Record<string, unknown>>,
  options: { dialect?: Dialect; concurrency?: number; raiseErrors?: boolean } = {},
): Promise<BatchItem[]> {
  const concurrency = options.concurrency ?? 4;
  if (!Number.isInteger(concurrency) || concurrency < 1) {
    throw new Error("concurrency must be an integer >= 1");
  }
  const results: BatchItem[] = new Array(requests.length);
  let cursor = 0;
  async function worker(): Promise<void> {
    while (true) {
      const index = cursor;
      cursor += 1;
      if (index >= requests.length) return;
      try {
        const response = await router.complete(requests[index], options.dialect);
        results[index] = { index, response, ok: true };
      } catch (error) {
        results[index] = {
          index,
          error: error instanceof Error ? error : new Error(String(error)),
          ok: false,
        };
      }
    }
  }
  const workerCount = Math.min(concurrency, requests.length || 1);
  await Promise.all(Array.from({ length: workerCount }, () => worker()));
  if (options.raiseErrors) {
    for (const item of results) {
      if (!item.ok && item.error) throw item.error;
    }
  }
  return results;
}

export class Conversation {
  router: Router;
  dialect: Dialect;
  system?: string;
  private messages: Message[];

  constructor(
    router: Router,
    options: { dialect?: Dialect; system?: string; messages?: Message[] } = {},
  ) {
    this.router = router;
    this.dialect = options.dialect ?? router.dialect;
    this.system = options.system;
    this.messages = [...(options.messages ?? [])];
  }

  history(): Message[] {
    return this.messages.map((message) => ({ ...message }));
  }

  get length(): number {
    return this.messages.length;
  }

  add(role: string, content: unknown, extra: Partial<Message> = {}): Message {
    const message: Message = { role, content, ...extra };
    this.messages.push(message);
    return message;
  }

  addUser(content: unknown): Message {
    return this.add("user", content);
  }

  addAssistant(content: unknown): Message {
    return this.add("assistant", content);
  }

  async send(
    input: Request | string | Record<string, unknown>,
    options: {
      dialect?: Dialect;
      maxTokens?: number;
      temperature?: number;
      tools?: Request["tools"];
      schema?: Record<string, unknown>;
    } = {},
  ): Promise<Completion> {
    let request: Request;
    if (typeof input === "string") {
      this.addUser(input);
      request = {
        messages: [...this.messages],
        system: this.system,
        maxTokens: options.maxTokens,
        temperature: options.temperature,
        tools: options.tools,
        schema: options.schema,
      };
    } else {
      const incoming = coerceRequest(input);
      request = {
        ...incoming,
        messages: [...this.messages, ...(incoming.messages ?? [])],
        system: incoming.system ?? this.system,
      };
    }
    const completion = await this.router.complete(request, options.dialect ?? this.dialect);
    const assistant: Message = { role: "assistant", content: completion.text };
    if (completion.toolCalls.length) assistant.toolCalls = completion.toolCalls;
    this.messages.push(assistant);
    return completion;
  }

  chat(
    input: Request | string | Record<string, unknown>,
    options: { dialect?: Dialect } = {},
  ): Promise<Completion> {
    return this.send(input, options);
  }

  fork(): Conversation {
    return new Conversation(this.router, {
      dialect: this.dialect,
      system: this.system,
      messages: this.history(),
    });
  }

  clear(): void {
    this.messages = [];
  }
}
