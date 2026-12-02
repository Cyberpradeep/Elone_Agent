import { useCallback, useEffect, useRef, useState } from "react";
import { connectEventStream, type StreamStatus } from "./api/sse";
import type { StreamItem } from "./api/types";

export interface Polled<T> {
  data: T | null;
  error: string | null;
  refresh: () => void;
}

/** Call `load` now and every `intervalMs` while `key` stays the same. intervalMs = 0 loads once. */
export function usePolling<T>(load: (() => Promise<T>) | null, intervalMs: number, key: string): Polled<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const loadRef = useRef(load);
  loadRef.current = load;

  const refresh = useCallback(() => {
    const fn = loadRef.current;
    if (!fn) return;
    fn()
      .then((value) => {
        setData(value);
        setError(null);
      })
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)));
  }, []);

  useEffect(() => {
    setData(null);
    setError(null);
    if (!loadRef.current) return;
    refresh();
    if (intervalMs <= 0) return;
    const timer = setInterval(refresh, intervalMs);
    return () => clearInterval(timer);
  }, [key, intervalMs, refresh]);

  return { data, error, refresh };
}

const MAX_TERMINAL_ITEMS = 1000;

/** Live events for one issue, with reconnect handled by connectEventStream. */
export function useEventStream(url: string | null, token: string) {
  const [items, setItems] = useState<StreamItem[]>([]);
  const [status, setStatus] = useState<StreamStatus>("closed");
  const [missedEvents, setMissedEvents] = useState(false);

  useEffect(() => {
    setItems([]);
    setMissedEvents(false);
    if (!url) return;
    const stream = connectEventStream({
      url,
      token,
      onItem: (item) => setItems((prev) => [...prev, item].slice(-MAX_TERMINAL_ITEMS)),
      onReset: () => setMissedEvents(true),
      onStatus: setStatus,
    });
    return () => stream.close();
  }, [url, token]);

  return { items, status, missedEvents };
}
