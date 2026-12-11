import { useEffect, useState } from "react";
import { Icon, Empty } from "../ui";
import { api, usd, clock } from "../data";
import { SegmentedControl } from "../components/SegmentedControl";
import { StatusBadge, sessionStatus } from "../components/StatusBadge";
import { StatsGrid, Skeleton, InlineAlert } from "../components/feedback";
import { RichPopover } from "../components/fields";
import { ViewSwitch } from "../components/ViewSwitch";
import { DataTable } from "../components/DataTable";
import { SessionProgress } from "../components/SessionProgress";
import {
  canResumeMakerExit,
  canResumeTrading,
  resumeExitMessage,
  resumeTradingMessage,
} from "../presentation/stop";
import type { Session, Snapshot } from "../types";
import type { SessionsProps } from "../viewTypes";
export function SessionsView({
  owner,
  metrics,
  stale,
  filtered,
  filter,
  setFilter,
  now,
  w,
  navigate,
  setStop,
  setSelected,
  setNotice,
  setWalletModal,
  stopError,
}: SessionsProps) {
  const [preference, setPreference] = useState<{
    owner?: string;
    compact: boolean;
  }>({ compact: false });
  const [checking, setChecking] = useState<string | null>(null);
  const [error, setError] = useState<{ id: string; message: string } | null>(
    null,
  );
  const [resuming, setResuming] = useState<string | null>(null);
  useEffect(() => {
    let compact = false;
    try {
      compact =
        !!owner && localStorage.getItem("zeus-ui-compact:" + owner) === "true";
    } catch {}
    setPreference({ owner, compact });
    setError(null);
    setChecking(null);
  }, [owner]);
  const compact = preference.owner === owner && preference.compact;
  // Aggregate known values even while one session is still starting. A single
  // incomplete row must not blank the whole account summary.
  const activeRows = w.snapshot?.sessions.filter((s) => s.running) || [];
  const activeAutoCount = w.snapshot?.sessions.filter((s) => s.auto_active).length ?? 0;
  const known = (field: "volume_usd" | "net_pnl" | "fees" | "fills") => {
    const values = activeRows
      .map((s) => s[field])
      .filter((v): v is number => typeof v === "number" && Number.isFinite(v));
    return values.length ? values.reduce((a, b) => a + b, 0) : null;
  };
  const volume =
    typeof metrics?.volume_usd === "number" &&
    Number.isFinite(metrics.volume_usd)
      ? metrics.volume_usd
      : known("volume_usd");
  const net =
    typeof metrics?.net_pnl === "number" && Number.isFinite(metrics.net_pnl)
      ? metrics.net_pnl
      : known("net_pnl");
  const fills =
    typeof metrics?.fills === "number" && Number.isFinite(metrics.fills)
      ? metrics.fills
      : known("fills");
  const cost =
    typeof metrics?.cost_per_1m === "number" &&
    Number.isFinite(metrics.cost_per_1m)
      ? metrics.cost_per_1m
      : volume && net != null
        ? (-net * 1e6) / volume
        : null;
  const toggleCompact = (value: boolean) => {
    setPreference({ owner, compact: value });
    if (owner)
      try {
        localStorage.setItem("zeus-ui-compact:" + owner, String(value));
      } catch {}
  };
  const resume = async (s: Session, mode: "exit" | "trading") => {
    if (resuming) return;
    const key = s.id + ":" + mode;
    setResuming(key);
    setError(null);
    try {
      const snapshot = await api<Snapshot>(
        "/sessions/" +
          encodeURIComponent(s.id) +
          (mode === "exit" ? "/resume-exit" : "/resume"),
        {},
      );
      w.applySnapshot(snapshot);
      const resolution =
        mode === "exit"
          ? resumeExitMessage(snapshot, s.id)
          : resumeTradingMessage(snapshot, s.id);
      setNotice(resolution.message);
      w.refresh();
    } catch (e: any) {
      setError({ id: s.id, message: e.message });
    } finally {
      setResuming(null);
    }
  };
  const actions = (s: Session) => (
    <div className="row-actions">
      <button className="button subtle" onClick={() => setSelected(s)}>
        Détails
        <Icon name="arrow" size={14} />
      </button>
      {s.running ? (
        <button className="button danger small" onClick={() => setStop(s)}>
          <Icon name="stop" size={13} />
          Arrêter
        </button>
      ) : !s.cleanup_confirmed ? (
        <div className="row-actions">
          <button className="button danger small" onClick={() => setStop(s)}>
            Arrêter et clôturer
          </button>
          <button
            className="button secondary small"
            disabled={!!checking}
            aria-busy={checking === s.id || undefined}
            onClick={async () => {
              setChecking(s.id);
              setError(null);
              try {
                const state = await api<{
                  unresolved?: string[];
                  can_start?: boolean;
                  journal_error?: string;
                }>("/reconcile", {});
                if (state.can_start) {
                  w.refresh();
                } else {
                  // The endpoint returns the exact sessions it could not
                  // confirm; surfacing them is the whole point of the action.
                  const detail =
                    (state.unresolved && state.unresolved.length
                      ? state.unresolved.join(", ")
                      : "") ||
                    state.journal_error ||
                    "vérifiez la session manuellement.";
                  setError({ id: s.id, message: "Arrêt non confirmé : " + detail });
                }
              } catch (e: any) {
                setError({ id: s.id, message: e.message });
              } finally {
                setChecking(null);
              }
            }}
          >
            {checking === s.id ? "Vérification…" : "Vérifier l’arrêt"}
          </button>
          {canResumeMakerExit(s) && (
            <button
              className="button secondary small"
              disabled={!!resuming}
              aria-busy={resuming === s.id + ":exit" || undefined}
              onClick={() => resume(s, "exit")}
            >
              {resuming === s.id + ":exit"
                ? "Reprise…"
                : "Relancer la clôture"}
            </button>
          )}
          {canResumeTrading(s) && (
            <button
              className="button secondary small"
              disabled={!!resuming}
              aria-busy={resuming === s.id + ":trading" || undefined}
              onClick={() => resume(s, "trading")}
            >
              {resuming === s.id + ":trading"
                ? "Reprise…"
                : "Reprendre le trading"}
            </button>
          )}
        </div>
      ) : null}
    </div>
  );
  const budget = (s: Session) => (
    <>
      {usd(s.config.order_size_usd ?? s.config.order_usd)} / ordre
      {s.kind === "outcome" && s.config.max_position_usd != null &&
        " · plafond " + usd(s.config.max_position_usd)}
    </>
  );
  const exitLabel = (s: Session) =>
    s.exit_state === "residual" ? "Reliquat confirmé" :
    s.exit_state === "flat" ? "À plat" : "";
  return (
    <>
      <div className="page-heading">
        <div>
          <h1>Vos sessions.</h1>
        </div>
        <button
          className="button primary compact"
          onClick={() => navigate("run")}
        >
          <Icon name="run" size={16} />
          Nouvelle session
        </button>
      </div>
      {stopError && <InlineAlert>{stopError}</InlineAlert>}
      {owner ? (
        <>
          {!w.snapshot ? (
            <Skeleton />
          ) : (
            <StatsGrid
              items={[
                {
                  label: "Volume exécuté",
                  value: usd(volume),
                  icon: "chart",
                  help: (
                    <RichPopover label="Volume exécuté">
                      Somme des sessions actives dont les données sont
                      disponibles. Une session encore en démarrage est exclue
                      du total au lieu de le masquer.
                    </RichPopover>
                  ),
                },
                {
                  label: "PnL réalisé net",
                  value: usd(net),
                  icon: "target",
                  negative: (net ?? 0) < 0,
                },
                {
                  label: "Fills",
                  value: fills ?? "—",
                  icon: "auto",
                },
                {
                  label: "Coût / 1M",
                  value: usd(cost),
                  icon: "info",
                  help: (
                    <RichPopover label="Coût par million">
                      PnL réalisé net négatif rapporté au volume exécuté,
                      multiplié par un million. Les positions ouvertes ne sont
                      pas incluses.
                    </RichPopover>
                  ),
                },
              ]}
            />
          )}
          <div className="list-toolbar">
            <SegmentedControl
              label="Afficher les sessions"
              value={filter}
              options={[
                { value: "active", label: "En cours" },
                { value: "closed", label: "Terminées" },
                { value: "all", label: "Toutes" },
              ]}
              onValueChange={setFilter}
            />
            <ViewSwitch checked={compact} onChange={toggleCompact} />
            <span>
              {filtered.length} session{filtered.length > 1 ? "s" : ""}
              {activeAutoCount > 0 &&
                ` · ${activeAutoCount} groupe${activeAutoCount === 1 ? "" : "s"} Auto actif${activeAutoCount === 1 ? "" : "s"}`}
            </span>
          </div>
          {filtered.length ? (
            compact ? (
              <div className="panel compact-sessions">
                <DataTable<Session>
                  rows={filtered}
                  rowKey={(s) => s.id}
                  caption="Sessions du compte connecté"
                  columns={[
                    {
                      id: "name",
                      label: "Marché",
                      render: (s) => (
                        <>
                          <strong>{s.name}</strong>
                          {s.kind === "outcome" && <div>{budget(s)}</div>}
                        </>
                      ),
                      sort: (s) => s.name,
                    },
                    {
                      id: "rank",
                      label: "#",
                      render: (s) =>
                        s.rank != null ? (
                          <span className="scanner-rank">#{s.rank}</span>
                        ) : (
                          "—"
                        ),
                      sort: (s) => s.rank ?? 9999,
                    },
                    {
                      id: "state",
                      label: "État",
                      render: (s) => (
                        <>
                          <StatusBadge tone={sessionStatus(s, stale).tone}>
                            {sessionStatus(s, stale).label}
                          </StatusBadge>
                          {(exitLabel(s) || s.reason) &&
                            <div>{[exitLabel(s), s.reason].filter(Boolean).join(" · ")}</div>}
                        </>
                      ),
                    },
                    {
                      id: "volume",
                      label: "Volume",
                      render: (s) => usd(s.volume_usd),
                      sort: (s) => s.volume_usd,
                    },
                    {
                      id: "fills",
                      label: "Fills",
                      render: (s) => s.fills ?? "—",
                      sort: (s) => s.fills,
                    },
                    {
                      id: "cost",
                      label: "Coût / 1M",
                      render: (s) => usd(s.cost_per_1m),
                      sort: (s) => s.cost_per_1m,
                    },
                    { id: "actions", label: "Actions", render: actions },
                  ]}
                />
                {error && <InlineAlert>{error.message}</InlineAlert>}
              </div>
            ) : (
              <div className="session-list">
                {filtered.map((s) => {
                  const status = sessionStatus(s, stale);
                  return (
                    <article
                      className={
                        "panel session-card " +
                        (status.tone === "online" ? "is-running" : "")
                      }
                      key={s.id}
                    >
                      <div className="session-card-head">
                        <div className="session-title">
                          <span className="session-symbol">
                            <Icon
                              name={
                                s.strategy === "outcome"
                                  ? "auto"
                                  : s.strategy === "mid"
                                    ? "target"
                                    : "book"
                              }
                              size={22}
                            />
                          </span>
                          <div>
                            <div className="session-tags">
                              <span>
                                {s.strategy === "outcome"
                                  ? s.config.boosted ? "OUTCOME BOOSTED" : "AUTO OUTCOME"
                                  : s.strategy.toUpperCase()}
                              </span>
                              <span>Maker</span>
                              {s.rank != null && (
                                <span
                                  className="session-rank"
                                  title={`Classement volume actuel : #${s.rank}`}
                                >
                                  #{s.rank}
                                </span>
                              )}
                              {s.best_rank != null &&
                                s.rank != null &&
                                s.best_rank < s.rank && (
                                  <span
                                    className="session-best"
                                    title={`Meilleur marché libre : #${s.best_rank} (${s.best_market ?? ""})`}
                                  >
                                    → #{s.best_rank}
                                  </span>
                                )}
                            </div>
                            <h2>
                              {s.name}
                              {s.config.outcome_side && (
                                <small>
                                  {" "}
                                  ·{" "}
                                  {s.config.outcome_side === "yes"
                                    ? "Yes"
                                    : "No"}
                                </small>
                              )}
                            </h2>
                          </div>
                        </div>
                        <StatusBadge tone={status.tone}>
                          {status.label}
                        </StatusBadge>
                      </div>
                      <div className="session-metrics">
                        <div>
                          <span>Volume</span>
                          <strong>{usd(s.volume_usd)}</strong>
                        </div>
                        <div>
                          <span>Fills</span>
                          <strong>{s.fills ?? "—"}</strong>
                        </div>
                        <div>
                          <span>Net réalisé</span>
                          <strong
                            className={
                              s.net_pnl != null && s.net_pnl < 0
                                ? "negative"
                                : s.net_pnl != null && s.net_pnl > 0
                                  ? "positive"
                                  : ""
                            }
                          >
                            {usd(s.net_pnl)}
                          </strong>
                        </div>
                        <div>
                          <span>Durée</span>
                          <strong>
                            {clock(
                              s.duration_sec +
                                (s.running && !stale && !s.stale
                                  ? Math.max(0, now - w.received) / 1000
                                  : 0),
                            )}
                          </strong>
                        </div>
                      </div>
                      <SessionProgress
                        session={s}
                        stale={stale && s.running}
                        extraSeconds={Math.max(0, now - w.received) / 1000}
                      />
                      <div className="session-footer">
                        <span>
                          {budget(s)}
                          {s.rotations > 0 &&
                            " · " + s.rotations + " rotations"}
                        </span>
                        {actions(s)}
                      </div>
                      {(s.reason || exitLabel(s)) && (
                        <p className="session-reason">
                          <Icon name="info" size={14} />
                          {[exitLabel(s), s.reason].filter(Boolean).join(" · ")}
                          {(s.unsellable_qty ?? 0) > 0 &&
                            s.dust_usd != null &&
                            !/résidu/i.test(s.reason || "") && (
                              <>
                                {" · résidu "}
                                {s.unsellable_qty} token(s) ({usd(s.dust_usd)})
                                sous le minimum $10 : aucun ordre possible
                              </>
                            )}
                        </p>
                      )}
                      {error?.id === s.id && (
                        <InlineAlert>{error.message}</InlineAlert>
                      )}
                    </article>
                  );
                })}
              </div>
            )
          ) : !w.snapshot ? (
            <p className="hint">Vérification des sessions…</p>
          ) : (
            <Empty
              title={
                filter === "active"
                  ? "Tout est prêt pour commencer."
                  : "Aucune session ici."
              }
              text={
                filter === "active"
                  ? "Vos sessions apparaîtront ici dès leur lancement."
                  : "Les sessions vérifiées restent accessibles dans cet espace."
              }
              action={
                <button
                  className="button secondary"
                  onClick={() => navigate("run")}
                >
                  Préparer une session
                  <Icon name="arrow" size={16} />
                </button>
              }
            />
          )}
        </>
      ) : (
        <Empty
          icon="wallet"
          title="Votre activité, au même endroit."
          text="Connectez votre wallet pour retrouver vos sessions et leurs résultats."
          action={
            <button
              className="button primary"
              onClick={() => setWalletModal(true)}
            >
              Connecter mon wallet
            </button>
          }
        />
      )}
    </>
  );
}
