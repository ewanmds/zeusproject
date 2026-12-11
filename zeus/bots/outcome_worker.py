"""One supervised Outcome market per OS process. Importing never starts a bot."""
import argparse
import os
from pathlib import Path
import threading
import time

from zeus.process_control import ProcessLock, account_key
from zeus.safety import atomic_json, safe_error, supervisor_alive, read_json


def build_config(public, safety_file, stop_file=None, funds_root=None):
    from zeus.bots.worldcup import BotConfig
    market = str(public["market"])
    from zeus.outcome_flow import assert_coin_allowed
    assert_coin_allowed(market)
    if not market.startswith("#") or not market[1:].isdigit():
        raise ValueError("Select one exact Outcome market")
    encoded_side = int(market[1:]) % 10
    if encoded_side not in (0, 1):
        raise ValueError("Unsupported Outcome side")
    side = public.get("outcome_side") or ("yes" if encoded_side == 0 else "no")
    if side not in {"yes", "no"} or (side == "yes") != (encoded_side == 0):
        raise ValueError("Outcome side does not match its exact market coin")
    exec_mode = str(public.get("exec_mode") or "maker").strip().lower()
    if exec_mode != "maker":
        raise ValueError("Outcome sessions are post-only maker only")

    def bounded(name, env_name, default, low, high):
        value = public.get(name)
        if value is None:
            value = os.getenv(env_name)
        if value is None or value == "":
            return default
        return min(high, max(low, float(value)))

    return BotConfig(
        base_url="https://api.hyperliquid.xyz", perp_dex="xyz", live=True,
        symbols=[market], keywords=[], max_symbols=1,
        order_usd=public["order_size_usd"], min_order_usd=public["order_size_usd"], close_min_order_usd=0,
        max_spread_pct=public.get("max_spread_pct") if public.get("max_spread_pct") is not None else public.get("max_spread_bps", 2) / 100,
        max_position_usd=public["max_position_usd"], min_action_interval_sec=0.03,
        stale_sec=1.2, refresh_hz=12, stop_loss_usd=public.get('session_stop_loss_usd', 50), take_profit_usd=0,
        rest_bbo_hz=2, rest_workers=4, rest_max_per_sweep=1, rest_429_backoff_sec=5,
        market_slippage_bps=5, market_cycle_cooldown_sec=0.12,
        account_sync_sec=2,
        account_reconcile_sec=max(10.0, float(public.get("account_reconcile_sec") or 20.0)),
        max_dust_positions=int(public.get("max_dust_positions") or os.getenv("OUTCOME_MAX_DUST_POSITIONS", "6")),
        max_dust_usd=float(public.get("max_dust_usd") or os.getenv("OUTCOME_MAX_DUST_USD", "50")),
        account_address=os.getenv("WALLET_ADDRESS_OUTCOME", "").strip(),
        private_key=os.getenv("PRIVATE_KEY_OUTCOME", "").strip(),
        scan_only=False, worldcup=True, countries=[], outcome_side=side,
        exec_mode="maker", maker_offset_pct=0,
        maker_spread_pct=public.get("maker_spread_pct", 0.005), safety_file=str(safety_file),
        boosted_scales=public.get("boosted_scales"),
        boosted=bool(public.get("boosted")), boosted_fee_bps=public.get("boosted_fee_bps"),
        auto_max_spread_bps=public.get("auto_max_spread_bps", 10) if public.get("selection_mode") == "auto" or public.get("boosted") else None,
        two_sided=public.get("two_sided", False),
        full_size_quotes=public.get("full_size_quotes", public.get("selection_mode") == "auto"),
        outcome_policy=public.get("outcome_policy", "legacy"),
        outcome_entry_cutoff=public.get("outcome_entry_cutoff"),
        auto_group_id=public.get("auto_group_id", ""),
        session_expires_at=public.get('session_expires_at'), target_volume_usd=public.get('target_volume_usd'),
        session_volume_carry=public.get('session_volume_carry', 0),
        signing_root=os.getenv('ZEUS_SIGNING_ROOT') or None,
        market_label=(public.get('auto_selection') or {}).get('name', ''),
        rotation_file=str(Path(stop_file).with_name("drain.json")) if stop_file else None,
        risk_pnl_carry=public.get("rotation_pnl_carry", 0),
        inventory_stop_bps=min(500.0, max(50.0, float(public.get("inventory_stop_bps") or 200))),
        inventory_drain_timeout_sec=min(600.0, max(15.0, float(public.get("inventory_drain_timeout_sec") or 90))),
        inventory_exit_slippage_bps=min(200.0, max(20.0, float(public.get("inventory_exit_slippage_bps") or 50))),
        rotation_taker_enabled=not public.get("boosted") and os.getenv("OUTCOME_ROTATION_TAKER_ENABLED", "").strip() == "1",
        rotation_taker_after_sec=bounded("rotation_taker_after_sec", "OUTCOME_ROTATION_TAKER_AFTER_SEC", 12.0, 3.0, 120.0),
        rotation_taker_max_spread_bps=bounded("rotation_taker_max_spread_bps", "OUTCOME_ROTATION_TAKER_MAX_SPREAD_BPS", 0.3, 0.1, 100.0),
        rotation_taker_slippage_bps=bounded("rotation_taker_slippage_bps", "OUTCOME_ROTATION_TAKER_SLIPPAGE_BPS", 0.0, 0.0, 50.0),
        maker_drain_reprice_min_bps=bounded("maker_drain_reprice_min_bps", "OUTCOME_MAKER_DRAIN_REPRICE_MIN_BPS", 0.0, 0.0, 100.0),
        maker_reprice_min_bps=bounded("maker_reprice_min_bps", "OUTCOME_MAKER_REPRICE_MIN_BPS", 0.0, 0.0, 100.0),
        resume_exit=bool(public.get("resume_exit")),
        resume_trading=bool(public.get("resume_trading")),
        stop_file=str(stop_file) if stop_file else None,
        funds_root=str(funds_root) if funds_root else None,
    )


