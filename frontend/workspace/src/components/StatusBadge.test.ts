import { describe, expect, it } from "vitest";
import { sessionStatus } from "./StatusBadge";

const active = {
  running: true,
  stale: false,
  cleanup_confirmed: false,
  state: "Bid working",
  phase: "running",
};
describe("session status evidence", () => {
  it("marks a fresh running quote online", () => {
    expect(sessionStatus(active, false)).toEqual({
      tone: "online",
      label: "Bid",
    });
  });
  it("keeps informational fee states quiet instead of amber", () => {
    for (const state of ["Fees exceed spread", "Fees unavailable", "Risk paused"])
      expect(sessionStatus({ ...active, state }, false).tone).toBe("online");
  });
  it("labels a requested sale only when the ask is actually working", () => {
    const askWorking = [{ ask_price: 0.5, ask_size: 10, bid_price: null, bid_size: 0 }];
    expect(
      sessionStatus(
        {
          ...active,
          phase: "draining",
          exit_requested: true,
          quotes: askWorking,
        },
        false,
      ),
    ).toEqual({ tone: "maintenance", label: "Vente" });
    expect(sessionStatus({ ...active, phase: "draining", state: "Ask working" }, false))
      .toEqual({ tone: "maintenance", label: "Ask" });
    expect(sessionStatus({ ...active, stop_reason: "old low executed $/min" }, false))
      .toEqual({ tone: "online", label: "Bid" });
  });
  it("trusts the worker when it reports a residual instead of a sale", () => {
    expect(
      sessionStatus(
        {
          ...active,
          phase: "draining",
          exit_requested: true,
          state: "Residual dust",
          quotes: [],
        },
        false,
      ),
    ).toEqual({ tone: "degraded", label: "Résidu" });
  });
  it("shows a residue instead of a sale for unsellable dust", () => {
    expect(
      sessionStatus(
        {
          ...active,
          phase: "draining",
          exit_requested: true,
          quotes: [{ ask_price: null, ask_size: 0 }],
          unsellable_qty: 6,
          dust_usd: 4.19,
        },
        false,
      ),
    ).toEqual({ tone: "degraded", label: "Résidu" });
  });
  it("waits for a sale when no ask is working and nothing is dust", () => {
    expect(
      sessionStatus(
        {
          ...active,
          phase: "draining",
          exit_requested: true,
          quotes: [],
        },
        false,
      ),
    ).toEqual({ tone: "maintenance", label: "Attente vente" });
  });
  it("lets workspace and worker staleness override a working bid", () => {
    for (const [session, stale] of [
      [active, true],
      [{ ...active, stale: true }, false],
    ] as const)
      expect(sessionStatus(session, stale)).toEqual({
        tone: "degraded",
        label: "Données retardées",
      });
  });
  it("surfaces a live exchange recovery instead of pretending it trades", () => {
    expect(
      sessionStatus({ ...active, phase: "recovering", state: "Reconciling" }, false),
    ).toEqual({ tone: "degraded", label: "Vérification" });
  });
  it("does not label an unconfirmed stop as stopped", () => {
    expect(
      sessionStatus({ ...active, running: false, phase: "stopped" }, false),
    ).toEqual({ tone: "degraded", label: "Arrêt non confirmé" });
  });
  it("keeps a terminal state while the live stream is delayed", () => {
    expect(
      sessionStatus(
        { ...active, running: false, phase: "stopped" },
        true,
      ),
    ).toEqual({ tone: "degraded", label: "Arrêt non confirmé" });
    expect(
      sessionStatus(
        {
          ...active,
          running: false,
          cleanup_confirmed: true,
          phase: "stopped",
          state: "Bid working",
        },
        true,
      ),
    ).toEqual({ tone: "neutral", label: "Arrêt confirmé" });
  });
  it("treats a verified stop as neutral, not an error", () => {
    expect(
      sessionStatus(
        {
          ...active,
          running: false,
          cleanup_confirmed: true,
          phase: "stopped",
          state: "",
        },
        false,
      ),
    ).toEqual({ tone: "neutral", label: "Arrêt confirmé" });
  });
  it("never marks a failed session online", () => {
    expect(sessionStatus({ ...active, phase: "failed" }, false).tone).toBe(
      "offline",
    );
    expect(sessionStatus({ ...active, phase: "failed", exit_requested: true }, false).tone)
      .toBe("offline");
  });
});
