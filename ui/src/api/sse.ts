// Server-Sent Events over fetch.
// The browser's EventSource cannot send an Authorization header, so the console reads the
// stream with fetch and implements reconnect itself: it resends the last event id as
// Last-Event-ID, honours the server's `retry:` delay, and backs off on repeated failures.

import type { EngineEvent, StreamItem } from "./types";

export interface SseMessage {
  id: string | null;
  event: string;
  data: string;
}

export class SseParser {
  private buffer = "";
  private pendingCR = false;
  retry: number | null = null;

  feed(chunk: string): SseMessage[] {
    let text = this.pendingCR ? `\r${chunk}` : chunk;
    this.pendingCR = text.endsWith("\r");
    if (this.pendingCR) text = text.slice(0, -1);
    this.buffer += text.replace(/\r\n?/g, "\n");

    const messages: SseMessage[] = [];
    let boundary = this.buffer.indexOf("\n\n");
    while (boundary >= 0) {
      const block = this.buffer.slice(0, boundary);
      this.buffer = this.buffer.slice(boundary + 2);
      const message = this.parseBlock(block);
      if (message) messages.push(message);
      boundary = this.buffer.indexOf("\n\n");
    }
    return messages;
  }

  private parseBlock(block: string): SseMessage | null {
    let id: string | null = null;
    let event = "message";
    const data: string[] = [];
    for (const line of block.split("\n")) {
      if (!line || line.startsWith(":")) continue; // Comment or heartbeat
      const colon = line.indexOf(":");
      const field = colon < 0 ? line : line.slice(0, colon);
      let value = colon < 0 ? "" : line.slice(colon + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (field === "data") data.push(value);
      else if (field === "id") id = value;
      else if (field === "event") event = value;
      else if (field === "retry" && /^\d+$/.test(value)) this.retry = Number(value);
    }
    return data.length ? { id, event, data: data.join("\n") } : null;
  }
}

export type StreamStatus = "connecting" | "open" | "reconnecting" | "unauthorized" | "closed";

export interface StreamOptions {
  url: string;
  token: string;
  lastEventId?: number;
  onItem: (item: StreamItem) => void;
  onReset: () => void;
  onStatus: (status: StreamStatus) => void;
  fetchImpl?: typeof fetch;
  sleep?: (ms: number) => Promise<void>;
  maxBackoffMs?: number;
}

export interface StreamHandle {
  close: () => void;
  lastEventId: () => number;
  done: Promise<void>;
}

const defaultSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

export function connectEventStream(options: StreamOptions): StreamHandle {
  const fetchImpl = options.fetchImpl ?? fetch.bind(globalThis);
  const sleep = options.sleep ?? defaultSleep;
  const maxBackoff = options.maxBackoffMs ?? 30_000;
  const controller = new AbortController();
  let closed = false;
  let lastId = options.lastEventId ?? 0;
  let retryMs = 3000;
  let failures = 0;

  const handle = (parser: SseParser, chunk: string) => {
    for (const message of parser.feed(chunk)) {
      if (message.id !== null && /^\d+$/.test(message.id)) lastId = Number(message.id);
      if (message.event === "engine_event") {
        try {
          options.onItem({ seq: lastId, event: JSON.parse(message.data) as EngineEvent });
        } catch (err) {
          console.warn("Skipping malformed engine event", err);
        }
      } else if (message.event === "reset") {
        options.onReset();
      }
    }
    if (parser.retry !== null) retryMs = parser.retry;
  };

  const run = async () => {
    while (!closed) {
      options.onStatus(failures > 0 ? "reconnecting" : "connecting");
      try {
        const headers: Record<string, string> = {
          Authorization: `Bearer ${options.token}`,
          Accept: "text/event-stream",
        };
        if (lastId > 0) headers["Last-Event-ID"] = String(lastId);
        const response = await fetchImpl(options.url, { headers, signal: controller.signal });
        if (response.status === 401 || response.status === 403) {
          options.onStatus("unauthorized");
          return;
        }
        if (!response.ok || !response.body) throw new Error(`HTTP ${response.status}`);
        options.onStatus("open");
        failures = 0;
        const parser = new SseParser();
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        while (!closed) {
          const { done, value } = await reader.read();
          if (done) break;
          handle(parser, decoder.decode(value, { stream: true }));
        }
      } catch (err) {
        if (closed) return;
        failures += 1;
        console.warn("Event stream interrupted", err);
      }
      if (closed) return;
      const delay = Math.min(retryMs * 2 ** Math.max(0, failures - 1), maxBackoff);
      options.onStatus("reconnecting");
      await sleep(delay);
    }
  };

  const done = run();
  return {
    close: () => {
      closed = true;
      controller.abort();
      options.onStatus("closed");
    },
    lastEventId: () => lastId,
    done,
  };
}
