import { describe, it, expect, vi, afterEach } from "vitest";
import {
  SnapshotStore,
  usd,
  clock,
  day,
  api,
  setCSRF,
  invalidateIdentity,
  workspaceSocketUrl,
} from "./data";
import type { Snapshot } from "./types";
const frame = (
  revision: number,
  owner = "a",
  source_id = "server-a",
  published_at = 100,
) =>
  ({
    type: "workspace",
    owner,
    source_id,
    revision,
    published_at,
    sessions: [],
    metrics: {},
  }) as unknown as Snapshot;
afterEach(() => vi.unstubAllGlobals());
describe("cross-origin workspace socket", () => {
  it("uses the configured public WSS origin and ticket", () => {
    expect(
      workspaceSocketUrl(
        { ws_origin: "https://3-113-242-142.sslip.io" },
        "https://zeusproject.vercel.app",
        "ticket-1",
      ),
    ).toBe("wss://3-113-242-142.sslip.io/api/v2/ws?ticket=ticket-1");
  });
  it("never retries a same-origin Vercel socket", () => {
    expect(
      workspaceSocketUrl(
        { ws_origin: "https://zeusproject.vercel.app" },
        "https://zeusproject.vercel.app",
        "ticket-1",
      ),
    ).toBeNull();
    expect(
      workspaceSocketUrl({}, "https://zeusproject.vercel.app", "ticket-1"),
    ).toBeNull();
  });
  it("keeps the local development proxy socket", () => {
    expect(
      workspaceSocketUrl(
        { ws_origin: "http://127.0.0.1:5173" },
        "http://127.0.0.1:5173",
        "ticket-1",
      ),
    ).toBe("ws://127.0.0.1:5173/api/v2/ws?ticket=ticket-1");
  });
});
describe("tenant snapshots", () => {
  it("rejects other wallets and out-of-order frames", () => {
    const s = new SnapshotStore("a");
    expect(s.accept(frame(3))).toBe(true);
    expect(s.accept(frame(4, "b"))).toBe(false);
    expect(s.accept(frame(2))).toBe(false);
    expect(s.current?.revision).toBe(3);
  });
  it("retires old server streams after restart", () => {
    const s = new SnapshotStore("a");
    s.accept(frame(5));
    expect(s.accept(frame(1, "a", "server-b", 101))).toBe(true);
    expect(s.accept(frame(9, "a", "server-a", 102))).toBe(false);
  });
  it("does not refresh the connection timestamp for a repeated snapshot", () => {
    const s = new SnapshotStore("a");
    const clock = vi.spyOn(Date, "now").mockReturnValue(1000);
    try {
      expect(s.accept(frame(3))).toBe(true);
      clock.mockReturnValue(9000);
      expect(s.accept(frame(3))).toBe(false);
      expect(s.received).toBe(1000);
      expect(s.accept(frame(4))).toBe(true);
      expect(s.received).toBe(9000);
    } finally {
      clock.mockRestore();
    }
  });
  it("recognizes socket frames overtaken by polling without overwriting data", () => {
    const s = new SnapshotStore("a");
    expect(s.accept(frame(4))).toBe(true);
    expect(s.fromCurrentSource(frame(3))).toBe(true);
    expect(s.accept(frame(3))).toBe(false);
    expect(s.current?.revision).toBe(4);
    expect(s.fromCurrentSource(frame(4, "b"))).toBe(false);
    expect(s.fromCurrentSource(frame(4, "a", "old-server"))).toBe(false);
  });
  it("never accepts an older server timestamp", () => {
    const s = new SnapshotStore("a");
    s.accept(frame(5));
    expect(s.accept(frame(1, "a", "server-b", 90))).toBe(false);
  });
  it("rejects nonfinite stream metadata", () => {
    const s = new SnapshotStore("a");
    expect(s.accept(frame(NaN))).toBe(false);
  });
});
describe("identity boundary", () => {
  it("discards a late API response after wallet change", async () => {
    let finish: (v: unknown) => void = () => {};
    vi.stubGlobal("fetch", () => new Promise((r) => (finish = r)));
    setCSRF("a");
    const request = api("/account");
    invalidateIdentity();
    setCSRF("b");
    finish({ ok: true, text: async () => JSON.stringify({ privateAccount: "a" }) });
    await expect(request).rejects.toMatchObject({ name: "AbortError" });
  });
  it("turns a plain-text server error into a readable APIError", async () => {
    vi.stubGlobal("fetch", async () => ({
      ok: false,
      status: 500,
      text: async () => "Internal Server Error",
    }));
    await expect(api("/account")).rejects.toMatchObject({
      status: 500,
      message: "Erreur serveur (500). Réessayez.",
    });
  });
  it("does not retry a failed financial command", async () => {
    const fetch = vi.fn().mockRejectedValue(new Error("timeout"));
    vi.stubGlobal("fetch", fetch);
    await expect(api("/sessions", {})).rejects.toThrow();
    expect(fetch).toHaveBeenCalledTimes(1);
  });
});
describe("financial display", () => {
  it("distinguishes unknown, zero and small losses", () => {
    expect(usd(null)).toBe("—");
    expect(usd(0)).toBe("$0.00");
    expect(usd(-0.0048)).toContain("0.0048");
    expect(clock(125)).toBe("00:02:05");
  });
  it("renders an agent expiry as a short day", () => {
    expect(day(null)).toBe("—");
    expect(day(0)).toBe("—");
    expect(day(NaN)).toBe("—");
    expect(day(Date.UTC(2026, 0, 15, 12) / 1000)).toMatch(/janv/);
  });
});
