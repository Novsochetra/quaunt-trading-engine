/**
 * Resilient WebSocket connection to a Binance combined stream.
 *
 * * Exponential backoff with jitter on reconnect (reset once a connection stayed up `stableMs`).
 * * Liveness: connect timeout, idle timeout (no frame at all), and an application-level ping:
 *   `LIST_SUBSCRIPTIONS` is sent every `pingIntervalMs` and must be answered within
 *   `pongTimeoutMs`. (Protocol-level ping frames from Binance are answered automatically by the
 *   Node/undici WebSocket; the standard WebSocket API cannot send ping frames itself.)
 * * Binance closes connections after 24h: after `rotateAfterMs` a second connection is opened and,
 *   once it delivers its first data frame, the old one is closed (make-before-break). Duplicate
 *   frames during the overlap are harmless (order book ignores `u <= local`; compaction de-dups).
 */

export interface WebSocketLike {
  onopen: ((ev: unknown) => void) | null;
  onmessage: ((ev: { data: unknown }) => void) | null;
  onerror: ((ev: unknown) => void) | null;
  onclose: ((ev: { code: number; reason: string }) => void) | null;
  send(data: string): void;
  close(code?: number, reason?: string): void;
}

export type WebSocketFactory = (url: string) => WebSocketLike;

export const nodeWebSocketFactory: WebSocketFactory = (url) => new WebSocket(url) as unknown as WebSocketLike;

export interface BackoffOptions {
  baseMs: number;
  maxMs: number;
  /** A connection that stayed open at least this long resets the attempt counter. */
  stableMs: number;
}

/** "Equal jitter": delay in [cap/2, cap] with cap = min(max, base * 2^attempt). */
export function backoffDelay(attempt: number, o: BackoffOptions, random: () => number = Math.random): number {
  const cap = Math.min(o.maxMs, o.baseMs * 2 ** Math.max(0, attempt));
  return Math.round(cap / 2 + random() * (cap / 2));
}

export type ConnectionEventType =
  | "connecting"
  | "connected"
  | "disconnected"
  | "reconnect_scheduled"
  | "connect_timeout"
  | "idle_timeout"
  | "pong_timeout"
  | "rotation_started"
  | "rotation_completed"
  | "rotation_failed"
  | "error";

export interface ConnectionEvent {
  type: ConnectionEventType;
  at_ms: number;
  conn_id: number;
  [key: string]: unknown;
}

export interface ConnectionOptions {
  url: string;
  factory?: WebSocketFactory;
  onMessage: (text: string, receiveMs: number, connId: number) => void;
  onEvent?: (ev: ConnectionEvent) => void;
  now?: () => number;
  random?: () => number;
  backoff?: Partial<BackoffOptions>;
  connectTimeoutMs?: number;
  idleTimeoutMs?: number;
  pingIntervalMs?: number;
  pongTimeoutMs?: number;
  rotateAfterMs?: number;
  watchdogMs?: number;
}

interface Conn {
  id: number;
  ws: WebSocketLike;
  role: "primary" | "candidate";
  createdAt: number;
  openedAt: number | null;
  lastFrameAt: number;
  gotData: boolean;
  pingId: number | null;
  pingSentAt: number;
  lastPingAt: number;
}

export interface ConnectionStats {
  state: "idle" | "connecting" | "open" | "backoff" | "stopped";
  connects: number;
  disconnects: number;
  reconnects: number;
  rotations: number;
  attempt: number;
  current_conn_id: number | null;
  opened_at_ms: number | null;
  last_disconnect_at_ms: number | null;
  last_disconnect_reason: string | null;
  last_ping_rtt_ms: number | null;
  frames: number;
}

export class StreamConnection {
  private readonly factory: WebSocketFactory;
  private readonly now: () => number;
  private readonly random: () => number;
  private readonly backoff: BackoffOptions;
  private readonly connectTimeoutMs: number;
  private readonly idleTimeoutMs: number;
  private readonly pingIntervalMs: number;
  private readonly pongTimeoutMs: number;
  private readonly rotateAfterMs: number;
  private readonly watchdogMs: number;
  private primary: Conn | null = null;
  private candidate: Conn | null = null;
  private nextId = 1;
  private nextPingId = 1;
  private attempt = 0;
  private stopped = true;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private watchdog: ReturnType<typeof setInterval> | null = null;
  private rotationRetryAt = 0;
  private readonly s: ConnectionStats = {
    state: "idle",
    connects: 0,
    disconnects: 0,
    reconnects: 0,
    rotations: 0,
    attempt: 0,
    current_conn_id: null,
    opened_at_ms: null,
    last_disconnect_at_ms: null,
    last_disconnect_reason: null,
    last_ping_rtt_ms: null,
    frames: 0,
  };