def run_worker(config_path, bot_factory=None):
    """bot_factory is injectable for offline process/lifecycle tests."""
    runtime = Path(config_path).resolve().parent
    public = read_json(config_path)
    journal = Path(public["safety_file"])
    stop_file, stats_file = runtime / "stop", runtime / "stats.json"
    cfg = build_config(public["config"], journal, stop_file, public["funds_root"])
    if not cfg.account_address or not cfg.private_key:
        raise ValueError("Outcome credentials unavailable in worker environment")
    lock_path = Path(public["locks_root"]) / f"{account_key(cfg.account_address)}-{cfg.symbols[0][1:]}.lock"
    finished = threading.Event()
    bot = None
    started = time.time()
    metadata = read_json(journal)
    telemetry = OutcomeTelemetry(stats_file)
    last_claim_at = last_capture_at = 0.0

    def publish(final=False):
        nonlocal last_claim_at, last_capture_at
        snap = bot.export_dashboard_stats() if bot is not None else {}
        if snap is None:
            return  # never refresh the timestamp of stale data
        lifecycle = bot.safety.snapshot() if bot is not None else metadata
        payload = {**snap, **lifecycle, "session_id": metadata["session_id"],
                    "market": cfg.symbols[0], "pid": os.getpid(), "started": started,
                    "ts": time.time(), "config": public["config"]}
        if bot is not None and not final:
            from zeus.session_targets import finish_reason, market_cutoff_reason
            now = time.time()
            reason = finish_reason(public['config'], snap.get('volume_usd'), now)
            cutoff = market_cutoff_reason(cfg.outcome_entry_cutoff, now)
            drain = runtime/'drain.json'
            if (reason or cutoff) and not drain.exists():
                rotate = bool(cutoff and not reason and cfg.auto_group_id and public['config'].get('auto_rotate', True))
                atomic_json(drain, {'requested_at': now, 'reason': reason or cutoff,
                                    'session_finished': not rotate, 'recover_auto': rotate})
                bot.wake.set()
        funds = getattr(bot, "funds", None)
        if funds is not None and cfg.auto_group_id and (final or time.monotonic() - last_claim_at >= 4):
            last_claim_at = time.monotonic()
            try:
                funds.opening_claim(cfg.auto_group_id, cfg.order_usd if not final and snap.get('first_opening_wait') else 0)
            except OSError:
                pass  # Claim telemetry must never delay Stop or final accounting.
        if cfg.auto_group_id and os.getenv("ZEUS_OUTCOME_CAPTURE") and (final or time.monotonic() - last_capture_at >= 4):
            from zeus.outcome_experiment import capture_event
            last_capture_at = time.monotonic()
            drain_path = runtime / "drain.json"
            try:
                drain = read_json(drain_path) if drain_path.exists() else {}
            except (OSError, ValueError):
                drain = {}
            started_drain = drain.get("requested_at") if drain.get("reason", "").startswith("low executed") else None
            capture_event("session", cfg.symbols[0], {
                "session": metadata["session_id"], "group": cfg.auto_group_id, "policy": cfg.outcome_policy,
                "nominal": cfg.order_usd, "cap": cfg.max_position_usd,
                "phase": lifecycle.get("phase"), "reason": snap.get("blocked_reason"),
                "action": snap.get("last_action"), "shadow": snap.get("adaptive_shadow"),
                "shadow_market": public["config"].get("shadow_market"),
                "rotation_requested": bool(started_drain),
                "drain_duration": max(0, time.time() - started_drain)
                    if final and started_drain and lifecycle.get("cleanup_confirmed") else None,
                "residual": bool(final and getattr(bot.safety, "metadata", {}).get("residual_dust")),
            })
        return telemetry.final(payload) if final else telemetry.write(payload)

    def monitor():
        while not finished.wait(0.25):
            if bot is not None:
                if stop_file.exists():
                    getattr(bot, 'request_user_stop', bot.request_stop)()
                elif not supervisor_alive():
                    bot.request_stop()
                try:
                    publish()
                except Exception:
                    # UI telemetry only. A transient Windows write failure must
                    # not stop trading or fabricate a fresh timestamp; the
                    # supervisor reports the old sample as delayed instead.
                    pass

    watcher = None
    instance_lock = ProcessLock(lock_path, timeout=0)
    acquired = False
    try:
        instance_lock.__enter__()
        acquired = True
        if bot_factory is None:
            from zeus.bots.worldcup import HyperliquidSpreadBot
            bot_factory = HyperliquidSpreadBot
        atomic_json(journal, {**metadata, "pid": os.getpid()})
        publish()
        # Constructor may block on API reads. The persisted stop file is
        # checked by the execution gate, including before its first order.
        bot = bot_factory(cfg)
        watcher = threading.Thread(target=monitor, daemon=True)
        watcher.start()
        if metadata.get('manual_taker_close_requested'):
            bot.safety.request_manual_taker_stop()
        elif stop_file.exists():
            getattr(bot, 'request_user_stop', bot.request_stop)()
        elif not supervisor_alive():
            bot.request_stop()
        else:
            bot.run()
    except BaseException as exc:
        if bot is not None:
            bot.safety.fail(exc)
        else:
            metadata.update(phase="failed", error=safe_error(exc), cleanup_confirmed=False, can_start=False)
            atomic_json(journal, {**metadata, "pid": os.getpid(), "ts": time.time()})
    finally:
        try:
            try:
                if bot is not None:
                    bot.shutdown()
            finally:
                finished.set()
                if watcher:
                    watcher.join(2)
                publish(final=True)
        finally:
            if acquired:
                instance_lock.__exit__(None, None, None)
    return 0 if bot is not None and bot.safety.cleanup_confirmed else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    return run_worker(args.config)

# --- merged from outcome_telemetry.py ---

"""Bounded retries for UI snapshots only. Durable risk journals stay strict."""
import time
from zeus.safety import atomic_json


class OutcomeTelemetry:
    def __init__(self, path, *, grace=5, publish=atomic_json, clock=time.monotonic, sleep=time.sleep):
        self.path, self.grace, self.publish = path, grace, publish
        self.clock, self.sleep = clock, sleep
        self.failed_since = None
        self.retries = 0

    def write(self, data):
        try:
            self.publish(self.path, {**data, 'telemetry_write_retries': self.retries})
        except PermissionError:
            self.retries += 1
            now = self.clock()
            if self.failed_since is None:
                self.failed_since = now
            if now-self.failed_since >= self.grace:
                raise
            return False  # Keep the last valid file and its original timestamp.
        self.failed_since = None
        return True

    def final(self, data, timeout=2):
        until = self.clock()+timeout
        while True:
            try:
                self.publish(self.path, {**data, 'telemetry_write_retries': self.retries})
                self.failed_since = None
                return True
            except PermissionError:
                self.retries += 1
                if self.clock() >= until:
                    raise
                self.sleep(min(.1, max(0, until-self.clock())))


if __name__ == "__main__":
    raise SystemExit(main())
