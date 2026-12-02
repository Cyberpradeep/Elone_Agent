import { describe, expect, it, vi } from "vitest";
import { SseParser, connectEventStream, type StreamStatus } from "./sse";

const event = (seq: number, message = `event ${seq}`) =>
  `id: ${seq}\nevent: engine_event\ndata: ${JSON.stringify({ event_id: `EVT-${seq}`, message })}\n\n`;

function streamOf(...chunks: string[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
}

function fakeResponse(status: number, ...chunks: string[]) {
  return { ok: status >= 200 && status < 300, status, body: streamOf(...chunks) } as unknown as Response;
}

describe("SseParser", () => {
  it("parses id, event and data", () => {
    const [msg] = new SseParser().feed(event(7));
    expect(msg.id).toBe("7");
    expect(msg.event).toBe("engine_event");
    expect(JSON.parse(msg.data).event_id).toBe("EVT-7");
  });

  it("joins multi-line data and ignores comments and heartbeats", () => {
    const msgs = new SseParser().feed(": keep-alive\n\ndata: a\ndata: b\n\n");
    expect(msgs).toEqual([{ id: null, event: "message", data: "a\nb" }]);
  });

  it("handles messages split across chunks, including a CRLF split", () => {
    const parser = new SseParser();
    expect(parser.feed("id: 1\r\nevent: engine_event\r\ndata: {\"x\"")).toEqual([]);
    expect(parser.feed(":1}\r")).toEqual([]);
    const msgs = parser.feed("\n\r\n");
    expect(msgs).toHaveLength(1);
    expect(msgs[0].data).toBe('{"x":1}');
  });

  it("records the server's retry delay", () => {
    const parser = new SseParser();
    parser.feed("retry: 5000\n\n");
    expect(parser.retry).toBe(5000);
    parser.feed("retry: soon\n\n");
    expect(parser.retry).toBe(5000);
  });
});

describe("connectEventStream", () => {
  it("delivers events, then reconnects with Last-Event-ID after the stream ends", async () => {
    const calls: Record<string, string>[] = [];
    let handle: ReturnType<typeof connectEventStream> | undefined;
    const fetchImpl = vi.fn(async (_url: unknown, init?: RequestInit) => {
      calls.push(init?.headers as Record<string, string>);
      if (calls.length === 1) return fakeResponse(200, "retry: 10\n\n", event(1), event(2));
      handle?.close();
      return fakeResponse(200, event(3));
    });
    const items: number[] = [];
    const delays: number[] = [];
    handle = connectEventStream({
      url: "/api/v1/events/stream",
      token: "tok",
      fetchImpl: fetchImpl as unknown as typeof fetch,
      sleep: async (ms) => void delays.push(ms),
      onItem: (item) => items.push(item.seq),
      onReset: () => undefined,
      onStatus: () => undefined,
    });
    await handle.done;
    expect(items).toEqual([1, 2]);
    expect(calls[0].Authorization).toBe("Bearer tok");
    expect(calls[0]["Last-Event-ID"]).toBeUndefined();
    expect(calls[1]["Last-Event-ID"]).toBe("2");
    expect(delays).toEqual([10]);
  });

  it("backs off exponentially on failures, capped", async () => {
    let attempts = 0;
    const delays: number[] = [];
    let handle: ReturnType<typeof connectEventStream> | undefined;
    const fetchImpl = vi.fn(async () => {
      attempts += 1;
      if (attempts > 5) handle?.close();
      throw new TypeError("network down");
    });
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    handle = connectEventStream({
      url: "/s",
      token: "t",
      fetchImpl: fetchImpl as unknown as typeof fetch,
      sleep: async (ms) => void delays.push(ms),
      maxBackoffMs: 20_000,
      onItem: () => undefined,
      onReset: () => undefined,
      onStatus: () => undefined,
    });
    await handle.done;
    warn.mockRestore();
    expect(delays).toEqual([3000, 6000, 12000, 20000, 20000]);
  });

  it("stops on 401 and reports unauthorized", async () => {
    const statuses: StreamStatus[] = [];
    const fetchImpl = vi.fn(async () => fakeResponse(401));
    const handle = connectEventStream({
      url: "/s",
      token: "expired",
      fetchImpl: fetchImpl as unknown as typeof fetch,
      sleep: async () => undefined,
      onItem: () => undefined,
      onReset: () => undefined,
      onStatus: (s) => statuses.push(s),
    });
    await handle.done;
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(statuses.at(-1)).toBe("unauthorized");
  });

  it("reports a reset and skips malformed events without dropping the stream", async () => {
    let resets = 0;
    const items: number[] = [];
    let handle: ReturnType<typeof connectEventStream> | undefined;
    const fetchImpl = vi.fn(async () => {
      handle?.close();
      return fakeResponse(200, "id: 9\nevent: reset\ndata: {}\n\n", "id: 10\nevent: engine_event\ndata: {oops\n\n", event(11));
    });
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    handle = connectEventStream({
      url: "/s",
      token: "t",
      fetchImpl: fetchImpl as unknown as typeof fetch,
      sleep: async () => undefined,
      onItem: (i) => items.push(i.seq),
      onReset: () => void (resets += 1),
      onStatus: () => undefined,
    });
    await handle.done;
    warn.mockRestore();
    expect(resets).toBe(1);
    expect(items).toEqual([11]);
    expect(handle.lastEventId()).toBe(11);
  });
});