  constructor(private readonly opts: ConnectionOptions) {
    this.factory = opts.factory ?? nodeWebSocketFactory;
    this.now = opts.now ?? Date.now;
    this.random = opts.random ?? Math.random;
    this.backoff = { baseMs: 1_000, maxMs: 60_000, stableMs: 60_000, ...opts.backoff };
    this.connectTimeoutMs = opts.connectTimeoutMs ?? 10_000;
    this.idleTimeoutMs = opts.idleTimeoutMs ?? 30_000;
    this.pingIntervalMs = opts.pingIntervalMs ?? 30_000;
    this.pongTimeoutMs = opts.pongTimeoutMs ?? 10_000;
    this.rotateAfterMs = opts.rotateAfterMs ?? (23 * 60 + 50) * 60_000;
    this.watchdogMs = opts.watchdogMs ?? 1_000;
  }

  stats(): ConnectionStats {
    return { ...this.s, attempt: this.attempt };
  }

  start(): void {
    if (!this.stopped) return;
    this.stopped = false;
    this.watchdog = setInterval(() => this.tick(), this.watchdogMs);
    this.open("primary");
  }

  stop(): void {
    this.stopped = true;
    this.s.state = "stopped";
    if (this.watchdog) clearInterval(this.watchdog);
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.watchdog = null;
    this.reconnectTimer = null;
    for (const c of [this.primary, this.candidate]) if (c) this.shutdown(c, 1000, "collector stopping");
    this.primary = null;
    this.candidate = null;
  }

  /** Force-drop the current connection (used by tests and by operators via signals). */
  dropPrimary(reason: string): void {
    if (this.primary) this.lost(this.primary, 4000, reason);
  }

  private emit(type: ConnectionEventType, connId: number, extra: Record<string, unknown> = {}): void {
    this.opts.onEvent?.({ type, at_ms: this.now(), conn_id: connId, ...extra });
  }

  private open(role: Conn["role"]): void {
    const id = this.nextId++;
    const now = this.now();
    let ws: WebSocketLike;
    try {
      ws = this.factory(this.opts.url);
    } catch (err) {
      this.emit("error", id, { error: String(err) });
      if (role === "primary") this.scheduleReconnect(`factory error: ${String(err)}`);
      return;
    }
    const conn: Conn = {
      id,
      ws,
      role,
      createdAt: now,
      openedAt: null,
      lastFrameAt: now,
      gotData: false,
      pingId: null,
      pingSentAt: 0,
      lastPingAt: now,
    };
    if (role === "primary") {
      this.primary = conn;
      this.s.state = "connecting";
    } else {
      this.candidate = conn;
    }
    this.emit(role === "primary" ? "connecting" : "rotation_started", id, { url: this.opts.url });
    ws.onopen = () => {
      conn.openedAt = this.now();
      conn.lastFrameAt = conn.openedAt;
      conn.lastPingAt = conn.openedAt;
      this.s.connects += 1;
      if (conn.role === "primary") {
        this.s.state = "open";
        this.s.current_conn_id = conn.id;
        this.s.opened_at_ms = conn.openedAt;
      }
      this.emit("connected", conn.id, { role: conn.role });
    };
    ws.onmessage = (ev) => this.onFrame(conn, ev.data);
    ws.onerror = (ev) => {
      const msg = (ev as { message?: unknown } | null)?.message;
      this.emit("error", conn.id, { error: typeof msg === "string" ? msg : "websocket error" });
    };
    ws.onclose = (ev) => this.lost(conn, ev.code, ev.reason || "closed by peer", false);
  }

  private onFrame(conn: Conn, data: unknown): void {
    const receiveMs = this.now();
    conn.lastFrameAt = receiveMs;
    const text = typeof data === "string" ? data : Buffer.isBuffer(data) ? data.toString("utf8") : String(data);
    if (!text.startsWith('{"stream"') && text.includes('"id"')) {
      // Control response (e.g. LIST_SUBSCRIPTIONS reply to our ping).
      try {
        const msg = JSON.parse(text) as { id?: unknown };
        if (msg.id !== undefined && msg.id === conn.pingId) {
          this.s.last_ping_rtt_ms = receiveMs - conn.pingSentAt;
          conn.pingId = null;
          return;
        }
        if (typeof msg.id === "number") return;
      } catch {
        // fall through: malformed frames are forwarded and recorded by the collector
      }
    }
    this.s.frames += 1;
    if (!conn.gotData) {
      conn.gotData = true;
      if (conn.role === "candidate") this.promote(conn);
    }
    this.opts.onMessage(text, receiveMs, conn.id);
  }

  private promote(cand: Conn): void {
    const old = this.primary;
    cand.role = "primary";
    this.primary = cand;
    this.candidate = null;
    this.s.rotations += 1;
    this.s.current_conn_id = cand.id;
    this.s.opened_at_ms = cand.openedAt;
    this.s.state = "open";
    if (old) this.shutdown(old, 1000, "rotated");
    this.emit("rotation_completed", cand.id, { retired_conn_id: old?.id ?? null });
  }

  private shutdown(conn: Conn, code: number, reason: string): void {
    conn.ws.onopen = null;
    conn.ws.onmessage = null;
    conn.ws.onerror = null;
    conn.ws.onclose = null;
    try {
      conn.ws.close(code, reason);
    } catch {
      // already closed / still connecting: nothing to do
    }
  }

  /** A connection was lost (closed by peer, timed out, or failed to open). */
  private lost(conn: Conn, code: number, reason: string, closeSocket = true): void {
    if (closeSocket) this.shutdown(conn, Math.min(code, 4000), reason);
    else {
      conn.ws.onopen = null;
      conn.ws.onmessage = null;
      conn.ws.onerror = null;
      conn.ws.onclose = null;
    }
    if (this.stopped) return;
    if (conn === this.candidate) {
      this.candidate = null;
      this.rotationRetryAt = this.now() + 60_000;
      this.emit("rotation_failed", conn.id, { code, reason });
      return;
    }
    if (conn !== this.primary) return;
    const now = this.now();
    this.primary = null;
    this.s.disconnects += 1;
    this.s.last_disconnect_at_ms = now;
    this.s.last_disconnect_reason = `${code} ${reason}`;
    this.s.current_conn_id = null;
    if (conn.openedAt !== null && now - conn.openedAt >= this.backoff.stableMs) this.attempt = 0;
    this.emit("disconnected", conn.id, {
      code,
      reason,
      uptime_ms: conn.openedAt === null ? null : now - conn.openedAt,
    });
    if (this.candidate?.openedAt != null) {
      // A rotation candidate is already open: promote it immediately, no reconnect needed.
      this.promote(this.candidate);
      return;
    }
    this.scheduleReconnect(reason);
  }

  private scheduleReconnect(reason: string): void {
    const delay = backoffDelay(this.attempt, this.backoff, this.random);
    this.attempt += 1;
    this.s.state = "backoff";
    this.emit("reconnect_scheduled", this.nextId, { delay_ms: delay, attempt: this.attempt, reason });
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.stopped) return;
      this.s.reconnects += 1;
      this.open("primary");
    }, delay);
  }

  private tick(): void {
    if (this.stopped) return;
    const now = this.now();
    for (const conn of [this.primary, this.candidate]) {
      if (!conn) continue;
      if (conn.openedAt === null) {
        if (now - conn.createdAt > this.connectTimeoutMs) {
          this.emit("connect_timeout", conn.id, { timeout_ms: this.connectTimeoutMs });
          this.lost(conn, 4001, "connect timeout");
        }
        continue;
      }
      if (now - conn.lastFrameAt > this.idleTimeoutMs) {
        this.emit("idle_timeout", conn.id, { idle_ms: now - conn.lastFrameAt });
        this.lost(conn, 4002, "idle timeout");
        continue;
      }
      if (conn.pingId !== null && now - conn.pingSentAt > this.pongTimeoutMs) {
        this.emit("pong_timeout", conn.id, { timeout_ms: this.pongTimeoutMs });
        this.lost(conn, 4003, "pong timeout");
        continue;
      }
      if (conn.pingId === null && now - conn.lastPingAt >= this.pingIntervalMs) {
        conn.pingId = this.nextPingId++;
        conn.pingSentAt = now;
        conn.lastPingAt = now;
        try {
          conn.ws.send(JSON.stringify({ method: "LIST_SUBSCRIPTIONS", id: conn.pingId }));
        } catch (err) {
          this.lost(conn, 4004, `send failed: ${String(err)}`);
        }
      }
    }
    const p = this.primary;
    if (
      p?.openedAt != null &&
      !this.candidate &&
      now - p.openedAt >= this.rotateAfterMs &&
      now >= this.rotationRetryAt
    ) {
      this.open("candidate");
    }
  }
}
