#!/usr/bin/env python3
"""
Hyperliquid HIP spread-volume bot.

Default mode is DRY-RUN. Add --live only when you really want to send orders.

What it does:
  - discovers HIP-4 World Cup outcome markets from country names or slugs
  - subscribes to real-time BBO over the Hyperliquid SDK websocket
  - buys the selected Yes/No spot token when flat
  - sells that same spot token when inventory is positive
  - shows a terminal dashboard with PnL, volume, PnL/min and PnL per $1M

Install deps if needed:
  pip install hyperliquid-python-sdk eth-account rich python-dotenv
"""

from __future__ import annotations

from zeus import PROJECT_ROOT
from zeus.builder import outcome_builder
from zeus.safety import SafetyLatch, GuardedExchange, account_snapshot, finite, confirmed_client_order, safe_error, supervisor_alive, atomic_json, read_json, SubmissionSkipped
from zeus.network import retry_read, StartupReadCancelled
from contextlib import nullcontext

import argparse
import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
import os
import signal
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import deque
from zeus.outcome_experiment import capture_event
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests


class RateLimited(Exception):
    retryable = True

    def __init__(self, message="", retry_after=0.0):
        super().__init__(message)
        self.retry_after = float(retry_after or 0.0)


_INFO_BACKOFF_LOCK = threading.Lock()
_INFO_BACKOFF_UNTIL = 0.0
_INFO_BACKOFF_SEC = 0.0

try:
    from hyperliquid.exchange import Exchange
    from hyperliquid.info import Info
    from hyperliquid.utils import constants
except Exception as exc:  # pragma: no cover - startup guard
    raise SystemExit(
        "Missing Hyperliquid SDK. Run: pip install hyperliquid-python-sdk eth-account\n"
        f"Import error: {exc}"
    )

# The pinned SDK knows userEvents/userFills/orderUpdates but silently drops
# spotState/openOrders frames because its identifier table lacks them. Teach
# the existing connection these two channels; no second websocket is opened.
try:
    from hyperliquid import websocket_manager as _sdk_ws

    _sdk_subscription_id = getattr(_sdk_ws, "subscription_to_identifier", None)
    _sdk_message_id = getattr(_sdk_ws, "ws_msg_to_identifier", None)

    if _sdk_subscription_id and _sdk_message_id:
        def _subscription_identifier(subscription):
            if isinstance(subscription, dict):
                if subscription.get("type") == "spotState":
                    return "spotState:" + str(subscription.get("user", "")).lower()
                if subscription.get("type") == "openOrders":
                    return "openOrders:%s:%s" % (
                        subscription.get("dex", ""),
                        str(subscription.get("user", "")).lower())
            return _sdk_subscription_id(subscription)

        def _message_identifier(message):
            if isinstance(message, dict):
                channel = message.get("channel")
                data = message.get("data") or {}
                if channel == "spotState" and isinstance(data, dict):
                    return "spotState:" + str(data.get("user", "")).lower()
                if channel == "openOrders" and isinstance(data, dict):
                    return "openOrders:%s:%s" % (
                        data.get("dex", ""), str(data.get("user", "")).lower())
            return _sdk_message_id(message)

        _sdk_ws.subscription_to_identifier = _subscription_identifier
        _sdk_ws.ws_msg_to_identifier = _message_identifier
except Exception:
    pass

try:
    from rich import box
    from rich.align import Align
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
except Exception as exc:  # pragma: no cover - startup guard
    raise SystemExit(f"Missing Rich dashboard dependency. Run: pip install rich\nImport error: {exc}")


DEFAULT_KEYWORDS = "WORLD,CUP,2026,CHAMPION,WINNER"
DEFAULT_MAX_SPREAD_PCT = 0.020  # percent. 0.020% = 2 bps.
DEFAULT_WORLDCUP_COUNTRIES = "ALL"
WORLDCUP_DESCRIPTION_NEEDLE = "officially declared the 2026 FIFA World Cup champion"
OUTCOME_ASSET_OFFSET = 100_000_000


def load_dotenv_light(path: str = str(PROJECT_ROOT / ".env")) -> None:
    """Tiny .env loader so the bot does not require python-dotenv."""
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                os.environ.setdefault(key, value)
    except Exception:
        return


def parse_csv(value: str) -> List[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def slugify(value: str) -> str:
    text = unicodedata.normalize("NFKD", value)
    text = text.encode("ascii", "ignore").decode("ascii")
    chars = []
    prev_dash = False
    for ch in text.lower():
        if ch.isalnum():
            chars.append(ch)
            prev_dash = False
        elif not prev_dash:
            chars.append("-")
            prev_dash = True
    return "".join(chars).strip("-")


def worldcup_slug(country: str, side: str) -> str:
    return f"2026-world-cup-champion-{slugify(country)}-{side.lower()}"


def parse_worldcup_slug(symbol: str) -> Tuple[Optional[str], Optional[str]]:
    raw = symbol.strip().lower()
    prefix = "2026-world-cup-champion-"
    if not raw.startswith(prefix):
        return None, None
    tail = raw[len(prefix):]
    for side in ("yes", "no"):
        suffix = f"-{side}"
        if tail.endswith(suffix):
            return tail[: -len(suffix)], side
    return tail, None


def outcome_coin(outcome_id: int, side: int) -> str:
    return f"#{outcome_id * 10 + side}"


def outcome_balance_coin(outcome_id: int, side: int) -> str:
    return f"+{outcome_id * 10 + side}"


def outcome_asset_id(outcome_id: int, side: int) -> int:
    return OUTCOME_ASSET_OFFSET + outcome_id * 10 + side


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def now_ms() -> int:
    return int(time.time() * 1000)


def fmt_usd(value: float) -> str:
    if abs(value) >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    if abs(value) >= 1_000:
        return f"${value / 1_000:.1f}k"
    if abs(value) >= 10:
        return f"${value:.2f}"
    return f"${value:.4f}"


def fmt_age(ts: float) -> str:
    if ts <= 0:
        return "--"
    age = max(0.0, time.time() - ts)
    if age < 1:
        return f"{age * 1000:.0f}ms"
    return f"{age:.1f}s"


def coin_matches(symbol: str, coin: Optional[str]) -> bool:
    if not symbol or not coin:
        return False
    return coin == symbol or symbol.endswith(":" + coin) or coin.endswith(":" + symbol)


def round_size(size: float, sz_decimals: int) -> float:
    if size <= 0:
        return 0.0
    factor = 10 ** max(0, sz_decimals)
    return math.floor(size * factor) / factor


# The venue rejects any order whose notional is below $10. Outcome tokens are
# whole-token (sz_decimals=0), so a small residual can be impossible to sell.
EXCHANGE_MIN_ORDER_USD = 10.0
OUTCOME_MAX_PRICE = 0.99999
UNSELLABLE_TOKENS_WITHOUT_MARK = 10  # 10 * OUTCOME_MAX_PRICE < $10
RESIDUAL_ASK_GRACE_SEC = 90.0
RESIDUAL_ASK_TOUCH_GRACE_SEC = 300.0
OUTCOME_WS_BOOK_MAX_AGE_SEC = 3.0
OUTCOME_FAST_REPRICE_GAP_BPS = 5.0


def round_px_wire(px: float) -> float:
    """Keep floats acceptable to hyperliquid.utils.signing.float_to_wire."""
    return float(f"{px:.8f}")


def round_outcome_buy_px(px: float) -> float:
    return round_outcome_px(px, ROUND_CEILING)


def round_outcome_sell_px(px: float) -> float:
    return round_outcome_px(px, ROUND_FLOOR)


def round_outcome_px(px: float, direction) -> float:
    """Spot precision: five significant figures, at most eight decimals.

    The caller chooses rounding direction (passive buys use FLOOR). Preserve
    five-decimal touches such as 0.34833 and finer ticks at lower prices.
    """
    if not math.isfinite(px) or px <= 0:
        raise ValueError("Outcome price must be finite and positive")
    value = min(Decimal("0.99999"), max(Decimal("0.00000001"), Decimal(str(px))))
    tick = Decimal(1).scaleb(max(-8, value.adjusted() - 4))
    # Remove arithmetic noise below a billionth of a tick, not a price step.
    noise = tick * Decimal("0.000000001")
    value += -noise if direction == ROUND_CEILING else noise
    return float(value.quantize(tick, rounding=direction))


@dataclass
class BotConfig:
    base_url: str
    perp_dex: str
    live: bool
    symbols: List[str]
    keywords: List[str]
    max_symbols: int
    order_usd: float
    min_order_usd: float
    close_min_order_usd: float
    max_spread_pct: float
    max_position_usd: float
    min_action_interval_sec: float
    stale_sec: float
    refresh_hz: float
    stop_loss_usd: float
    take_profit_usd: float
    rest_bbo_hz: float
    rest_workers: int
    rest_max_per_sweep: int
    rest_429_backoff_sec: float
    market_slippage_bps: float
    market_cycle_cooldown_sec: float
    account_sync_sec: float
    account_address: str
    private_key: str
    scan_only: bool
    worldcup: bool
    countries: List[str]
    outcome_side: str
    exec_mode: str = "maker"   # Outcome sessions are always post-only.
    maker_offset_pct: float = 0.0  # % derrière le touch, même convention que max_spread_pct (0.02 = 0.02%)
    maker_opening_rest_sec: float = 2.0  # Preserve opening queue; risk pulls/exits bypass.
    maker_requote_delay_sec: float = .05  # Confirmed normal cancels still require fresh account reconciliation.
    maker_reprice_confirm_sec: float = .25  # Ignore brief passive-price flicker; risk pulls bypass.
    maker_reprice_min_bps: float = 0.0  # Volume mode: reprice on any adverse tick.
    maker_drain_reprice_min_bps: float = 0.0  # Exit asks also follow the touch; taker keeps the spread cap.
    maker_spread_pct: Optional[float] = None  # Total quote spread in percent; None keeps CLI offset pricing.
    boosted: bool = False
    boosted_fee_bps: Optional[float] = None
    boosted_scales: Optional[tuple] = None
    auto_max_spread_bps: Optional[float] = None
    two_sided: bool = False
    full_size_quotes: bool = False
    outcome_policy: str = "legacy"
    outcome_entry_cutoff: Optional[float] = None
    auto_group_id: str = ""
    session_expires_at: Optional[float] = None
    target_volume_usd: Optional[float] = None
    session_volume_carry: float = 0
    signing_root: Optional[str] = None
    market_label: str = ""
    rotation_file: Optional[str] = None
    risk_pnl_carry: float = 0.0
    # Outcome risk guards stop purchases and drain inventory maker-first. The
    # only automatic crossing path is the bounded low-fill rotation assist.
    resume_exit: bool = False
    resume_trading: bool = False
    inventory_stop_bps: float = 200.0
    inventory_drain_timeout_sec: float = 90.0
    inventory_exit_slippage_bps: float = 50.0
    # A low-fill Auto rotation may cross the spread once the passive drain
    # has had a fair chance and the book is tight. The default is one displayed
    # tick (0.003% at typical outcome prices); wider books stay maker-only.
    rotation_taker_enabled: bool = False
    rotation_taker_after_sec: float = 12.0
    rotation_taker_max_spread_bps: float = 0.3
    rotation_taker_slippage_bps: float = 0.0
    account_reconcile_sec: float = 20.0
    max_dust_positions: int = 6
    max_dust_usd: float = 50.0
    safety_file: Optional[str] = None
    stop_file: Optional[str] = None
    funds_root: Optional[str] = None

    @property
    def max_spread_bps(self) -> float:
        return self.max_spread_pct * 100.0

    @property
    def is_maker(self) -> bool:
        return self.exec_mode == "maker"


@dataclass
class MarketSpec:
    symbol: str
    sz_decimals: int
    max_leverage: float = 0.0
    display_name: str = ""
    outcome_id: Optional[int] = None
    outcome_side: Optional[str] = None
    balance_coin: Optional[str] = None


@dataclass
class MarketState:
    spec: MarketSpec
    bid: float = 0.0
    ask: float = 0.0
    mid: float = 0.0
    spread_bps: float = math.inf
    last_book_ts: float = 0.0
    book_received_at: float = 0.0
    book_revision: int = 0
    bid_oid: Optional[int] = None
    ask_oid: Optional[int] = None
    quoted_bid: float = 0.0
    quoted_ask: float = 0.0
    bid_quantity: float = 0.0
    ask_quantity: float = 0.0
    bid_order_ts: float = 0.0
    ask_order_ts: float = 0.0
    position: float = 0.0
    available_position: float = 0.0
    unrealized_pnl: float = 0.0
    avg_entry_px: float = 0.0
    entry_basis_source: str = "unknown"
    last_inventory_exit: Dict[str, Any] = field(default_factory=dict)
    drain_started_at: float = 0.0
    rotation_taker_retry_at: float = 0.0
    inventory_stop_until: float = 0.0
    margin_used: float = 0.0
    last_action: str = "waiting"
    last_error: str = ""
    last_order_ts: float = 0.0
    last_rest_book_ts: float = 0.0
    book_source: str = "-"
    book_bids: List[Tuple[float, float]] = field(default_factory=list)
    book_asks: List[Tuple[float, float]] = field(default_factory=list)
    book_depth_ts: float = 0.0
    adaptive_trades: deque = field(default_factory=lambda: deque(maxlen=2000))
    adaptive_flow_at: float = 0.0
    adaptive_buy_flow: float = 0.0
    adaptive_sell_flow: float = 0.0
    pending_until: float = 0.0
    pending_side: str = ""
    reconcile_required: bool = False
    cancel_retry_until: float = 0.0
    opening_rearm_until: float = 0.0
    pending_reprices: Dict[str, Tuple[int, float, float]] = field(default_factory=dict)
    same_price_rearm: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    last_cancel: Dict[str, Any] = field(default_factory=dict)

    @property
    def has_bbo(self) -> bool:
        return self.bid > 0 and self.ask > 0 and self.ask >= self.bid

    @property
    def position_usd(self) -> float:
        return self.position * self.mid if self.mid > 0 else 0.0

    def update_bbo(self, bid: float, ask: float, ts_ms: Optional[int] = None, *, source=None) -> bool:
        stamp = ts_ms/1000.0 if ts_ms else time.time()
        if not math.isfinite(stamp) or stamp < self.last_book_ts or stamp > time.time()+1:
            return False
        # BBO and full-depth snapshots can disagree at the same exchange
        # timestamp. Arrival order cannot make the BBO summary newer.
        if stamp == self.last_book_ts and source == "ws" and self.book_source in ("l2", "rest"):
            return False
        if source is not None:
            self.book_source = source
        self.book_revision += 1
        if not all(math.isfinite(value) for value in (bid, ask)) or bid <= 0 or ask < bid:
            self.pending_reprices.clear()
            self.bid = self.ask = self.mid = 0.0
            self.spread_bps = math.inf
            self.book_bids, self.book_asks, self.book_depth_ts = [], [], 0.0
            self.last_book_ts = stamp
            self.book_received_at = time.time()
            return False
        if bid != self.bid or ask == bid:
            self.pending_reprices.pop("bid", None)
        if ask != self.ask or ask == bid:
            self.pending_reprices.pop("ask", None)
        self.bid = bid
        self.ask = ask
        self.mid = (bid + ask) / 2.0 if bid > 0 and ask > 0 else 0.0
        self.spread_bps = ((ask - bid) / self.mid * 10_000.0) if self.mid > 0 else math.inf
        self.last_book_ts = stamp
        self.book_received_at = time.time()
        return True


@dataclass
class SessionStats:
    start_ts: float = field(default_factory=time.time)
    gross_closed_pnl: float = 0.0
    fees_paid: float = 0.0
    volume_usd: float = 0.0
    fills: int = 0
    processed_fills: set = field(default_factory=set)
    best_net_pnl: float = 0.0
    rejected: int = 0
    orders_sent: int = 0
    cancels_sent: int = 0
    requotes_skipped: int = 0
    forced_exits: int = 0

    @property
    def net_pnl(self) -> float:
        # Hyperliquid fee can be negative for rebates.
        return self.gross_closed_pnl - self.fees_paid

    @property
    def elapsed_min(self) -> float:
        return max((time.time() - self.start_ts) / 60.0, 1e-9)

    @property
    def pnl_per_min(self) -> float:
        return self.net_pnl / self.elapsed_min

    @property
    def volume_per_min(self) -> float:
        return self.volume_usd / self.elapsed_min

    @property
    def fills_per_min(self) -> float:
        return self.fills / self.elapsed_min

    @property
    def pnl_per_million(self) -> float:
        return self.net_pnl / (self.volume_usd / 1_000_000.0) if self.volume_usd > 0 else 0.0


class HyperliquidSpreadBot:
    def __init__(self, cfg: BotConfig):
        self.cfg = cfg
        if cfg.worldcup and not cfg.is_maker:
            raise ValueError("Outcome requires maker / post-only execution")
        self.exit_reason = ""
        self.exit_started = 0.0
        self.console = Console()
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.running = True
        self.last_global_action_ts = 0.0
        self.last_ws_restart_ts = 0.0
        self.last_rest_sweep_ts = 0.0
        self.loop_at = 0.0
        self.rest_backoff_until = 0.0
        self.status = "init"
        self.stats = SessionStats()
        self.account_revision = 0
        self.account_settle_until = 0.0
        self.account_synced_at = 0.0
        self.account_retry_at = 0.0
        self.ws_spot_state = None
        self.ws_open_orders = None
        self.ws_spot_at = 0.0
        self.ws_orders_at = 0.0
        self.ws_account_ready = False
        self.ws_started_at = 0.0
        self.ws_account_pending = False
        self.terminal_oids = {}
        self._quote_cancel_local = threading.local()
        self.safety = SafetyLatch(self._halt, cfg.safety_file, is_running=lambda: self.running
                                 and not (cfg.stop_file and os.path.exists(cfg.stop_file)) and supervisor_alive(),
                                  strict_maker_spot=cfg.worldcup,
                                  opening_allowed=lambda: not self.rotation_requested())
        self.funds = None
        if cfg.funds_root:
            from zeus.process_control import OutcomeFunds
            self.funds = OutcomeFunds(cfg.funds_root, cfg.account_address, self.safety.session_id)
        self.residual_dusts = {}
        self.dust_positions = 0
        self.dust_usd = 0.0
        self.dust_coins = set()
        self.dust_usd_by_coin = {}
        self.recovery_next = 0.0
        self.recovery_delay = 2.0

        perp_dexs = ([cfg.perp_dex] if cfg.perp_dex and not cfg.worldcup
                     else ([] if cfg.worldcup else None))
        self._sdk_metadata = self._load_sdk_metadata() if cfg.worldcup and cfg.live else {}
        self.info = self._startup_read("SDK metadata", lambda: Info(
            cfg.base_url, skip_ws=True, perp_dexs=perp_dexs, timeout=10, **self._sdk_metadata))
        self.outcome_meta: Optional[Dict[str, Any]] = None
        if cfg.worldcup:
            self.outcome_meta = self._startup_read("Outcome metadata", lambda: self.info.post(
                "/info", {"type": "outcomeMeta"}))
            self.patch_outcome_assets(self.info, self.outcome_meta)
        self.exchange: Optional[Exchange] = None
        self.wallet = None
        if cfg.live:
            self._init_exchange(perp_dexs)
            if cfg.worldcup:
                # Innermost wrapper: check after account/signing lock waits,
                # immediately before entering the SDK. Never hold a book lock over I/O.
                self.exchange = self._queue_checked_exchange(self.exchange)
            if cfg.signing_root:
                from zeus.signing import SigningCoordinator
                self.exchange = SigningCoordinator(cfg.signing_root, self.wallet.address).wrap(
                    self.exchange, before_send=lambda name, args, kwargs: self.safety.assert_allowed_action(name, args, kwargs))
            if self.funds:
                self.exchange = self.funds.wrap(self.exchange)
            self.exchange = self.safety.wrap(
                self.exchange, self._reconcile_missing_cancels if cfg.worldcup else None,
                self._pause_execution if cfg.worldcup else None,
                reconcile_post_only=self._reconcile_post_only if cfg.worldcup else None,
                reconcile_ioc_miss=self._reconcile_ioc_miss if cfg.worldcup else None)

        self.specs = self.discover_markets()
        self.states: Dict[str, MarketState] = {spec.symbol: MarketState(spec) for spec in self.specs}
        self.ws_info: Optional[Info] = None
        self.rest_pool = None
        self.account_reader = None
        self.account_sync_ms = 0.0
        self.account_synced_at = 0.0
        self.account_retry_at = 0.0
        self.last_fill_at = 0.0
        if cfg.worldcup:
            self.account_reader = OutcomeAccountReads(
                cfg.base_url, cfg.account_address)

        try:
            signal.signal(signal.SIGINT, self.shutdown)
            signal.signal(signal.SIGTERM, self.shutdown)
        except ValueError:
            pass

    def _startup_cancelled(self):
        return (not self.running or self.safety.stopped.is_set()
                or bool(self.cfg.stop_file and os.path.exists(self.cfg.stop_file)) or not supervisor_alive())

    def _startup_retry_wait(self, delay):
        deadline = time.monotonic()+delay
        while time.monotonic() < deadline:
            if self._startup_cancelled():
                raise StartupReadCancelled("Startup cancelled before trading")
            self.wake.wait(min(.1, max(0, deadline-time.monotonic())))

    def _startup_read(self, label, operation):
        # Only constructors/metadata GET-equivalent reads use this helper.
        # A trading acknowledgement is never resent through this path.
        return retry_read(label, operation, cancelled=self._startup_cancelled, sleep=self._startup_retry_wait)

    def _load_sdk_metadata(self):
        meta = self._startup_read("Native SDK metadata", lambda: read_info(self.cfg.base_url, {"type": "meta"}))
        spot = self._startup_read("Spot SDK metadata", lambda: read_info(self.cfg.base_url, {"type": "spotMeta"}))
        if (not isinstance(meta, dict) or not isinstance(meta.get('universe'), list)
                or not isinstance(spot, dict) or not isinstance(spot.get('tokens'), list)
                or not isinstance(spot.get('universe'), list)):
            raise ValueError('Invalid SDK metadata')
        return dict(meta=meta, spot_meta=spot)

    def _init_exchange(self, perp_dexs: Optional[List[str]]) -> None:
        if not self.cfg.private_key or not self.cfg.account_address:
            raise SystemExit(
                "--live requires credentials. Set HL_OUTCOME_PRIVATE_KEY and "
                "HL_OUTCOME_ACCOUNT_ADDRESS, or PRIVATE_KEY_OUTCOME and "
                "WALLET_ADDRESS_OUTCOME in .env."
            )
        try:
            import eth_account

            self.wallet = eth_account.Account.from_key(self.cfg.private_key)
            self.exchange = self._startup_read("Exchange SDK metadata", lambda: Exchange(
                self.wallet,
                base_url=self.cfg.base_url,
                account_address=self.cfg.account_address,
                perp_dexs=perp_dexs,
                timeout=10,
                **getattr(self, "_sdk_metadata", {}),
            ))
            if self.cfg.worldcup and self.outcome_meta:
                self.patch_outcome_assets(self.exchange.info, self.outcome_meta)
        except Exception as exc:
            raise SystemExit(f"Could not initialize live Exchange: {exc}") from exc

    def _submit_order(self, **order: Any) -> Any:
        """Send an Outcome order carrying the campaign builder code.

        Every campaign order must include Outcome's builder code to be
        eligible for liquidity rewards; a zero fee is permitted, so this
        adds attribution without changing what the trader pays.
        """
        if "builder" not in order:
            order["builder"] = outcome_builder()
        return self.exchange.order(**order)

    def _queue_checked_exchange(self, exchange):
        bot = self
        class QueueCheckedExchange:
            def __getattr__(self, name):
                method = getattr(exchange, name)
                if name not in GuardedExchange.ACTIONS:
                    return method
                def send(*args, **kwargs):
                    bot._before_exchange_send(name, args, kwargs)
                    return method(*args, **kwargs)
                return send
        return QueueCheckedExchange()

    def _resting_at_target(self, st, buy, request, min_bps=0.0):
        if not request:
            return False
        quoted = st.quoted_bid if buy else st.quoted_ask
        target = float(request['limit_px'])
        passive = quoted < st.ask if buy else quoted > st.bid
        tolerance = max(0.0, float(min_bps)) / 10_000.0 * max(abs(target), 1e-9)
        if buy:
            return passive and quoted >= target - tolerance - 1e-12
        return passive and quoted <= target + tolerance + 1e-12

    def _before_exchange_send(self, name, args, kwargs):
        self.safety.assert_allowed_action(name, args, kwargs)
        cutoff = self.cfg.outcome_entry_cutoff
        if self.cfg.worldcup and cutoff is not None and time.time() >= cutoff:
            orders = args[0] if name == "bulk_orders" and args else (kwargs,)
            if name in {"order", "bulk_orders"} and any(order.get("is_buy") for order in orders):
                raise SubmissionSkipped("Market schedule cutoff: new bids are disabled")
        if name == "order" and getattr(getattr(self.safety, "local", None), "rotation_close", False):
            if not self.cfg.rotation_taker_enabled or not self._rotation_taker_intent():
                raise SubmissionSkipped("Automatic rotation exit superseded")
        if self.cfg.worldcup and name == "order" and kwargs.get("order_type", {}).get("limit", {}).get("tif") == "Alo":
            with self.lock:
                st = self.states.get(kwargs.get("name") or kwargs.get("coin"))
                buy = kwargs["is_buy"]
                if (st is None or self.risk_block_reason(st, closing_inventory=not buy)
                        or st.ask <= st.bid
                        or abs(kwargs["limit_px"] - self.maker_quote_px(st, buy)) > 1e-12):
                    raise SubmissionSkipped("Outcome book or maker price changed before sending")
                if self.cfg.auto_group_id and self.cfg.two_sided:
                    if buy and self._auto_finishing_inventory(st, None):
                        raise SubmissionSkipped("Final inventory sale takes priority over another bid")
                    if not buy and st.bid_oid and self._ask_leaves_no_sellable_lot(st, kwargs["sz"]):
                        raise SubmissionSkipped("Reconcile the resting bid before selling the final lot")
        context = getattr(getattr(self, '_quote_cancel_local', None), 'context', None)
        if name != 'bulk_cancel' or context is None:
            return
        st, buy, oid, target, reason = context
        if not any(int(req['oid']) == oid and req['coin'] == st.spec.symbol for req in args[0]):
            return
        side = 'bid' if buy else 'ask'
        with self.lock:
            if getattr(st, side+'_oid') != oid or st.reconcile_required:
                raise SubmissionSkipped('Quote changed; reconcile before repricing')
            if reason == "finish inventory":
                if (st.ask <= st.bid or self.risk_block_reason(st, closing_inventory=True)
                        or not self._auto_finishing_inventory(st, self.bilateral_requests(st).get(False))):
                    raise SubmissionSkipped("Inventory changed before canceling the bid")
                return
            if reason == "residual below maker minimum":
                if not self._residual_book_fresh(st) or self.residual_dust(st) is None:
                    raise SubmissionSkipped("Residual can be sold or its price is unknown")
                if (self._rotation_taker_intent() and self._residual_ask_covers_position(st)
                        and st.quoted_ask > st.bid):
                    if time.time() < self._residual_ask_touch_deadline(st, self._residual_ask_deadline(st)):
                        raise SubmissionSkipped("Residual ask still has protected queue time")
                return
            if st.ask <= st.bid or self.risk_block_reason(st, closing_inventory=not buy):
                st.pending_reprices.pop(side, None)
                raise SubmissionSkipped("Queue preserved: no fresh executable replacement")
            request = self.bilateral_requests(st).get(buy)
            if not buy and self.rotation_requested():
                min_bps = self.cfg.maker_drain_reprice_min_bps
            else:
                min_bps = self.cfg.maker_reprice_min_bps
            if not request:
                st.pending_reprices.pop(side, None)
                raise SubmissionSkipped("Queue preserved: replacement no longer executable")
            if self._resting_at_target(st, buy, request, min_bps):
                st.pending_reprices.pop(side, None)
                raise SubmissionSkipped('Queue preserved: resting quote already at target')
            if target is not None and abs(float(request['limit_px'])-target) > 1e-12:
                quoted = getattr(st, 'quoted_' + side)
                latest = float(request['limit_px'])
                if not (self.cfg.worldcup and self.cfg.outcome_policy == 'legacy'
                        and self._far_from_touch(quoted, target, buy)
                        and self._far_from_touch(quoted, latest, buy)):
                    st.pending_reprices.pop(side, None)
                    raise SubmissionSkipped('Target changed during signing wait; re-evaluate')
            if (self._auto_queue_reprice(buy, reason)
                    and not self._confirmed_auto_reprice(st, side, oid, target)):
                raise SubmissionSkipped("Queue preserved: target lost confirmation")
            if (self.cfg.outcome_policy == "adaptive" and not self.rotation_requested()
                    and not self._adaptive_quote_gains(st, buy, request)):
                raise SubmissionSkipped("Queue preserved: replacement gain no longer confirmed")

    @staticmethod
    def _far_from_touch(quoted, target, buy):
        gap = target-quoted if buy else quoted-target
        return gap * 10_000 >= target * OUTCOME_FAST_REPRICE_GAP_BPS

    def _confirmed_auto_reprice(self, st, side, oid, target):
        pending = st.pending_reprices.get(side)
        confirm = max(self.cfg.maker_reprice_confirm_sec, self.cfg.maker_opening_rest_sec)
        return (pending is not None and pending[:2] == (oid, target)
                and time.time() - pending[2] >= confirm)

    def _low_fill_drain(self):
        return bool(self._rotation_taker_intent()
                    or str(getattr(self, "exit_reason", "")).lower().startswith("low executed"))

    def _auto_queue_reprice(self, buy, reason):
        return self.cfg.auto_max_spread_bps is not None and (
            reason == "requote" or reason == "drain" and not buy and self._low_fill_drain())

    def _same_price_reopen_blocked(self, st, side, price):
        requote = st.same_price_rearm.get(side)
        return (requote is not None and abs(price - requote[0]) <= 1e-12
                and time.time() < requote[1]
                and (not self.rotation_requested() or side == "ask" and self._low_fill_drain()))

    @staticmethod
    def patch_outcome_assets(info: Info, outcome_meta: Dict[str, Any]) -> None:
        """Teach the current SDK about HIP-4 #N outcome coins."""
        for outcome in outcome_meta.get("outcomes", []) if isinstance(outcome_meta, dict) else []:
            outcome_id = int(outcome.get("outcome", 0) or 0)
            if outcome_id <= 0:
                continue
            sides = outcome.get("sideSpecs") or [{"name": "Yes"}, {"name": "No"}]
            for side in range(len(sides)):
                coin = outcome_coin(outcome_id, side)
                asset_id = outcome_asset_id(outcome_id, side)
                info.coin_to_asset[coin] = asset_id
                info.name_to_coin[coin] = coin
                info.asset_to_sz_decimals[asset_id] = 0

    def liquidate_all_positions(self) -> None:
        """Compatibility entry point: Outcome liquidation is a maker exit request."""
        if self.cfg.worldcup:
            self.request_maker_exit("Inventory close requested: maker exit")
            return
        raise RuntimeError("Use the engine's explicit close lifecycle")

    def request_maker_exit(self, reason="Maker exit requested"):
        """Persist an exit-only intent without shutting down passive selling."""
        if not self.cfg.worldcup:
            self.request_stop()
            return
        if self.safety.stopped.is_set():
            return
        reason = safe_error(reason)
        drain_file = self.cfg.rotation_file
        try:
            if drain_file and not os.path.exists(drain_file):
                atomic_json(drain_file, {"requested_at": time.time(), "reason": reason,
                                         "session_finished": True})
            risk = reason.lower().startswith(("inventory stop", "inventory close",
                                               "session stop", "session take profit"))
            self.exit_reason = reason if risk else getattr(self, "exit_reason", "") or reason
            self.exit_started = getattr(self, "exit_started", 0.0) or time.time()
            metadata = getattr(self.safety, "metadata", None)
            if metadata is not None and (not metadata.get("exit_requested")
                    or risk and metadata.get("stop_reason") != self.exit_reason):
                metadata.update(exit_requested=True, stop_reason=self.exit_reason)
                publish = getattr(self.safety, "publish", None)
                if publish is not None and not publish():
                    return
        except (OSError, ValueError) as exc:
            self.safety.fail("Maker exit journal unavailable: " + safe_error(exc))
            return
        self.wake.set()

    def _reconcile_post_only(self, requests, operation):
        """A complete ALO rejection is a quote race, never a taker fallback."""
        with self.lock:
            for request in requests:
                st = self.states.get(request.get("coin") or request.get("name"))
                if st is not None:
                    st.reconcile_required = True
                    st.pending_until = time.time() + self.cfg.maker_requote_delay_sec
                    st.last_error = ""
                    st.last_action = "Post-only race: refresh book and account"
                    st.last_rest_book_ts = 0.0
        self.wake.set()

    def inventory_risk_reason(self, st: MarketState, now: Optional[float] = None) -> Optional[str]:
        """Hard-exit trigger for held Outcome inventory (long-only spot tokens).

        Two independent guards:
        - mark-to-market loss versus the average entry price (adverse move);
        - a bounded drain timeout, so a rotation can never wait indefinitely
          for a passive ask while the market runs away.
        """
        if not self.cfg.worldcup:
            return None
        if st.position < 1.0:
            st.drain_started_at = 0.0
            return None
        if self.cfg.stop_file and os.path.exists(self.cfg.stop_file):
            return None  # Stop/shutdown cleanup owns the close, including taker.
        now = time.time() if now is None else now
        if now < st.inventory_stop_until:
            return None
        if not st.has_bbo or not self._book_fresh(st):
            return None
        # Outcome exits use the maker ask. A fall on the bid alone can
        # drag down the mid even when the passive exit price is unchanged.
        ask = self.maker_quote_px(st, False)
        if st.position * ask >= 2.0 and st.avg_entry_px > 0:
            loss_bps = (st.avg_entry_px - ask) / st.avg_entry_px * 10_000.0
            if loss_bps >= self.cfg.inventory_stop_bps:
                return (f"inventory stop {loss_bps:.0f}bps >= "
                        f"{self.cfg.inventory_stop_bps:.0f}bps")
        if not self.rotation_requested():
            st.drain_started_at = 0.0
            return None
        if st.drain_started_at <= 0:
            st.drain_started_at = now
        elif now - st.drain_started_at >= self.cfg.inventory_drain_timeout_sec:
            return (f"drain timeout {now - st.drain_started_at:.0f}s >= "
                    f"{self.cfg.inventory_drain_timeout_sec:.0f}s")
        return None

    def enforce_inventory_stop(self, st: MarketState) -> bool:
        """Risk events request an ALO drain; passive order management still runs."""
        if not self.cfg.worldcup or not self.running or self.safety.stopped.is_set():
            return False
        reason = self.inventory_risk_reason(st)
        if reason:
            st.last_inventory_exit = {
                "requested_at": time.time(), "reason": reason,
                "entry_px": st.avg_entry_px or None, "entry_basis_source": st.entry_basis_source,
                "bid": st.bid, "ask": st.ask, "quantity": math.floor(max(0, st.position)),
                "limit_px": st.ask, "submission": "maker_exit_requested"}
            st.last_action = reason + ": maker exit"
            # Keep the documented anti-reentry pause: new bids stay blocked
            # while the passive exit works, sells remain allowed.
            st.inventory_stop_until = time.time() + 5.0
            self.request_maker_exit(reason)
        return False

    def _rotation_taker_intent(self) -> Dict[str, Any]:
        """Recognize an automatic low-fill drain for maker handling and IOC eligibility."""
        if not self.cfg.worldcup or not self.cfg.rotation_file:
            return {}
        try:
            if not os.path.exists(self.cfg.rotation_file):
                return {}
            intent = read_json(self.cfg.rotation_file)
        except (OSError, ValueError):
            return {}
        if not isinstance(intent, dict):
            return {}
        reason = str(intent.get("reason") or "").lower()
        if (reason.startswith("low executed") and not intent.get("manual")
                and not intent.get("session_finished")
                and not (self.cfg.stop_file and os.path.exists(self.cfg.stop_file))
                and not str(getattr(self, "exit_reason", "")).lower().startswith(
                    ("inventory stop", "inventory close", "session stop", "session take profit"))
                and not self._session_target_reason()):
            return intent
        return {}

    @staticmethod
    def _ioc_filled_qty(result: Any) -> float:
        """Read the executed size from an acknowledged IOC response."""
        try:
            statuses = result.get("response", {}).get("data", {}).get("statuses", [])
            if len(statuses) == 1 and isinstance(statuses[0], dict):
                filled = statuses[0].get("filled")
                if isinstance(filled, dict):
                    return max(0.0, safe_float(filled.get("totalSz")))
        except (AttributeError, TypeError, ValueError):
            pass
        return 0.0

    def maybe_rotation_taker_exit(self, st: MarketState, now: Optional[float] = None) -> bool:
        """Finish a stalled low-fill rotation with one bounded IOC sell.

        The passive ask keeps priority first. Once the leg has been draining
        for ``rotation_taker_after_sec`` and the spread is at most
        ``rotation_taker_max_spread_bps`` (one displayed tick by default), sell
        the inventory at the bid. The limit price never goes below that bound,
        so a thin book can only fill what is actually available.
        """
        if (not self.cfg.rotation_taker_enabled or not self.cfg.worldcup
                or not self.cfg.live or not self.running
                or self.safety.stopped.is_set() or self.safety.phase != "running"):
            return False
        if not self._rotation_taker_intent():
            return False
        if self._residual_ask_covers_position(st):
            return False  # preserve the accepted remainder through the maker grace
        now = time.time() if now is None else now
        if st.position < 1.0:
            st.drain_started_at = 0.0
            if st.reconcile_required and now >= max(st.pending_until, getattr(self, "account_retry_at", 0.0)):
                # The exit filled. Confirm the flat balance immediately so the
                # rotation can stop and open the next market without waiting
                # for the periodic reconciliation.
                st.pending_until = now + 0.5
                self.sync_account(force=True)
            return False
        receipt = st.book_received_at or st.last_book_ts
        if (not st.has_bbo or not receipt
                or now - receipt > max(1.0, self.cfg.stale_sec)):
            st.last_action = "rotation taker: awaiting a fresh book"
            return False
        if st.drain_started_at <= 0:
            st.drain_started_at = now
            return False
        if now - st.drain_started_at < self.cfg.rotation_taker_after_sec:
            return False
        if (not math.isfinite(st.spread_bps)
                or st.spread_bps > self.cfg.rotation_taker_max_spread_bps):
            st.last_action = (
                f"rotation maker: spread {st.spread_bps:.1f}bps > "
                f"{self.cfg.rotation_taker_max_spread_bps:.1f}bps")
            return False
        qty = float(math.floor(st.position))
        if qty < 1 or qty * st.bid < EXCHANGE_MIN_ORDER_USD:
            st.last_action = "rotation taker: residual below the venue minimum"
            return False
        # The IOC must be able to fill the whole lot at the bid. A thin touch
        # would only fill a part, then the cancelled ask would be re-posted and
        # the same cycle would repeat at the same price.
        if (not st.book_bids or st.book_bids[0][0] != st.bid
                or now - (st.book_depth_ts or 0.0) > max(1.0, self.cfg.stale_sec)):
            st.last_action = "rotation maker: bid depth unknown"
            return False
        depth = sum(float(sz) for px, sz in st.book_bids
                    if float(px) >= st.bid - 1e-12)
        if st.bid_oid:
            depth = max(0.0, depth - float(st.bid_quantity))
        if depth + 1e-9 < qty:
            st.last_action = f"rotation maker: bid depth {depth:g} < {qty:g}"
            return False
        if st.bid_oid or st.ask_oid:
            cooldowns = self.safety.metadata.get("rotation_taker_cooldowns") or {}
            if now < max(st.rotation_taker_retry_at, cooldowns.get(st.spec.symbol, 0)):
                st.last_action = "rotation maker: taker cooldown"
                return False
            st.rotation_taker_retry_at = now + max(15.0, 2.0 * self.cfg.rotation_taker_after_sec)
            self.safety.metadata["rotation_taker_cooldowns"] = {
                **cooldowns, st.spec.symbol: st.rotation_taker_retry_at}
            if not self.safety.publish():
                return True
            self.cancel_all("rotation taker", [st.spec.symbol])
            # A cancel can race a last fill. Confirm the balance before sizing
            # the IOC so the sell can never exceed the settled inventory.
            st.reconcile_required = True
            st.last_action = "rotation taker: pulling quotes before the IOC sell"
            return True
        if st.reconcile_required:
            if now >= max(st.pending_until, getattr(self, "account_retry_at", 0.0)):
                # A fill marked the account stale. Refresh immediately instead
                # of waiting for the next periodic reconciliation before the
                # IOC can use the settled balance.
                st.pending_until = now + 0.5
                self.sync_account(force=True)
            return True
        if now < st.pending_until:
            return False
        slip = max(0.0, self.cfg.rotation_taker_slippage_bps) / 10_000.0
        px = round_outcome_sell_px(st.bid * (1.0 - slip))
        if qty * px < EXCHANGE_MIN_ORDER_USD:
            # At the venue minimum, give up the extra slippage rather than
            # leave a just-sellable lot behind.
            px = round_outcome_sell_px(st.bid)
        if not 0 < px <= st.bid or qty * px < EXCHANGE_MIN_ORDER_USD:
            st.last_action = "rotation taker: residual below the venue minimum"
            return False
        before = st.position
        self.safety.rotation_taker_close_requested = True
        st.pending_until = now + 1.0
        st.last_action = (f"rotation taker: selling {qty:g} @ {px:g} "
                          f"(spread {st.spread_bps:.1f}bps)")
        try:
            with self.safety.rotation_close_scope():
                result = self._submit_order(
                    name=st.spec.symbol, is_buy=False, sz=qty, limit_px=px,
                    order_type={"limit": {"tif": "Ioc"}}, reduce_only=False)
            self.stats.orders_sent += 1
        except SubmissionSkipped as exc:
            st.last_action = safe_error(exc)
            return True
        except Exception as exc:
            st.reconcile_required = True
            st.last_error = safe_error(exc)
            st.pending_until = now + 2.0
            return True
        filled = self._ioc_filled_qty(result)
        if filled > 0:
            # WS fills normally land first and are authoritative. Only apply
            # the response locally when no concurrent update moved the state.
            with self.lock:
                if abs(st.position - before) < 1e-9:
                    st.position = round_size(max(0.0, before - filled),
                                             st.spec.sz_decimals)
            if st.position < 1.0:
                st.drain_started_at = 0.0
        synced = self.sync_account(force=True)
        with self.lock:
            expected = max(0.0, before - filled)
            if synced and filled > 0 and st.position > expected + 1e-9:
                # The account read can lag the fill by a moment. Never send
                # the same inventory twice while the balance is settling.
                st.pending_until = max(st.pending_until, time.time() + 2.0)
                st.last_action = "rotation taker: fill settling; waiting"
        return True

    def _reconcile_ioc_miss(self, requests) -> None:
        """An IOC that lost its touch is a no-fill, not a session failure."""
        with self.lock:
            for request in requests:
                st = self.states.get(request.get("coin"))
                if st is not None:
                    st.reconcile_required = True
                    st.last_action = "rotation taker: no immediate match; refresh book"
        self.wake.set()

    def _halt(self):
        self.running = False
        self.wake.set()

    def request_stop(self):
        self.safety.stop()

    def request_user_stop(self):
        """Validate the tenant supervisor's persisted per-session instruction."""
        try:
            request = read_json(self.cfg.stop_file) if self.cfg.stop_file else {}
            authorized = (isinstance(request, dict) and request.get('mode') == 'cancel_and_market'
                and request.get('session_id') == self.safety.session_id
                and request.get('market') in self.cfg.symbols)
        except (OSError, ValueError, TypeError):
            authorized = False
        if authorized:
            started = request.get('attribution_started')
            if isinstance(started, (float, int)) and math.isfinite(started) and started > 0:
                current = (self.safety.metadata.get('attribution_started')
                           or self.safety.metadata.get('started'))
                if (isinstance(current, (float, int)) and math.isfinite(current)
                        and current > 0):
                    started = min(current, started)
                self.safety.metadata['attribution_started'] = started
            self.safety.request_manual_taker_stop()
        else:
            self.request_stop()

    def _pause_execution(self, error, pending_cloids=()):
        if not self.cfg.worldcup:
            self.safety.fail(error)
            return
        self.safety.pause(error, pending_cloids)
        self.recovery_next = max(getattr(self, "recovery_next", 0), time.monotonic() + 2.0)
        with self.lock:
            for state in self.states.values():
                state.reconcile_required = True
                state.last_action = "session active; exchange reconciliation pending"
        self.wake.set()

    def _try_recovery(self):
        gate = self.safety
        if gate.phase != "recovering" or time.monotonic() < getattr(self, "recovery_next", 0):
            return False
        with gate.lock:
            if gate.stopped.is_set() or not self.running:
                return False
            revision = gate.recovery_revision
            try:
                # A timed-out placement is never blindly repeated. Locate its
                # unique client ID before trusting account balances alone.
                resolved = set()
                live_orders = set()
                for cloid in sorted(gate.pending_cloids):
                    try:
                        oid, status = confirmed_client_order(self.info, self.cfg.account_address, cloid, self.states)
                    except RuntimeError as exc:
                        if str(exc) == "Placement still unconfirmed; awaiting client order ID":
                            continue  # _cleanup_snapshot clears it only when flat
                        raise
                    gate.owned.add(oid)
                    if status == "open":
                        live_orders.add(oid)
                    resolved.add(cloid)
                rows = self._cleanup_snapshot()
                if any(not gate.owns(order) for _, _, orders in rows for order in orders):
                    raise RuntimeError("Unrelated orders on managed market; awaiting reconciliation")
                open_ids = {int(order["oid"]) for _, _, orders in rows for order in orders}
                if not live_orders.issubset(open_ids):
                    raise RuntimeError("Order changed during verification; checking again later")
                if not self.sync_account(force=True):
                    raise RuntimeError("Account synchronization not yet confirmed")
                with self.lock:
                    if any(state.reconcile_required for state in self.states.values()):
                        raise RuntimeError("Account changed during verification")
                    for state in self.states.values():
                        state.pending_until = max(state.pending_until, time.time() + 2.0)
                        state.opening_rearm_until = max(state.opening_rearm_until, time.time() + 2.0)
                    if getattr(self, "funds", None):
                        self.funds.resolve(resolved)
                    gate.pending_cloids.difference_update(resolved)
                    resumed = gate.resume(revision)
                if resumed:
                    self.recovery_delay = 2.0
                return resumed
            except Exception as exc:
                gate.metadata["last_recovery_check"] = safe_error(exc)
                gate.publish()
                self.recovery_delay = min(30.0, max(2.0, getattr(self, "recovery_delay", 2.0)) * 2)
                self.recovery_next = time.monotonic() + self.recovery_delay
                return False

    def _cleanup_snapshot(self):
        resolved, live_orders, unresolved = set(), set(), set()
        if (self.safety.stopped.is_set() or self.cfg.resume_exit
                or self.cfg.resume_trading or self.rotation_requested()):
            for cloid in sorted(self.safety.pending_cloids):
                try:
                    oid, status = confirmed_client_order(self.info, self.cfg.account_address, cloid, self.states)
                except RuntimeError as exc:
                    if str(exc) == "Placement still unconfirmed; awaiting client order ID":
                        unresolved.add(cloid)
                        continue
                    raise
                self.safety.owned.add(oid)
                if status == "open":
                    live_orders.add(oid)
                resolved.add(cloid)
        rows = account_snapshot(self.info, self.cfg.account_address, list(self.states),
                                spot=self.cfg.worldcup,
                                balances={s.spec.symbol: s.spec.balance_coin for s in self.states.values()})
        if unresolved:
            open_cloids = {str(order.get("cloid", "")).lower()
                           for _, _, orders in rows for order in orders if order.get("cloid")}
            flat = all(abs(finite(position)) <= 1e-9 for _, position, _ in rows)
            no_orders = all(not orders for _, _, orders in rows)
            if not (flat and no_orders
                    and all(str(cloid).lower() not in open_cloids for cloid in unresolved)):
                raise RuntimeError("Placement still unconfirmed; manual reconciliation required")
            # The exchange has no open order and the account is flat: the
            # placement never became an order. Release its reservation instead
            # of leaving the session blocked forever.
            resolved.update(unresolved)
        if live_orders - {int(order["oid"]) for _, _, orders in rows for order in orders}:
            raise RuntimeError("Order changed during stop verification")
        if resolved and getattr(self, "funds", None):
            self.funds.resolve(resolved)
        self.safety.pending_cloids.difference_update(resolved)
        if resolved and not self.safety.publish():
            raise RuntimeError("Session journal unavailable")
        return self._suppress_dust(rows)

    def _reconcile_missing_cancels(self, requests):
        """Resolve a cancel/fill race without resending or resuming a halted session."""
        requested_ids = {int(req["oid"]) for req in requests}
        with self.lock:
            opening_symbols = {symbol for symbol, state in self.states.items()
                               if state.bid_oid in requested_ids}
            for state in self.states.values():
                state.reconcile_required = True
        rows = self._cleanup_snapshot()
        open_ids = {int(order["oid"]) for _, _, orders in rows for order in orders}
        if any(int(req["oid"]) in open_ids for req in requests):
            raise RuntimeError("Cancellation rejected: order still open")
        for req in requests:
            self._mark_terminal(req["oid"])
        if not self.sync_account(force=True):
            raise RuntimeError("Cancellation reconciliation: account synchronization unconfirmed")
        with self.lock:
            if any(state.bid_oid in requested_ids or state.ask_oid in requested_ids
                   for state in self.states.values()):
                raise RuntimeError("Cancellation reconciliation: order still open")
            for symbol in opening_symbols:
                state = self.states[symbol]
                state.opening_rearm_until = max(state.opening_rearm_until,
                                               time.time() + self.cfg.maker_opening_rest_sec)

    def _cleanup_close(self, symbol, position):
        # Fatal shutdown alone cannot liquidate Outcome. The new one-click
        # manual Stop grants an attributed IOC sell. HIP-3 retains its
        # original explicit reduce-only close.
        if self.cfg.worldcup:
            if not self.safety.manual_taker_close_requested:
                raise SubmissionSkipped("Outcome cleanup cannot liquidate; resume the maker exit explicitly")
            if symbol not in self.cfg.symbols or position <= 0:
                raise SubmissionSkipped('Manual Outcome close requires owned long inventory')
            from zeus.outcome_stop import attributable_inventory
            metadata = self.safety.metadata
            if metadata.get('manual_ioc_blocked'):
                raise RuntimeError(metadata['manual_ioc_blocked'])
            attributable = attributable_inventory(self.info, self.cfg.account_address, symbol,
                self.safety.owned, metadata.get('attribution_started') or metadata.get('started'))
            if attributable <= 0 or position+1e-9 < attributable:
                raise RuntimeError('Outcome balance does not match attributable session inventory')
            quantity = float(math.floor(min(position, attributable)))
            if quantity < 1:
                raise RuntimeError('Residual Outcome dust: manual reconciliation required')
            bids, asks, stamp = self.fetch_rest_book(symbol)
            reason = None
            px = 0.0
            if not bids or not asks or not -1 <= time.time()-stamp/1000 <= 2.0:
                reason = "carnet Outcome indisponible ou périmé"
            else:
                bid, ask = bids[0][0], asks[0][0]
                slip = self.cfg.inventory_exit_slippage_bps / 10_000.0
                st = self.states.get(symbol)
                entry = st.avg_entry_px if st and st.avg_entry_px else 0.0
                entry_floor = entry * (1 - self.cfg.inventory_stop_bps / 10_000.0)
                px = round_outcome_buy_px(max(ask * (1-slip), entry_floor))
                if not 0 < px <= bid < ask < 1:
                    reason = "écart du carnet ou perte par rapport à l'entrée trop élevé"
                elif quantity * px < EXCHANGE_MIN_ORDER_USD:
                    reason = "vente sous le minimum de 10 USDC"
                elif sum(size for price, size in bids[:6] if price >= px) < quantity:
                    reason = "profondeur insuffisante au prix protégé"
            if reason:
                detail = "IOC Outcome bloqué : " + reason + " · reprise en sortie maker"
                metadata['manual_ioc_blocked'] = detail
                self.safety.publish()
                raise RuntimeError(detail)
            return self._submit_order(name=symbol, is_buy=False, sz=quantity, limit_px=px,
                                      order_type={'limit': {'tif': 'Ioc'}}, reduce_only=False)
        if self.rotation_requested() and not (self.cfg.stop_file and os.path.exists(self.cfg.stop_file)):
            raise RuntimeError("Rotation cleanup requires flat inventory; the bounded taker assist runs before Stop")
        bid, ask = self.fetch_rest_bbo(symbol)
        if bid <= 0 or ask < bid:
            raise RuntimeError("Cannot close: no fresh book")
        slip = max(self.cfg.market_slippage_bps / 10000, 0.002)
        buy = position < 0
        px = round_outcome_buy_px(ask * (1 + slip)) if buy else round_outcome_sell_px(bid * (1 - slip))
        self._submit_order(name=symbol, is_buy=buy, sz=abs(position), limit_px=px,
                            order_type={"limit": {"tif": "Ioc"}}, reduce_only=True)

    def shutdown(self, *_: Any) -> None:
        # The execution gate can observe the marker before the monitor does.
        # Read its attributed intent here too, before cleanup becomes final.
        if self.cfg.stop_file and os.path.exists(self.cfg.stop_file):
            self.request_user_stop()
        self.request_stop()
        if self.cfg.live:
            authorized = self.cfg.worldcup and self.safety.manual_taker_close_requested
            with self.safety.manual_close_scope() if authorized else nullcontext():
                self.safety.cleanup(self._cleanup_snapshot,
                                lambda rows: self.exchange.bulk_cancel([{"coin": symbol, "oid": oid} for symbol, oid in rows]),
                                self._cleanup_close, allow_close=not self.cfg.worldcup or authorized)
        else:
            self.safety.cleanup_confirmed = True
            self.safety.phase = "failed" if self.safety.error else "stopped"
            self.safety.cleanup_done.set()
        try:
            if self.ws_info is not None:
                self.ws_info.disconnect_websocket()
        except Exception:
            pass

        reader = getattr(self, "account_reader", None)
        if reader:
            reader.close()
        pool = getattr(self, "rest_pool", None)
        if pool:
            pool.shutdown(wait=False, cancel_futures=True)
            self.rest_pool = None

    # ------------------------------------------------------------------ setup
    def discover_markets(self) -> List[MarketSpec]:
        if self.cfg.worldcup:
            return self.discover_worldcup_markets()

        meta = self.info.meta(self.cfg.perp_dex)
        universe = meta.get("universe", []) if isinstance(meta, dict) else []
        by_name: Dict[str, Dict[str, Any]] = {
            str(item.get("name", "")).upper(): item
            for item in universe
            if item.get("name") and not item.get("isDelisted", False)
        }

        selected: List[Dict[str, Any]] = []
        if self.cfg.symbols:
            for symbol in self.cfg.symbols:
                key = symbol.upper()
                item = by_name.get(key)
                if item is None and self.cfg.perp_dex and ":" not in key:
                    item = by_name.get(f"{self.cfg.perp_dex}:{key}".upper())
                if item is None:
                    selected.append({"name": symbol, "szDecimals": 4, "maxLeverage": 0})
                else:
                    selected.append(item)
        else:
            keywords = [kw.upper() for kw in self.cfg.keywords if kw]
            scored: List[Tuple[int, Dict[str, Any]]] = []
            for item in universe:
                name = str(item.get("name", ""))
                if item.get("isDelisted", False):
                    continue
                base_name = name.split(":", 1)[-1]
                haystack = base_name.upper().replace("-", "_")
                score = sum(1 for kw in keywords if kw in haystack)
                if score > 0 or not keywords:
                    scored.append((score, item))
            scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("name", ""))))
            selected = [item for _, item in scored[: self.cfg.max_symbols]]

        specs = [
            MarketSpec(
                symbol=str(item.get("name")),
                sz_decimals=int(item.get("szDecimals", 4) or 4),
                max_leverage=safe_float(item.get("maxLeverage"), 0.0),
                display_name=str(item.get("name")),
            )
            for item in selected
            if item.get("name")
        ]

        if not specs:
            sample = ", ".join(str(item.get("name")) for item in universe[:30])
            raise SystemExit(
                "No matching markets found. Use --symbols with exact symbols, or loosen --keywords.\n"
                f"Dex={self.cfg.perp_dex or 'main'} keywords={','.join(self.cfg.keywords)}\n"
                f"First markets seen: {sample}"
            )
        return specs

    def discover_worldcup_markets(self) -> List[MarketSpec]:
        if not self.outcome_meta:
            self.outcome_meta = self.info.post("/info", {"type": "outcomeMeta"})
            self.patch_outcome_assets(self.info, self.outcome_meta)

        # The supervisor resolved an exact #coin already. Do not refetch the
        # global catalog/templates/mids for each new Auto worker.
        if self.cfg.symbols and all(symbol.startswith('#') and symbol[1:].isdigit() for symbol in self.cfg.symbols):
            available = {int(row['outcome']) for row in self.outcome_meta.get('outcomes', [])
                         if str(row.get('outcome', '')).isdigit() and row.get('venue', 'out') == 'out'}
            specs = []
            for symbol in self.cfg.symbols:
                outcome_id, side = divmod(int(symbol[1:]), 10)
                if outcome_id not in available or side not in (0, 1):
                    raise ValueError('Selected Outcome is unavailable in fresh metadata')
                specs.append(MarketSpec(symbol, 0, display_name=self.cfg.market_label or symbol,
                    outcome_id=outcome_id, outcome_side='yes' if side == 0 else 'no',
                    balance_coin=outcome_balance_coin(outcome_id, side)))
            return specs

        outcomes = self.outcome_meta.get("outcomes", []) if isinstance(self.outcome_meta, dict) else []

        # The dashboard catalog renders template names (sports tournaments,
        # awards, price markets...).  Fall back to the raw outcomeMeta rows if
        # the catalog module is unavailable, so explicit #N coins still work.
        catalog: List[Dict[str, Any]] = []
        try:
            from zeus import outcomes as outcome_mod
            catalog = outcome_mod.catalog_snapshot()
        except Exception:
            catalog = []
        if not catalog:
            catalog = [
                {
                    "id": int(outcome.get("outcome")),
                    "name": str(outcome.get("name") or outcome.get("outcome")),
                    "key": outcome_coin(int(outcome.get("outcome")), 1),
                }
                for outcome in outcomes
                if str(outcome.get("venue") or "").lower() == "out"
                and str(outcome.get("outcome") or "").isdigit()
            ]

        by_slug: Dict[str, Dict[str, Any]] = {}
        for row in catalog:
            for label in (row.get("name"), row.get("question_title")):
                if label:
                    by_slug.setdefault(slugify(str(label)), row)

        requested: List[Tuple[str, str]] = []
        if self.cfg.symbols:
            for raw_symbol in self.cfg.symbols:
                raw = raw_symbol.strip()
                if raw.startswith("#"):
                    encoding = int(raw[1:])
                    outcome_id, side_idx = divmod(encoding, 10)
                    side_name = "yes" if side_idx == 0 else "no"
                    requested.append((f"#{encoding}", side_name))
                    continue
                country_slug, slug_side = parse_worldcup_slug(raw)
                if country_slug:
                    requested.append((country_slug, slug_side or self.cfg.outcome_side))
                else:
                    requested.append((slugify(raw), self.cfg.outcome_side))
        else:
            countries = [str(country).strip() for country in self.cfg.countries if str(country).strip()]
            if not countries or any(country.lower() == "all" for country in countries):
                side_name = "yes" if str(self.cfg.outcome_side).lower() == "yes" else "no"
                side_idx = 0 if side_name == "yes" else 1
                requested = [
                    (outcome_coin(int(row["id"]), side_idx), side_name)
                    for row in catalog
                    if row.get("id") is not None
                ]
            else:
                requested = [(slugify(country), self.cfg.outcome_side) for country in countries]

        specs: List[MarketSpec] = []
        missing: List[str] = []
        for country_slug, side_name in requested:
            side_name = side_name.lower()
            side_idx = 1 if side_name == "no" else 0
            if country_slug.startswith("#"):
                symbol = country_slug
                display = symbol
                outcome_id = int(symbol[1:]) // 10
                try:
                    from zeus import outcomes as outcome_mod
                    resolved = outcome_mod.resolve_market(symbol)
                    if resolved:
                        display = str(resolved.get("name") or symbol)
                except Exception:
                    pass
                specs.append(
                    MarketSpec(
                        symbol=symbol,
                        sz_decimals=0,
                        display_name=display,
                        outcome_id=outcome_id,
                        outcome_side=side_name,
                        balance_coin=outcome_balance_coin(outcome_id, side_idx),
                    )
                )
                continue

            row = by_slug.get(country_slug)
            if not row:
                missing.append(country_slug)
                continue
            outcome_id = int(row["id"])
            symbol = outcome_coin(outcome_id, side_idx)
            display_name = str(row.get("name") or country_slug)
            specs.append(
                MarketSpec(
                    symbol=symbol,
                    sz_decimals=0,
                    max_leverage=1.0,
                    display_name=display_name,
                    outcome_id=outcome_id,
                    outcome_side=side_name,
                    balance_coin=outcome_balance_coin(outcome_id, side_idx),
                )
            )

        if missing:
            available = ", ".join(sorted(by_slug.keys())[:80])
            self.console.print(
                "Some Outcome markets were not found in outcomeMeta: "
                f"{', '.join(missing)}\nAvailable slugs: {available}",
                style="yellow",
            )
        if not specs:
            raise SystemExit("No HIP-4 Outcome markets selected.")
        return specs

    def scan_table(self) -> Table:
        table = Table(title="Discovered markets", box=box.SIMPLE_HEAVY)
        table.add_column("Market", style="bold cyan")
        table.add_column("API coin", style="magenta")
        table.add_column("Side", justify="center")
        table.add_column("Size dec", justify="right")
        for spec in self.specs:
            table.add_row(
                spec.display_name or spec.symbol,
                spec.symbol,
                spec.outcome_side or "-",
                str(spec.sz_decimals),
            )
        return table

    def start_ws(self) -> None:
        perp_dexs = ([self.cfg.perp_dex] if self.cfg.perp_dex and not self.cfg.worldcup
                     else ([] if self.cfg.worldcup else None))
        self.status = "connecting ws"
        with self.lock:
            self.ws_spot_state = None
            self.ws_open_orders = None
            self.ws_spot_at = 0.0
            self.ws_orders_at = 0.0
            self.ws_account_ready = False
            self.ws_account_pending = False
            self.ws_started_at = time.time()
        self.ws_info = Info(self.cfg.base_url, skip_ws=False, perp_dexs=perp_dexs, timeout=10,
                            **getattr(self, "_sdk_metadata", {}))
        if self.cfg.worldcup and self.outcome_meta:
            self.patch_outcome_assets(self.ws_info, self.outcome_meta)
        for symbol in self.states:
            self.ws_info.subscribe({"type": "bbo", "coin": symbol}, self.on_bbo)
            self.ws_info.subscribe({"type": "l2Book", "coin": symbol}, self.on_l2_book)
            if self.cfg.worldcup and self.cfg.outcome_policy != "legacy":
                self.ws_info.subscribe({"type": "trades", "coin": symbol}, self.on_market_trades)
        if self.cfg.account_address:
            self.ws_info.subscribe({"type": "userEvents", "user": self.cfg.account_address}, self.on_user_events)
            self.ws_info.subscribe({"type": "userFills", "user": self.cfg.account_address}, self.on_user_fills)
            self.ws_info.subscribe({"type": "orderUpdates", "user": self.cfg.account_address}, self.on_order_updates)
            # Full spot balances and all open orders. These are the account
            # hot path; REST is only startup/recovery/periodic verification.
            self.ws_info.subscribe({"type": "spotState", "user": self.cfg.account_address},
                                   self.on_spot_state)
            self.ws_info.subscribe({"type": "openOrders", "user": self.cfg.account_address, "dex": ""},
                                   self.on_open_orders)
        self.status = "ws live"

    def _ws_transport_alive(self) -> bool:
        manager = getattr(self.ws_info, "ws_manager", None)
        socket = getattr(manager, "ws", None) if manager is not None else None
        return bool(manager is not None and manager.ws_ready
                    and getattr(socket, "keep_running", False))

    def restart_ws_if_needed(self) -> None:
        now = time.time()
        transport_dead = self.ws_info is not None and not self._ws_transport_alive()
        if not transport_dead:
            # A quiet book or trade stream is normal. The periodic spotState /
            # openOrders snapshots are the true websocket heartbeat.
            if now - getattr(self, "ws_started_at", 0.0) < 15:
                return
            account_fresh = (self.ws_spot_at and now - self.ws_spot_at <= 30
                             and self.ws_orders_at and now - self.ws_orders_at <= 30)
            if account_fresh:
                return
            newest = max((st.book_received_at for st in self.states.values()), default=0.0)
            if not self.cfg.account_address and newest and now - newest <= 60:
                return
        if now - self.last_ws_restart_ts < 10:
            return
        self.last_ws_restart_ts = now
        self.status = "ws stale, reconnecting"
        try:
            if self.ws_info is not None:
                self.ws_info.disconnect_websocket()
        except Exception:
            pass
        try:
            self.start_ws()
        except Exception as exc:
            self.status = f"ws reconnect failed: {str(exc)[:80]}"

    # -------------------------------------------------------------- callbacks
    def on_bbo(self, data: Dict[str, Any]) -> None:
        try:
            payload = data.get("data", data)
            symbol = str(payload.get("coin", ""))
            bbo = payload.get("bbo", [])
            if len(bbo) != 2:
                return
            bid = safe_float((bbo[0] or {}).get("px"))
            ask = safe_float((bbo[1] or {}).get("px"))
            if not self.cfg.worldcup and (bid <= 0 or ask <= 0):
                return
            with self.lock:
                for local_symbol, st in self.states.items():
                    if coin_matches(local_symbol, symbol):
                        st.update_bbo(bid, ask, int(payload.get("time", 0) or 0), source="ws")
                        break
            self.wake.set()
        except Exception:
            return

    def on_l2_book(self, data: Dict[str, Any]) -> None:
        try:
            payload = data.get("data", data)
            symbol = str(payload.get("coin", ""))
            levels = payload.get("levels", [])
            if len(levels) < 2:
                return
            bid = safe_float(levels[0][0].get("px")) if levels[0] else 0.0
            ask = safe_float(levels[1][0].get("px")) if levels[1] else 0.0
            if not self.cfg.worldcup and (bid <= 0 or ask <= 0):
                return
            stamp_ms = int(payload.get("time", 0) or 0)

            with self.lock:
                for local_symbol, st in self.states.items():
                    if coin_matches(local_symbol, symbol):
                        if not st.update_bbo(bid, ask, stamp_ms, source="l2"):
                            return
                        st.book_bids = self._depth_levels(levels[0])
                        st.book_asks = self._depth_levels(levels[1])
                        st.book_depth_ts = stamp_ms/1000.0 if stamp_ms else time.time()
                        if st.last_error.startswith("REST bbo"):
                            st.last_error = ""
                        break
            self.wake.set()
        except Exception:
            return

    def on_market_trades(self, data):
        with self.lock:
            for trade in data.get("data", ()):
                st = self.states.get(trade.get("coin"))
                if st is not None:
                    st.adaptive_trades.append(trade)

    def _adaptive_flow(self, st, now):
        from zeus.outcome_adaptive import flow_per_minute
        from zeus.outcome_flow import flow_metrics
        if now - st.adaptive_flow_at >= 1:
            flow = flow_metrics(st.adaptive_trades, now)
            st.adaptive_buy_flow = flow_per_minute(flow, "buy")
            st.adaptive_sell_flow = flow_per_minute(flow, "sell")
            st.adaptive_flow_at = now
        return st.adaptive_sell_flow, st.adaptive_buy_flow

    def _adaptive_quote_gains(self, st, buy, request):
        from zeus.outcome_adaptive import expected_quote_value
        now = time.time()
        levels = st.book_bids if buy else st.book_asks
        if (not levels or now - st.book_depth_ts > self.cfg.stale_sec
                or levels[0][0] != (st.bid if buy else st.ask)):
            return None
        side = "bid" if buy else "ask"
        quantity = getattr(st, side + "_quantity")
        old_price = getattr(st, "quoted_" + side)
        rates = self._adaptive_flow(st, now)
        flow = rates[0 if buy else 1]
        kept = expected_quote_value(levels, old_price, quantity, quantity, buy, st.adaptive_trades, now, flow)
        moved = expected_quote_value(levels, request["limit_px"], request["sz"], 0, buy, st.adaptive_trades, now, flow)
        return moved >= kept * 1.20 and moved > kept if kept is not None and moved is not None else None

    @staticmethod
    def _depth_levels(rows):
        levels = [(safe_float(row.get("px")), safe_float(row.get("sz"))) for row in rows[:6]]
        return [(px, sz) for px, sz in levels if math.isfinite(px) and math.isfinite(sz) and px > 0 and sz > 0]

    def refresh_rest_bbos(self, force: bool = False) -> None:
        if self.cfg.rest_bbo_hz <= 0:
            return
        now = time.time()
        if not force and now < self.rest_backoff_until:
            return
        min_gap = 1.0 / max(self.cfg.rest_bbo_hz, 0.1)
        if not force and now - self.last_rest_sweep_ts < min_gap:
            return
        self.last_rest_sweep_ts = now
        draining = self.cfg.worldcup and self.rotation_requested()
        taker_drain = self.cfg.rotation_taker_enabled and draining and self._rotation_taker_intent()
        with self.lock:
            candidates = []
            for symbol, st in self.states.items():
                age, limit = self._book_age(st)
                rest_age = now - st.last_rest_book_ts if st.last_rest_book_ts > 0 else 999.0
                should_refresh = force or not st.has_bbo or age >= limit
                if draining and st.position > 0 and (
                        st.position * st.ask < EXCHANGE_MIN_ORDER_USD
                        or self._residual_ask_covers_position(st)):
                    should_refresh = should_refresh or not self._residual_book_fresh(st)
                if (taker_drain and st.position >= 1
                        and st.spread_bps <= self.cfg.rotation_taker_max_spread_bps):
                    # The maker tolerates quiet WS books. A rotation IOC also
                    # needs fresh depth from the very same snapshot as its bid.
                    should_refresh = (should_refresh or age >= self.cfg.stale_sec
                                      or now - st.book_depth_ts >= self.cfg.stale_sec
                                      or not st.book_bids or st.book_bids[0][0] != st.bid)
                if not should_refresh:
                    continue
                priority = 0.0
                if st.position >= 1.0:
                    priority += 100.0
                if not st.has_bbo:
                    priority += 80.0
                if age >= self.cfg.stale_sec:
                    priority += 60.0
                if math.isfinite(st.spread_bps) and st.spread_bps < self.cfg.max_spread_bps * 2.0:
                    priority += 30.0
                priority += min(20.0, age)
                candidates.append((priority, rest_age, symbol))
            candidates.sort(reverse=True)
            symbols = [symbol for _, _, symbol in candidates[: self.cfg.rest_max_per_sweep]]
        if not symbols:
            return

        workers = max(1, min(self.cfg.rest_workers, len(symbols)))
        updated = 0
        if getattr(self, "rest_pool", None) is None:
            self.rest_pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="outcome-bbo")
        requested_at = time.time()
        with self.lock:
            requested_versions = {symbol: self.states[symbol].book_revision for symbol in symbols}
        if self.rest_pool:
            pool = self.rest_pool
            futures = {pool.submit(self.fetch_rest_book, symbol): symbol for symbol in symbols}
            for future in as_completed(futures):
                symbol = futures[future]
                try:
                    bids, asks, stamp_ms = future.result()
                except RateLimited as exc:
                    self.rest_backoff_until = time.time() + max(
                        5.0, float(getattr(exc, 'retry_after', 0) or 0))
                    with self.lock:
                        if symbol in self.states:
                            self.states[symbol].last_error = f"REST bbo: {exc}"
                    continue
                except Exception as exc:
                    with self.lock:
                        if symbol in self.states:
                            self.states[symbol].last_error = f"REST bbo: {str(exc)[:80]}"
                    continue
                if not bids or not asks:
                    continue
                with self.lock:
                    st = self.states.get(symbol)
                    if st is None:
                        continue
                    st.last_rest_book_ts = time.time()
                    if (st.book_revision != requested_versions[symbol] or st.last_book_ts > requested_at
                            or not st.update_bbo(bids[0][0], asks[0][0], stamp_ms, source="rest")):
                        continue  # A newer WS/L2 message won while REST was in flight.
                    st.book_bids, st.book_asks = bids, asks
                    st.book_depth_ts = stamp_ms / 1000.0 if stamp_ms else 0.0
                    if st.last_error.startswith("REST bbo"):
                        st.last_error = ""
                    updated += 1
        if updated:
            self.status = f"ws+rest live ({updated} books)"
            self.wake.set()

    def fetch_rest_book(self, symbol):
        try:
            book = read_info(self.cfg.base_url, {"type": "l2Book", "coin": symbol, "nSigFigs": None}, timeout=1.5)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 429:
                raise RateLimited("429 backoff") from exc
            raise
        levels = book.get("levels", [[], []]) if isinstance(book, dict) else [[], []]
        bids = levels[0] if len(levels) > 0 else []
        asks = levels[1] if len(levels) > 1 else []
        bid = safe_float(bids[0].get("px")) if bids else 0.0
        ask = safe_float(asks[0].get("px")) if asks else 0.0
        if bid <= 0 or ask < bid:
            return [], [], 0
        bid_depth, ask_depth = self._depth_levels(bids), self._depth_levels(asks)
        if not bid_depth or not ask_depth or bid_depth[0][0] != bid or ask_depth[0][0] != ask:
            return [], [], 0
        return bid_depth, ask_depth, int(book.get("time") or 0)

    def fetch_rest_bbo(self, symbol: str) -> Tuple[float, float]:
        bids, asks, _ = self.fetch_rest_book(symbol)
        return bids[0][0] if bids else 0.0, asks[0][0] if asks else 0.0

    def on_user_fills(self, data: Dict[str, Any]) -> None:
        try:
            payload = data.get("data", data)
            fills = payload.get("fills", []) if isinstance(payload, dict) else []
            # Snapshots are sent on every (re)connect. They contain the fills
            # missed during a WS gap; _record_fills filters pre-session time and
            # deduplicates by tid.
            self._record_fills(fills)
        except Exception:
            return

    def on_user_events(self, data: Dict[str, Any]) -> None:
        try:
            payload = data.get("data", data)
            if not isinstance(payload, dict):
                return
            if "clearinghouseState" in payload and not self.cfg.worldcup:
                self._record_positions(payload["clearinghouseState"])
            self._record_fills(payload.get("fills", []))
        except Exception:
            return

    def on_spot_state(self, data: Dict[str, Any]) -> None:
        try:
            payload = data.get("data", data) if isinstance(data, dict) else {}
            spot = payload.get("spotState", payload) if isinstance(payload, dict) else None
            if not isinstance(spot, dict) or not isinstance(spot.get("balances"), list):
                return
            with self.lock:
                self.ws_spot_state = spot
                self.ws_spot_at = time.time()
            self._apply_ws_account()
        except Exception:
            return

    def on_open_orders(self, data: Dict[str, Any]) -> None:
        try:
            payload = data.get("data", data) if isinstance(data, dict) else {}
            orders = payload.get("orders") if isinstance(payload, dict) else None
            if not isinstance(orders, list):
                return
            with self.lock:
                self.ws_open_orders = orders
                self.ws_orders_at = time.time()
            self._apply_ws_account()
        except Exception:
            return

    def _apply_ws_account(self) -> None:
        with self.lock:
            spot, orders = self.ws_spot_state, self.ws_open_orders
        if spot is None or orders is None:
            return
        if time.time() < getattr(self, "account_settle_until", 0.0):
            self.ws_account_pending = True
            return
        try:
            self._apply_account_snapshot(spot, orders, source="ws")
        except Exception:
            with self.lock:
                for state in self.states.values():
                    state.last_action = "ws account snapshot invalid"
                self.ws_account_ready = False

    def apply_pending_ws_account(self) -> None:
        """Apply the latest snapshot once the local fill/order settling ends."""
        if not getattr(self, "ws_account_pending", False):
            return
        if time.time() < getattr(self, "account_settle_until", 0.0):
            return
        self.ws_account_pending = False
        self._apply_ws_account()

    def account_ready(self, max_age: float = 10.0) -> bool:
        now = time.time()
        return bool(getattr(self, "ws_account_ready", False)
                    and now - getattr(self, "ws_spot_at", 0.0) <= max_age
                    and now - getattr(self, "ws_orders_at", 0.0) <= max_age)

    def on_order_updates(self, data: Dict[str, Any]) -> None:
        try:
            payload = data.get("data", data)
            updates = payload if isinstance(payload, list) else payload.get("orders", [])
            terminal = ("fill", "cancel", "reject", "margin", "badalo", "reduceonly", "expired")
            changed = False
            rejection_error = None
            with self.lock:
                for update in updates or []:
                    order = update.get("order", update) if isinstance(update, dict) else {}
                    coin = order.get("coin")
                    oid = int(order.get("oid", update.get("oid", 0)) or 0)
                    if not oid:
                        continue
                    status = str(update.get("status", "")).lower().replace("_", "")
                    for st in self.states.values():
                        if not coin_matches(st.spec.symbol, coin):
                            continue
                        if any(marker in status for marker in terminal):
                            self._mark_terminal(oid)
                            if "fill" in status or "reject" in status:
                                st.reconcile_required = True
                                changed = True
                            if st.bid_oid == oid:
                                st.bid_oid = None
                                st.bid_quantity = 0.0
                                st.reconcile_required = True
                                changed = True
                            if st.ask_oid == oid:
                                st.ask_oid = None
                                st.ask_quantity = 0.0
                                st.reconcile_required = True
                                changed = True
                            if "reject" in status:
                                self.stats.rejected += 1
                                st.last_error = status
                                rejection_error = f"Order rejected: {status}"
                        elif status in {"open", "resting"}:
                            if oid in getattr(self, "terminal_oids", {}):
                                continue  # a stale frame cannot resurrect it
                            side = str(order.get("side", "")).upper()
                            if side not in {'A', 'B'}:
                                continue
                            prefix = 'bid' if side == 'B' else 'ask'
                            old_oid = getattr(st, prefix+'_oid')
                            old_qty = getattr(st, prefix+'_quantity')
                            price = safe_float(order.get('limitPx'))
                            quantity = safe_float(order.get('sz'))
                            if (old_oid not in (None, oid) or not math.isfinite(price)
                                    or price <= 0 or not math.isfinite(quantity) or quantity <= 0
                                    or old_oid == oid and old_qty > 0 and quantity > old_qty+1e-9):
                                # Incomplete/reordered events must not turn a
                                # funded resting order into a zero-size quote.
                                st.reconcile_required = True
                                changed = True
                                continue
                            if old_oid != oid or abs(old_qty-quantity) > 1e-9:
                                st.reconcile_required = True
                            setattr(st, prefix+'_oid', oid)
                            setattr(st, 'quoted_'+prefix, price)
                            setattr(st, prefix+'_quantity', quantity)
                            if old_oid != oid or getattr(st, prefix+'_order_ts') <= 0:
                                stamp = safe_float(order.get('timestamp'))/1000
                                now = time.time()
                                setattr(st, prefix+'_order_ts', stamp if 0 < stamp <= now+1 else now)
                            changed = True
                if changed:
                    self._bump_account()
            if changed:
                self.wake.set()
            if rejection_error:
                self._pause_execution(rejection_error)
        except Exception:
            return

    def _record_positions(self, clearinghouse_state: Dict[str, Any]) -> None:
        with self.lock:
            found = {symbol: False for symbol in self.states}
            for entry in clearinghouse_state.get("assetPositions", []):
                pos = entry.get("position", {})
                coin = pos.get("coin")
                for symbol, st in self.states.items():
                    if coin_matches(symbol, coin):
                        st.position = safe_float(pos.get("szi"))
                        st.unrealized_pnl = safe_float(pos.get("unrealizedPnl"))
                        st.margin_used = safe_float(pos.get("marginUsed"))
                        found[symbol] = True
            for symbol, was_found in found.items():
                if not was_found:
                    self.states[symbol].position = 0.0
                    self.states[symbol].unrealized_pnl = 0.0
                    self.states[symbol].margin_used = 0.0

    def _record_fills(self, fills: Iterable[Dict[str, Any]]) -> None:
        changed = False
        with self.lock:
            for fill in fills or []:
                if fill.get("time") and safe_float(fill["time"]) < self.stats.start_ts * 1000:
                    continue  # initial WS history belongs to an earlier session
                coin = fill.get("coin")
                state = next((st for st in self.states.values() if coin_matches(st.spec.symbol, coin)), None)
                if state is None:
                    continue
                tid = str(fill.get("tid") or fill.get("hash") or "")
                if tid and tid in self.stats.processed_fills:
                    continue
                if tid:
                    self.stats.processed_fills.add(tid)

                px = safe_float(fill.get("px"))
                sz = safe_float(fill.get("sz"))
                fee = safe_float(fill.get("fee"))
                closed = safe_float(fill.get("closedPnl"))
                self.stats.volume_usd += px * sz
                self.stats.fees_paid += fee
                self.stats.gross_closed_pnl += closed
                self.stats.fills += 1
                if self.cfg.auto_group_id:
                    raw_oid = str(fill.get("oid") or "")
                    oid = int(raw_oid) if raw_oid.isdecimal() else 0
                    capture_event("fill", state.spec.symbol, {
                        "session": self.safety.session_id, "policy": self.cfg.outcome_policy,
                        "tid": tid, "oid": oid, "crossed": fill.get("crossed"),
                        "owned": oid in getattr(self.safety, "owned", ()),
                        "stamp": safe_float(fill.get("time")) / 1000 or time.time(),
                        "volume": px * sz, "gross": closed, "fee": fee})
                self.last_fill_at = max(getattr(self, "last_fill_at", 0), safe_float(fill.get("time"))/1000 or time.time())
                self.stats.best_net_pnl = max(self.stats.best_net_pnl, self.stats.net_pnl)

                side = str(fill.get("side", "")).upper()
                direction = str(fill.get("dir", "")).lower()
                # startPosition is the exchange-authoritative balance before
                # this fill, so the average entry survives a concurrent sync.
                before = safe_float(fill.get("startPosition"), state.position)
                same_position = abs(state.position-before) < 1e-9
                if side == "B" or direction in ("open long", "close short"):
                    if self.cfg.worldcup:
                        if same_position and before <= 0:
                            state.avg_entry_px = px
                            state.entry_basis_source = 'fills'
                        elif same_position and state.avg_entry_px > 0:
                            state.avg_entry_px = (state.avg_entry_px * before + px * sz) / (before + sz)
                            state.entry_basis_source = 'fills'
                        # If REST already includes this fill, retain its newer
                        # entry basis. Reconciliation below precedes new orders.
                    state.position = round_size(before + sz, state.spec.sz_decimals)
                elif side in ("A", "S") or direction in ("open short", "close long"):
                    state.position = round_size(before - sz, state.spec.sz_decimals)
                    if self.cfg.worldcup and before - sz < 1.0:
                        state.avg_entry_px = 0.0
                        state.entry_basis_source = 'unknown'
                        state.drain_started_at = 0.0
                state.last_action = f"fill {side or '?'} {sz:g} @ {px:g}"
                state.reconcile_required = True
                changed = True
            if changed:
                self._bump_account()
        if changed:
            self.wake.set()

    # -------------------------------------------------------------- sync/risk
    def _bump_account(self):
        self.account_revision = getattr(self, "account_revision", 0) + 1
        self.account_settle_until = time.time() + 1.0

    def _mark_terminal(self, oid) -> None:
        """Remember an order the exchange proved dead (fill/cancel/reject).

        A lagging websocket snapshot can still contain that oid. Keeping it in
        this short-lived set prevents the bot from resurrecting the order and
        then opening/cancelling the same price again.
        """
        try:
            oid = int(oid)
        except (TypeError, ValueError):
            return
        term = getattr(self, "terminal_oids", None)
        if term is None:
            term = self.terminal_oids = {}
        if oid > 0:
            term[oid] = time.time()

    def _clear_terminal(self, oid) -> None:
        term = getattr(self, "terminal_oids", None)
        if term:
            term.pop(int(oid), None)

    def _trim_terminal(self) -> None:
        term = getattr(self, "terminal_oids", None) or {}
        cutoff = time.time() - 120
        self.terminal_oids = {oid: at for oid, at in term.items()
                              if at >= cutoff}

    def _apply_account_snapshot(self, spot_state, orders, *, revision=None,
                                source="rest", sync_started=None) -> bool:
        if source == "ws" and time.time() < getattr(self, "account_settle_until", 0.0):
            # A fill/order event is newer than this snapshot; wait for the next
            # WS pair (or the periodic REST proof) instead of moving the
            # position backwards.
            return False
        if not isinstance(spot_state, dict) or not isinstance(spot_state.get("balances"), list):
            raise ValueError("Invalid spot account response")
        if not isinstance(orders, list) or any(
                not isinstance(order, dict) or not order.get("coin")
                or int(order.get("oid", 0)) <= 0 or order.get("side") not in {"A", "B"}
                or finite(order.get("limitPx")) <= 0 for order in orders):
            raise ValueError("Invalid open orders response")
        balances = {str(balance.get("coin")): balance
                    for balance in spot_state.get("balances", [])}
        available = {}
        entry_notionals = {}
        for coin, balance in balances.items():
            total, hold = finite(balance["total"]), finite(balance["hold"])
            if total < 0 or hold < 0 or hold > total + 1e-9:
                raise ValueError("Invalid spot balance or reservation")
            available[coin] = max(0.0, total - hold)
            if 'entryNtl' in balance:
                entry = finite(balance['entryNtl'])
                if entry < 0:
                    raise ValueError('Invalid spot entry notional')
                entry_notionals[coin] = entry
        with self.lock:
            if revision is not None and revision != getattr(self, "account_revision", 0):
                return False  # a websocket update overtook this REST snapshot
            previous = {(s.spec.symbol, side): (getattr(s, f"{side}_oid"),
                                                getattr(s, f"{side}_order_ts"))
                        for s in self.states.values() for side in ("bid", "ask")}
            self.available_usdc = available.get("USDC", 0.0)
            dust_coins = set()
            dust_usd_by_coin = {}
            for coin, balance in balances.items():
                if not str(coin).startswith("+"):
                    continue
                qty = finite(balance["total"])
                entry = finite(balance.get("entryNtl") or 0)
                # Fewer than 10 tokens is unsellable at the $1 outcome cap;
                # a sub-$10 entry value is dust even when the lot is larger.
                if 0 < qty < UNSELLABLE_TOKENS_WITHOUT_MARK or (0 < entry < 10.0):
                    dust_coins.add(str(coin))
                    dust_usd_by_coin[str(coin)] = entry
            self.dust_coins = dust_coins
            self.dust_usd_by_coin = dust_usd_by_coin
            self.dust_positions = len(dust_coins)
            self.dust_usd = sum(dust_usd_by_coin.values())
            for state in self.states.values():
                if state.spec.balance_coin:
                    bal = balances.get(state.spec.balance_coin, {})
                    state.position = finite(bal["total"]) if bal else 0.0
                    state.available_position = available.get(state.spec.balance_coin, 0.0)
                    state.margin_used = 0.0
                    if state.position < 1.0:
                        state.avg_entry_px = 0.0
                        state.entry_basis_source = 'unknown'
                        state.drain_started_at = 0.0
                    elif entry_notionals.get(state.spec.balance_coin, 0) > 0:
                        state.avg_entry_px = entry_notionals[state.spec.balance_coin] / state.position
                        state.entry_basis_source = 'exchange'
            terminal = getattr(self, "terminal_oids", {})
            if source == "ws":
                # Merge the full snapshot. A local oid acknowledged after the
                # snapshot was generated must not be cleared by a lagging
                # openOrders frame; that caused an open/cancel loop at the
                # same price. Only terminal events or a strict REST proof
                # clear a local oid.
                by_side = {}
                for order in orders or []:
                    oid = int(order.get("oid", 0) or 0)
                    if oid in terminal:
                        continue
                    side = str(order.get("side", "")).upper()
                    if side not in {"A", "B"}:
                        continue
                    for state in self.states.values():
                        if coin_matches(state.spec.symbol, order.get("coin")):
                            by_side.setdefault((state.spec.symbol, side), []).append(order)
                for state in self.states.values():
                    unconfirmed = False
                    for side, prefix in (("B", "bid"), ("A", "ask")):
                        oid = getattr(state, prefix + "_oid")
                        if oid in terminal:
                            setattr(state, prefix + "_oid", None)
                            setattr(state, prefix + "_quantity", 0.0)
                            continue
                        item = by_side.get((state.spec.symbol, side))
                        if item:
                            item = next((candidate for candidate in item
                                         if int(candidate.get("oid", 0) or 0) == oid), item[0])
                        if not item:
                            # Keep a possibly-new local order. The one-second
                            # settle window above already filters frames sent
                            # before the local acknowledgement.
                            unconfirmed = unconfirmed or bool(oid)
                            continue
                        item_oid = int(item.get("oid", 0) or 0)
                        if oid and item_oid != oid:
                            unconfirmed = True
                            continue  # a newer local ack wins until REST proof
                        setattr(state, prefix + "_oid", item_oid)
                        setattr(state, "quoted_" + prefix, safe_float(item.get("limitPx")))
                        setattr(state, prefix + "_quantity", safe_float(item.get("sz")))
                        old_oid, old_ts = previous[(state.spec.symbol, prefix)]
                        setattr(state, prefix + "_order_ts",
                                old_ts if old_oid == item_oid else time.time())
                    if state.reconcile_required and not unconfirmed:
                        state.reconcile_required = False
                self.safety.account_known = True
                self._trim_terminal()
                self.account_revision = getattr(self, "account_revision", 0) + 1
                self.ws_account_ready = True
            else:
                for state in self.states.values():
                    state.bid_oid = None
                    state.ask_oid = None
                    state.quoted_bid = 0.0
                    state.quoted_ask = 0.0
                    state.bid_quantity = state.ask_quantity = 0.0
                    state.reconcile_required = False
                self.safety.account_known = True
                for order in orders or []:
                    coin = order.get("coin")
                    oid = int(order.get("oid", 0) or 0)
                    if oid in terminal:
                        continue
                    side = str(order.get("side", "")).upper()
                    for state in self.states.values():
                        if coin_matches(state.spec.symbol, coin):
                            if side == "B":
                                state.bid_oid = oid
                                state.quoted_bid = safe_float(order.get("limitPx"))
                                state.bid_quantity = safe_float(order.get("sz"))
                                old_oid, old_ts = previous[(state.spec.symbol, "bid")]
                                state.bid_order_ts = old_ts if old_oid == oid else time.time()
                            else:
                                state.ask_oid = oid
                                state.quoted_ask = safe_float(order.get("limitPx"))
                                state.ask_quantity = safe_float(order.get("sz"))
                                old_oid, old_ts = previous[(state.spec.symbol, "ask")]
                                state.ask_order_ts = old_ts if old_oid == oid else time.time()
                self._trim_terminal()
        self.account_synced_at = time.time()
        if sync_started is not None:
            self.account_sync_ms = (time.perf_counter()-sync_started)*1000
        self.account_retry_at = 0.0
        return True

    def sync_account(self, force=False) -> bool:
        if not self.cfg.account_address:
            return False
        if not force and time.time() < getattr(self, 'account_retry_at', 0.0):
            return False
        with self.lock:
            revision = getattr(self, "account_revision", 0)
        sync_started = time.perf_counter()
        if not self.cfg.worldcup:
            try:
                self._record_positions(self.info.user_state(self.cfg.account_address, dex=self.cfg.perp_dex))
                orders = self.info.open_orders(self.cfg.account_address, dex=self.cfg.perp_dex)
                if not isinstance(orders, list) or any(
                        not isinstance(order, dict) or not order.get("coin")
                        or int(order.get("oid", 0)) <= 0 or order.get("side") not in {"A", "B"}
                        or finite(order.get("limitPx")) <= 0 for order in orders):
                    raise ValueError("Invalid open orders response")
            except Exception as exc:
                self.account_retry_at = time.time() + 2.0
                self._pause_execution(f"Account synchronization failed: {exc}")
                return False
            with self.lock:
                if revision != getattr(self, "account_revision", 0):
                    return False
                previous = {(s.spec.symbol, side): (getattr(s, f"{side}_oid"), getattr(s, f"{side}_order_ts"))
                            for s in self.states.values() for side in ("bid", "ask")}
                for state in self.states.values():
                    state.bid_oid = None
                    state.ask_oid = None
                    state.quoted_bid = state.quoted_ask = 0.0
                    state.bid_quantity = state.ask_quantity = 0.0
                    state.reconcile_required = False
                self.safety.account_known = True
                for order in orders:
                    coin = order.get("coin")
                    oid = int(order.get("oid", 0) or 0)
                    side = str(order.get("side", "")).upper()
                    for state in self.states.values():
                        if coin_matches(state.spec.symbol, coin):
                            if side == "B":
                                state.bid_oid = oid
                                state.quoted_bid = safe_float(order.get("limitPx"))
                                state.bid_quantity = safe_float(order.get("sz"))
                                old_oid, old_ts = previous[(state.spec.symbol, "bid")]
                                state.bid_order_ts = old_ts if old_oid == oid else time.time()
                            else:
                                state.ask_oid = oid
                                state.quoted_ask = safe_float(order.get("limitPx"))
                                state.ask_quantity = safe_float(order.get("sz"))
                                old_oid, old_ts = previous[(state.spec.symbol, "ask")]
                                state.ask_order_ts = old_ts if old_oid == oid else time.time()
            self.account_synced_at = time.time()
            self.account_sync_ms = (time.perf_counter()-sync_started)*1000
            self.account_retry_at = 0.0
            return True
        try:
            reader = getattr(self, "account_reader", None)
            if reader is not None:
                spot_state, orders = reader.snapshot()
            else:
                spot_state = self.info.spot_user_state(self.cfg.account_address)
                orders = self.info.open_orders(self.cfg.account_address, dex="")
            return self._apply_account_snapshot(
                spot_state, orders, revision=revision, source="rest",
                sync_started=sync_started)
        except RateLimited as exc:
            reader = getattr(self, "account_reader", None)
            delay = float(getattr(reader, "backoff_sec", 0) or 2.0)
            self.account_retry_at = time.time() + max(2.0, delay)
            with self.lock:
                for state in self.states.values():
                    state.last_action = "account rate limited; retrying"
            return False
        except Exception as exc:
            self.account_retry_at = time.time() + 2.0
            self._pause_execution(f"Account synchronization failed: {exc}")
            return False

    def _book_age(self, st: MarketState) -> Tuple[float, float]:
        """(age, freshness limit): WS receipt for live books, price stamp otherwise."""
        if st.book_source in ("ws", "l2") and st.book_received_at:
            stamp = min(st.book_received_at, st.last_book_ts) if self.cfg.worldcup else st.book_received_at
            limit = OUTCOME_WS_BOOK_MAX_AGE_SEC if self.cfg.worldcup else 60.0
            return max(0.0, time.time() - stamp), limit
        stamp = st.last_book_ts or st.book_received_at
        return (max(0.0, time.time() - stamp) if stamp else math.inf,
                self.cfg.stale_sec)

    def _book_fresh(self, st: MarketState) -> bool:
        if not st.has_bbo:
            return False
        age, limit = self._book_age(st)
        return age <= limit

    def dust_cap_reason(self, st: Optional[MarketState]) -> Optional[str]:
        """Pause new markets when the account already carries too many <$10 balances."""
        if not self.cfg.worldcup:
            return None
        coins = getattr(self, "dust_coins", set()) or set()
        current = st.spec.balance_coin if st is not None else None
        positions = int(getattr(self, "dust_positions", 0) or 0)
        usd = float(getattr(self, "dust_usd", 0.0) or 0.0)
        by_coin = getattr(self, "dust_usd_by_coin", {}) or {}
        if current and current in coins:
            # The current market may still be topped up to a sellable size.
            positions -= 1
            usd -= float(by_coin.get(current, 0.0) or 0.0)
        positions = max(0, positions)
        usd = max(0.0, usd)
        limit = int(self.cfg.max_dust_positions)
        if limit > 0 and positions >= limit:
            return f"Trop de positions < $10 ({positions}); nouveaux achats en pause"
        if self.cfg.max_dust_usd > 0 and usd >= self.cfg.max_dust_usd:
            return f"Trop de poussière (${usd:.2f} < $10); nouveaux achats en pause"
        return None

    def risk_block_reason(self, st: MarketState, closing_inventory: bool = False) -> Optional[str]:
        net_risk_pnl = self.stats.net_pnl + self.cfg.risk_pnl_carry
        # Outcome exits are passive sells; a session stop-loss must never
        # block them. HIP-3 keeps its original stop-loss behaviour.
        closing_outcome = closing_inventory and self.cfg.worldcup
        if not closing_outcome and net_risk_pnl <= -abs(self.cfg.stop_loss_usd):
            return f"session stop loss {fmt_usd(net_risk_pnl)}"
        if not closing_outcome and self.cfg.take_profit_usd > 0 and self.stats.net_pnl >= self.cfg.take_profit_usd:
            return f"session take profit {fmt_usd(self.stats.net_pnl)}"
        if not closing_inventory and self.cfg.worldcup and self.rotation_requested():
            return getattr(self, "exit_reason", "") or "Maker exit requested; new bids paused"
        if not st.has_bbo:
            return "waiting bbo"
        if not self._book_fresh(st):
            return f"stale feed {fmt_age(st.book_received_at or st.last_book_ts)}"
        if self.cfg.worldcup and not closing_inventory and time.time() < st.inventory_stop_until:
            return 'Inventory stop cooldown; new bids paused'
        if (self.cfg.auto_max_spread_bps is not None and not closing_inventory
                and st.spread_bps > self.cfg.auto_max_spread_bps):
            return f"auto spread {st.spread_bps:.3f}bps > {self.cfg.auto_max_spread_bps:.3f}bps"
        if self.cfg.boosted and not closing_inventory:
            from zeus.outcome_boosted import entry_allowed
            fee = self.cfg.boosted_fee_bps
            if self.cfg.boosted_scales:
                from zeus.outcome_costs import closing_rate, maker_profile
                try:
                    fee = 10000 * closing_rate(maker_profile(self.cfg.account_address), *self.cfg.boosted_scales)
                except (TypeError, ValueError):
                    fee = None
            if not entry_allowed(self.maker_quote_px(st, True), self.maker_quote_px(st, False), fee):
                return "Boosted : coût estimé hors cible ou frais indisponibles"
        # Le gate de spread protège le TAKER (croiser un spread large coûte cher).
        # En maker on ne croise jamais: un spread large est au contraire le
        # moment où la quote passive capture le plus.
        if not self.cfg.is_maker and not closing_inventory and st.spread_bps >= self.cfg.max_spread_bps:
            return f"spread {st.spread_bps:.3f}bps >= {self.cfg.max_spread_bps:.3f}bps"
        return None

    def quote_size(self, st: MarketState) -> float:
        if st.mid <= 0:
            return 0.0
        raw = self.cfg.order_usd / st.mid
        size = round_size(raw, st.spec.sz_decimals)
        if st.spec.sz_decimals == 0:
            size = max(1.0, math.floor(size))
        return size

    def maker_quote_px(self, st: MarketState, is_buy: bool) -> float:
        if self.cfg.worldcup:
            return round_outcome_sell_px(st.bid) if is_buy else round_outcome_buy_px(st.ask)
        if self.cfg.maker_spread_pct is None:
            offset = max(0.0, self.cfg.maker_offset_pct) / 100.0
            return (round_outcome_sell_px(st.bid * (1.0 - offset)) if is_buy
                    else round_outcome_buy_px(st.ask * (1.0 + offset)))
        # Do not chase our own improved BBO on each market-data update.
        own_oid = st.bid_oid if is_buy else st.ask_oid
        own_px = st.quoted_bid if is_buy else st.quoted_ask
        touch = st.bid if is_buy else st.ask
        if own_oid and abs(own_px - touch) < 1e-9:
            return own_px
        half_width = min(st.ask - st.bid, st.mid * self.cfg.maker_spread_pct / 100.0) / 2.0
        # Round away from mid: never tighten more than the requested spread.
        if is_buy:
            px = max(st.bid, round_outcome_sell_px(st.mid - half_width))
            return px if px < st.ask else st.bid
        px = min(st.ask, round_outcome_buy_px(st.mid + half_width))
        return px if px > st.bid else st.ask

    def desired_spot_no_order(self, st: MarketState) -> Tuple[Optional[Dict[str, Any]], str]:
        side_label = (st.spec.outcome_side or self.cfg.outcome_side).upper()
        pos_usd = st.position_usd
        cap = abs(self.cfg.max_position_usd)
        slip = max(0.0, self.cfg.market_slippage_bps) / 10_000.0
        has_no_inventory = st.position >= 1.0
        maker = self.cfg.is_maker
        if self.cfg.worldcup and not has_no_inventory and self.rotation_requested():
            return None, "Maker exit: new purchases blocked"
        # Maker: target spread around mid, rounded to remain passive.
        # Taker: IOC qui croise avec un peu de slip.
        tif = "Alo" if maker else "Ioc"
        mode_tag = "maker" if maker else "market"

        if has_no_inventory:
            max_sell_size = math.floor(st.position)
            sell_size = float(max_sell_size)
            if sell_size <= 0:
                return None, "sell size=0"
            if maker:
                px = self.maker_quote_px(st, is_buy=False)
            else:
                px = round_outcome_sell_px(st.bid * (1.0 - slip))
            return (
                {
                    "coin": st.spec.symbol,
                    "is_buy": False,
                    "sz": sell_size,
                    "limit_px": round_px_wire(px),
                    "order_type": {"limit": {"tif": tif}},
                    "reduce_only": False,
                },
                f"SELL {side_label} {mode_tag} {sell_size:g} value ${sell_size * px:.2f}"
                + (" wide-exit" if st.spread_bps >= self.cfg.max_spread_bps else ""),
            )

        if pos_usd >= cap:
            return None, "inventory cap"
        dust_reason = self.dust_cap_reason(st)
        if dust_reason:
            return None, dust_reason
        target_usd = max(self.cfg.order_usd, self.cfg.min_order_usd)
        max_buy_usd = max(0.0, min(target_usd, cap - max(0.0, pos_usd)))
        if max_buy_usd < self.cfg.min_order_usd:
            return None, f"cap leaves {max_buy_usd:.2f}<${self.cfg.min_order_usd:.2f}"
        if maker:
            px = self.maker_quote_px(st, is_buy=True)
        else:
            px = round_outcome_buy_px(st.ask * (1.0 + slip))
        buy_size = float(math.floor(max_buy_usd / max(px, 1e-9)))
        if buy_size * px < self.cfg.min_order_usd:
            buy_size = float(math.ceil(self.cfg.min_order_usd / max(px, 1e-9)))
            if buy_size * px > max_buy_usd + 1e-9:
                # The residual cap cannot fit one valid minimum order; a
                # larger order would breach the user's position cap.
                return None, f"cap leaves {max_buy_usd:.2f}<${self.cfg.min_order_usd:.2f} at one share"
        if buy_size <= 0:
            return None, "buy size=0"
        return (
            {
                "coin": st.spec.symbol,
                "is_buy": True,
                "sz": buy_size,
                "limit_px": round_px_wire(px),
                "order_type": {"limit": {"tif": tif}},
                "reduce_only": False,
            },
            f"BUY {side_label} {mode_tag} {buy_size:g} value ${buy_size * px:.2f}",
        )

    # ------------------------------------------------------------ order logic
    def _session_target_reason(self):
        from zeus.session_targets import finish_reason, market_cutoff_reason
        now = time.time()
        return (finish_reason({'session_expires_at': self.cfg.session_expires_at,
                               'target_volume_usd': self.cfg.target_volume_usd,
                               'session_volume_carry': self.cfg.session_volume_carry}, self.stats.volume_usd, now)
                or market_cutoff_reason(self.cfg.outcome_entry_cutoff, now))

    def rotation_requested(self) -> bool:
        return bool(self._session_target_reason() or getattr(self.cfg, "resume_exit", False) or getattr(self, "exit_reason", "")
                    or self.cfg.stop_file and os.path.exists(self.cfg.stop_file)
                    or self.cfg.rotation_file and os.path.exists(self.cfg.rotation_file))

    def residual_dust(self, st: MarketState) -> Optional[Dict[str, float]]:
        """Test a new maker sale, using the cap only for inherently tiny lots."""
        raw = float(st.position)
        if raw <= 1e-9:
            return None
        qty = round_size(raw, st.spec.sz_decimals)
        mark = OUTCOME_MAX_PRICE
        if self._residual_book_fresh(st):
            ask = self.maker_quote_px(st, False)
            if st.bid < ask <= OUTCOME_MAX_PRICE:
                mark = ask
        if qty * mark >= EXCHANGE_MIN_ORDER_USD:
            return None
        return {"qty": raw, "mark": mark, "notional": qty * mark,
                "cost_usd": raw * float(st.avg_entry_px or 0.0)}

    def _residual_book_fresh(self, st: MarketState) -> bool:
        stamp = st.book_received_at or st.last_book_ts
        return bool(st.has_bbo and stamp and time.time() - stamp <= self.cfg.stale_sec)

    @staticmethod
    def _residual_ask_covers_position(st: MarketState) -> bool:
        return bool(st.ask_oid and 0 < st.ask_quantity * st.quoted_ask < EXCHANGE_MIN_ORDER_USD
                    and abs(st.ask_quantity - st.position) <= 1e-9)

    def _residual_ask_deadline(self, st: MarketState) -> float:
        metadata = self.safety.metadata
        previous = metadata.get("residual_ask_grace") or {}
        if previous.get("oid") == st.ask_oid and previous.get("market") == st.spec.symbol:
            return float(previous["until"])
        deadline = time.time() + RESIDUAL_ASK_GRACE_SEC
        metadata["residual_ask_grace"] = {"oid": st.ask_oid, "market": st.spec.symbol, "until": deadline}
        if not self.safety.publish():
            raise RuntimeError("Residual ask grace journal unavailable")
        return deadline

    def _residual_ask_touch_deadline(self, st: MarketState, deadline: float) -> float:
        if deadline and st.quoted_ask <= self.maker_quote_px(st, False) + 1e-12:
            return deadline + RESIDUAL_ASK_TOUCH_GRACE_SEC - RESIDUAL_ASK_GRACE_SEC
        return deadline

    def _suppress_dust(self, rows):
        """Publish independently observed, attributed residuals with no open orders."""
        clean, residual = [], {}
        metadata = self.safety.metadata
        for symbol, position, orders in rows:
            st = self.states.get(symbol)
            with self.lock:
                dust = self.residual_dust(st) if st is not None and not orders else None
            if (dust is not None and abs(float(position) - dust["qty"]) <= 1e-9
                    and self.safety.exposure_started
                    and abs(self._attributed_inventory(symbol) - position) <= 1e-9):
                with self.lock:
                    dust = self.residual_dust(st)
                if dust is not None and abs(float(position) - dust["qty"]) <= 1e-9:
                    residual[symbol] = {**dust, "at": time.time()}
                    position = 0.0
            clean.append((symbol, position, orders))
        self.residual_dusts = residual
        previous = metadata.get("residual_dust", {})
        if previous or residual:
            if {s: d["qty"] for s, d in residual.items()} != {
                    s: d.get("qty") for s, d in previous.items()}:
                metadata["residual_dust"] = residual
                if not self.safety.publish():
                    raise RuntimeError("Residual inventory journal unavailable")
        return clean

    def _attributed_inventory(self, symbol):
        from zeus.outcome_stop import attributable_inventory
        metadata = self.safety.metadata
        return attributable_inventory(self.info, self.cfg.account_address, symbol,
            self.safety.owned, metadata.get("attribution_started") or metadata.get("started"))

    def _standard_ask_size(self, price):
        return max(math.ceil(EXCHANGE_MIN_ORDER_USD / price), math.floor(self.cfg.order_usd / price))

    def _ask_leaves_no_sellable_lot(self, st: MarketState, sell_qty: float) -> bool:
        return sell_qty > 0 and max(0, st.position - sell_qty) * self.maker_quote_px(
            st, False) < EXCHANGE_MIN_ORDER_USD

    def _auto_finishing_inventory(self, st: MarketState, ask) -> bool:
        if not self.cfg.auto_group_id:
            return False
        if st.ask_oid:
            return self._ask_leaves_no_sellable_lot(st, st.ask_quantity)
        if ask:
            return self._ask_leaves_no_sellable_lot(st, ask["sz"])
        if st.bid_oid:
            return False
        # A canceled ask can still reserve tokens until the account update.
        # Give its replacement priority before opening a bid we would pull.
        price = self.maker_quote_px(st, False)
        position = math.floor(st.position)
        if price <= 0 or position * price < EXCHANGE_MIN_ORDER_USD:
            return False
        size = position if self.cfg.outcome_policy == "adaptive" else min(
            position, self._standard_ask_size(price))
        return self._ask_leaves_no_sellable_lot(st, size)

    def bilateral_requests(self, st: MarketState) -> Dict[bool, Dict[str, Any]]:
        """One funded bid and one inventory-backed ask. Existing holds count once."""
        requests_out = {}
        bid = self.maker_quote_px(st, True)
        ask = self.maker_quote_px(st, False)
        if not 0 < bid < ask < 1:
            return requests_out
        held_ask = st.ask_quantity if st.ask_oid else 0.0
        draining = self.rotation_requested()
        # An exit sells the whole attributable inventory at the best ask.
        # Normal quoting keeps the configured order-size bound.
        available = min(math.floor(st.available_position + held_ask), math.floor(st.position))
        sell_qty = available if draining or self.cfg.outcome_policy == "adaptive" else min(
            available, self._standard_ask_size(ask))
        if 0 < sell_qty < available and (available - sell_qty) * ask < EXCHANGE_MIN_ORDER_USD:
            sell_qty = available
        # If a small bid remainder can fill after this ask, keep a sellable
        # lot of existing inventory instead of leaving those buy fills alone.
        bid_remainder = st.bid_quantity * st.quoted_bid
        small_bid = min(2 * EXCHANGE_MIN_ORDER_USD, self.cfg.min_order_usd - st.quoted_bid)
        if not draining and st.bid_oid and 0 < bid_remainder < small_bid:
            minimum_lot = math.ceil(EXCHANGE_MIN_ORDER_USD / ask)
            sell_qty = min(sell_qty, max(0, available - minimum_lot))
        # A new sell below the venue minimum is rejected. Keep an already
        # accepted partial ask (it can fill in a larger sweep), but never send
        # a fresh impossible order: that only creates a reject/recover loop.
        if sell_qty and sell_qty * ask < EXCHANGE_MIN_ORDER_USD:
            sell_qty = 0
        risk_exit = self.risk_block_reason(st, closing_inventory=False)
        full_size = self.cfg.full_size_quotes
        partial_ask = (full_size and not sell_qty and st.ask_oid
                       and 0 < st.ask_quantity * st.quoted_ask < EXCHANGE_MIN_ORDER_USD
                       and st.ask_quantity <= min(st.position, st.available_position+held_ask)
                       and st.quoted_ask > st.bid and not draining and (not risk_exit or self.cfg.boosted))
        if partial_ask:
            requests_out[False] = {"coin": st.spec.symbol, "is_buy": False, "sz": float(st.ask_quantity),
                "limit_px": st.quoted_ask, "order_type": {"limit": {"tif": "Alo"}}, "reduce_only": False}
        elif sell_qty >= 1 and sell_qty * ask >= EXCHANGE_MIN_ORDER_USD:
            # The configured opening size is not the exchange's sell minimum.
            # Sell executable partial inventory instead of waiting for 90% of
            # another full order. Existing sub-minimum resting asks keep queue.
            requests_out[False] = {"coin": st.spec.symbol, "is_buy": False, "sz": float(sell_qty),
                "limit_px": ask, "order_type": {"limit": {"tif": "Alo"}}, "reduce_only": False}
        if draining or risk_exit:
            return requests_out
        dust_reason = self.dust_cap_reason(st)
        if dust_reason:
            st.last_action = dust_reason
            return requests_out
        reserved = self.funds.reserved_usdc() if getattr(self, "funds", None) else 0.0
        free = max(0, getattr(self, "available_usdc", 0)-reserved)
        if st.bid_oid:
            free += st.bid_quantity * st.quoted_bid
        # A sell cannot offset a buy until it has actually filled.
        remaining = max(0, self.cfg.max_position_usd-st.position*max(st.mid, bid))
        capacity = min(free, remaining)
        venue_minimum = max(1, math.ceil(EXCHANGE_MIN_ORDER_USD / bid))
        resting_value = st.bid_quantity * st.quoted_bid
        # Whole-lot rounding often leaves a nominal bid just below order_usd.
        # Only a remainder below the venue minimum needs queue protection
        # when a new order at the touch is unfundable or already at the same price.
        partial_bid = (full_size and st.bid_oid and 0 < resting_value < EXCHANGE_MIN_ORDER_USD
                       and st.quoted_bid < st.ask and resting_value <= capacity + 1e-9
                       and (st.quoted_bid >= bid or capacity < venue_minimum * bid))
        if partial_bid:
            requests_out[True] = {"coin": st.spec.symbol, "is_buy": True, "sz": float(st.bid_quantity),
                "limit_px": st.quoted_bid, "order_type": {"limit": {"tif": "Alo"}}, "reduce_only": False}
            return requests_out
        # floor avoids ceil(min) > floor(order): otherwise no bid is ever sent
        # on a small-priced Outcome token.
        target = max(1, math.floor(self.cfg.order_usd / bid))
        buy_qty = min(target, math.floor(capacity / bid))
        if (self.cfg.outcome_policy != "legacy" and getattr(self, "funds", None)
                and st.book_bids and st.book_asks
                and time.time() - st.book_depth_ts <= self.cfg.stale_sec
                and st.book_bids[0][0] == bid and st.book_asks[0][0] == ask):
            from zeus.outcome_adaptive import choose_size
            peers = self.funds.peer_opening_usdc(self.cfg.auto_group_id)
            capacity = min(remaining * bid / max(st.mid, bid), max(0, free - peers))
            sell_flow, buy_flow = self._adaptive_flow(st, time.time())
            qty, estimate = choose_size(self.cfg.order_usd, capacity, bid, ask,
                max(0, st.book_bids[0][1] - (st.bid_quantity if st.quoted_bid == bid else 0)),
                max(0, st.book_asks[0][1] - (st.ask_quantity if st.quoted_ask == ask else 0)),
                sell_flow, buy_flow)
            if self.cfg.outcome_policy == "adaptive" and qty > buy_qty:
                buy_qty = qty
            elif self.cfg.outcome_policy == "shadow":
                st.adaptive_shadow = {"bid_qty": qty, "estimate": estimate}
        # A partial bid down to the venue minimum is valid and keeps volume
        # alive when free USDC or the remaining cap is below one full order.
        # Requiring the full configured size here starved every later bid.
        if buy_qty >= venue_minimum and buy_qty * bid >= EXCHANGE_MIN_ORDER_USD:
            requests_out[True] = {"coin": st.spec.symbol, "is_buy": True, "sz": float(buy_qty),
                "limit_px": bid, "order_type": {"limit": {"tif": "Alo"}}, "reduce_only": False}
        return requests_out

    def cancel_bilateral_side(self, st: MarketState, buy: bool, reason: str, *, target_px=None) -> None:
        """Cancel only the affected quote; do not discard the opposite queue."""
        side = "bid" if buy else "ask"
        oid = getattr(st, f"{side}_oid")
        if not oid or time.time() < st.cancel_retry_until or not self.can_send_action():
            return
        local = getattr(self, '_quote_cancel_local', None)
        if local is None:
            local = self._quote_cancel_local = threading.local()
        previous_context = getattr(local, 'context', None)
        previous_retry = st.cancel_retry_until
        quoted = getattr(st, 'quoted_'+side)
        quantity = getattr(st, side+'_quantity')
        try:
            price_move = target_px is not None and (reason == "requote" or reason == "drain" and not buy)
            local.context = ((st, buy, int(oid), target_px, reason)
                             if price_move or reason in {"residual below maker minimum", "finish inventory"}
                             else None)
            if local.context:
                self._before_exchange_send('bulk_cancel', ([{'coin': st.spec.symbol, 'oid': int(oid)}],), {})
            st.cancel_retry_until = time.time()+2
            result = self.exchange.bulk_cancel([{"coin": st.spec.symbol, "oid": int(oid)}])
            self.stats.cancels_sent += 1
            statuses = result.get("response", {}).get("data", {}).get("statuses", []) if isinstance(result, dict) and result.get("status") == "ok" else []
            with self.lock:
                if statuses == ["success"]:
                    self._mark_terminal(oid)
                    st.last_cancel = dict(at=time.time(), side=side, oid=int(oid), price=quoted,
                                          quantity=quantity, reason=reason, target_price=target_px)
                    if self.cfg.auto_group_id:
                        capture_event("cancel", st.spec.symbol, {"session": self.safety.session_id,
                            "policy": self.cfg.outcome_policy, "oid": int(oid), "reason": reason,
                            "side": side, "price": quoted, "target_price": target_px, "qty": quantity})
                    st.pending_reprices.pop(side, None)
                    if getattr(st, f"{side}_oid") == oid:
                        setattr(st, f"{side}_oid", None)
                        setattr(st, f"{side}_quantity", 0.0)
                    st.cancel_retry_until = 0
                    fast_requote = self.cfg.auto_max_spread_bps is not None and reason == "requote"
                    if price_move and self._auto_queue_reprice(buy, reason):
                        st.same_price_rearm[side] = (quoted, st.last_cancel["at"] + self.cfg.maker_opening_rest_sec)
                    st.pending_until = time.time()+(self.cfg.maker_requote_delay_sec if fast_requote else .35)
                    if buy:
                        delay = self.cfg.maker_requote_delay_sec if fast_requote else self.cfg.maker_opening_rest_sec
                        st.opening_rearm_until = time.time()+delay
                else:
                    # Ambiguous cancel: keep the strict REST proof gate.
                    st.reconcile_required = True
                if reason in {"residual below maker minimum", "finish inventory"}:
                    st.reconcile_required = True
                self._bump_account()
                st.last_action = f"{side} cancel: {reason}"
        except SubmissionSkipped as exc:
            st.cancel_retry_until = previous_retry
            self.stats.requotes_skipped += 1
            st.last_action = safe_error(exc)
        except Exception as exc:
            st.last_error = safe_error(exc)
            st.reconcile_required = True
        finally:
            local.context = previous_context

    def place_bilateral(self, st: MarketState) -> None:
        if not self.running or self.safety.stopped.is_set() or self.safety.phase == "recovering":
            return
        exit_requested = self.rotation_requested()
        if exit_requested and st.bid_oid:
            if self.cfg.live:
                self.cancel_bilateral_side(st, True, "drain")
            return
        hard_block = self.risk_block_reason(st, closing_inventory=True)
        if not hard_block and st.ask <= st.bid:
            hard_block = "waiting bbo: locked book"
        if hard_block:
            st.pending_reprices.clear()
            # A quiet or briefly disconnected book does not invalidate a
            # resting post-only quote. Pulling it on every stale tick loses
            # queue and creates an endless open/cancel loop in low-activity
            # markets. Keep the order; only a real risk/stop pulls it.
            feed_gap = hard_block.startswith(("waiting bbo", "stale feed"))
            if (st.bid_oid or st.ask_oid) and not feed_gap:
                self.cancel_all(hard_block, [st.spec.symbol])
            st.last_action = hard_block
            return
        if st.reconcile_required or time.time() < st.pending_until:
            st.pending_reprices.clear()
            st.last_action = "await account reconciliation"
            return
        if self.cfg.boosted and st.bid_oid and self.risk_block_reason(st, closing_inventory=False):
            if self.cfg.live:
                self.cancel_bilateral_side(st, True, "boosted entry paused")
            return
        plan = self.bilateral_requests(st)
        # Keep overlapping quotes only while the ask leaves a sellable lot.
        # Otherwise a tiny bid fill after the last sale can strand dust.
        if self._auto_finishing_inventory(st, plan.get(False)):
            if st.bid_oid:
                if self.cfg.live:
                    self.cancel_bilateral_side(st, True, "finish inventory")
                return
            plan.pop(True, None)
        rotation_drain = exit_requested and bool(self._rotation_taker_intent())
        preserve_exit_queue = exit_requested and (rotation_drain or self._low_fill_drain())
        if exit_requested and st.ask_oid:
            if rotation_drain and self._residual_ask_covers_position(st) and st.quoted_ask > st.bid:
                deadline = self._residual_ask_touch_deadline(st, self._residual_ask_deadline(st))
                if time.time() < deadline:
                    st.last_action = "Reliquat : vente maker conservée"
                    return
                if plan.get(False):
                    # The accepted ask is already cheaper than a replacement
                    # that reaches the minimum, so it keeps the better price.
                    st.last_action = "Vente maker en attente d’exécution"
                    return
            if not plan.get(False) and self.residual_dust(st) is not None:
                if self.cfg.live and self._residual_book_fresh(st):
                    self.cancel_bilateral_side(st, False, "residual below maker minimum")
                return
        # Prioritize selling existing inventory; never sell shares not owned.
        for buy in (False, True):
            side = "bid" if buy else "ask"
            oid = getattr(st, f"{side}_oid")
            req = plan.get(buy)
            quoted = getattr(st, f"quoted_{side}")
            if oid:
                passive = quoted < st.ask if buy else quoted > st.bid
                if (buy and self.cfg.outcome_policy == "adaptive"
                        and st.position * max(st.mid, st.bid) + st.bid_quantity * quoted
                        > self.cfg.max_position_usd + 1e-9):
                    if self.cfg.live:
                        self.cancel_bilateral_side(st, True, "inventory cap")
                    return
                # Keep a resting order that is already at least as good as the
                # target and still passive: never cancel our own better quote
                # or burn queue on a one-tick difference.
                target = float(req["limit_px"]) if req else 0.0
                min_bps = (self.cfg.maker_drain_reprice_min_bps
                           if not buy and exit_requested
                           else self.cfg.maker_reprice_min_bps)
                keep = self._resting_at_target(st, buy, req, min_bps)
                if keep:
                    st.pending_reprices.pop(side, None)
                    continue
                if not req and not buy:
                    # The exit quote is backed by inventory we already own.
                    # A transient balance/open-order gap must never cancel it:
                    # that is the open/cancel loop at an unchanged price.
                    st.pending_reprices.pop(side, None)
                    continue
                if not req and buy and passive and self.cfg.worldcup:
                    # No replacement bid: an entry gate (wide Auto spread,
                    # temporary funding or dust cap) paused new quotes. Pulling
                    # the passive bid does not reduce risk and only loses queue;
                    # a wide spread is favorable to a maker. Keep it unless a
                    # real exit/risk or the position cap requires a cancel.
                    remaining = (abs(self.cfg.max_position_usd)
                                 - st.position * max(st.mid, st.bid))
                    within_cap = st.bid_quantity * st.quoted_bid <= remaining + 1e-9
                    if (not self.rotation_requested()
                            and not self.risk_block_reason(st, closing_inventory=True)
                            and not self.dust_cap_reason(st)
                            and within_cap):
                        st.pending_reprices.pop(side, None)
                        st.last_action = "keep bid: entry gate paused"
                        return
                # Normal repricing preserves queue age. Budget/risk/drain pulls
                # bypass this hold, as do quotes which are no longer passive.
                urgent_sell = not buy and exit_requested
                preserve_queue = (not urgent_sell or (not buy and preserve_exit_queue))
                auto_reprice = self.cfg.auto_max_spread_bps is not None and (
                    not exit_requested or not buy and preserve_exit_queue)
                if (req and not auto_reprice and self.cfg.worldcup and self.cfg.outcome_policy == "legacy"
                        and self._far_from_touch(quoted, target, buy)):
                    preserve_queue = False
                if (req and passive and preserve_queue and not auto_reprice
                        and time.time()-getattr(st, f"{side}_order_ts") < self.cfg.maker_opening_rest_sec):
                    continue
                if self.cfg.worldcup and req and (auto_reprice or passive and preserve_queue):
                    # A rotation drain still benefits from queue priority: a
                    # one-tick flicker must persist before we cancel the sell.
                    now = time.time()
                    pending = st.pending_reprices.get(side)
                    if not pending or pending[0] != oid or abs(pending[1]-target) > 1e-12:
                        st.pending_reprices[side] = (oid, target, now)
                        st.last_action = side+' target confirmation; queue preserved'
                        continue
                    if auto_reprice and not self._confirmed_auto_reprice(st, side, oid, target):
                        continue
                    if not auto_reprice and now-pending[2] < self.cfg.maker_reprice_confirm_sec:
                        continue
                if req and passive and not urgent_sell and self.cfg.outcome_policy != "legacy":
                    improves = self._adaptive_quote_gains(st, buy, req)
                    if self.cfg.outcome_policy == "adaptive" and not improves:
                        st.last_action = "File conservée : gain de débit insuffisant ou incertain"
                        continue
                    if self.cfg.outcome_policy == "shadow":
                        st.adaptive_shadow = {**getattr(st, "adaptive_shadow", {}),
                                              side + "_reprice": improves}
                if self.cfg.live:
                    self.cancel_bilateral_side(st, buy,
                        "drain" if exit_requested else "requote" if req else "limit", target_px=target if req else None)
                return
            if not req or buy and time.time() < st.opening_rearm_until:
                continue
            if self._same_price_reopen_blocked(st, side, req["limit_px"]):
                st.last_action = "Waiting before reopening at the canceled price"
                return
            if not self.cfg.live:
                st.last_action = "dry bilateral quotes (no simulated fills)"
                return
            if self.exchange is None or not self.can_send_action():
                return
            try:
                with self.safety.lock, (self.funds.transaction() if getattr(self, "funds", None) else nullcontext()):
                    if not self._ready_to_submit_spot(buy):
                        return
                    with self.lock:
                        # Rebuild from fresh balances and open orders, retaining
                        # the other side. Unknown/partial outcomes never retry.
                        if (not self.running or self.safety.stopped.is_set() or st.reconcile_required
                                or getattr(st, f"{side}_oid")):
                            return
                        if self.risk_block_reason(st, closing_inventory=not buy):
                            return
                        req = self.bilateral_requests(st).get(buy)
                        if req is None or buy and self.rotation_requested():
                            return
                        if self._same_price_reopen_blocked(st, side, req["limit_px"]):
                            st.last_action = "Waiting before reopening at the canceled price"
                            return
                        if float(req["sz"]) * float(req["limit_px"]) < EXCHANGE_MIN_ORDER_USD:
                            st.last_action = "skip sub-minimum order"
                            return
                        # Reserve this side before releasing the state lock.
                        st.pending_until = time.time()+.35
                        st.pending_side = side
                    if (not buy and not exit_requested
                            and req["sz"] > self._standard_ask_size(req["limit_px"])):
                        # The extra shares must be from this session even if
                        # the account has received other tokens since launch.
                        owned = math.floor(self._attributed_inventory(st.spec.symbol))
                        with self.lock:
                            if st.reconcile_required:
                                return
                            req["sz"] = min(req["sz"], float(owned))
                        if req["sz"] * req["limit_px"] < EXCHANGE_MIN_ORDER_USD:
                            return
                    # Signing and transport must not block L2 callbacks or the
                    # dashboard snapshot. safety.lock still serializes submits.
                    result = self._submit_order(name=req["coin"], is_buy=buy, sz=req["sz"],
                        limit_px=req["limit_px"], order_type=req["order_type"], reduce_only=False)
                    with self.lock:
                        self.stats.orders_sent += 1
                        self._parse_order_response(st, [req], result)
                return
            except SubmissionSkipped as exc:
                with self.lock:
                    st.pending_side = ""
                    st.pending_until = 0.0
                    st.last_action = safe_error(exc)
                return
            except Exception as exc:
                st.last_error = safe_error(exc)
                st.reconcile_required = True
                st.pending_until = time.time()+2
                return
        st.last_action = ("rotation: draining inventory" if self.rotation_requested()
                          else "maker BID + ASK" if st.bid_oid and st.ask_oid
                          else "bootstrap inventory: BID" if st.bid_oid
                          else "maker inventory: ASK" if st.ask_oid else "await funds / inventory")

    def finish_rotation_if_flat(self) -> None:
        if not self.rotation_requested() or not self.running or self.safety.phase != "running":
            return
        from zeus.session_targets import market_cutoff_reason
        cutoff = market_cutoff_reason(self.cfg.outcome_entry_cutoff, time.time())
        if cutoff and self.cfg.rotation_file and not os.path.exists(self.cfg.rotation_file):
            return  # The supervised worker publishes the recoverable drain first.
        with self.safety.lock:
            with self.lock:
                blocked = any(
                    s.reconcile_required or s.bid_oid or s.ask_oid
                    or (s.position > 1e-9 and self.residual_dust(s) is None)
                    for s in self.states.values())
                if blocked:
                    return
            # Independent exchange confirmation after cancellations. Shutdown
            # sees a flat account, so rotation requires no taker liquidation.
            # A provably unsellable residual is suppressed and journaled.
            rows = self._cleanup_snapshot()
            if any(position or orders for _, position, orders in rows):
                return
            self.status = "rotation: flat or unsellable dust, stop verified"
            intent = self._rotation_taker_intent()
            if intent:
                self.safety.metadata.update(exit_requested=True, stop_reason=intent["reason"])
            elif cutoff and not self.safety.metadata.get("stop_reason"):
                self.safety.metadata.update(exit_requested=True, stop_reason=cutoff)
            self.request_stop()

    def _prepare_spot_request(self, st, previous):
        """Fresh funds and inventory, under the execution gate, before a new order."""
        if (not self.running or self.safety.stopped.is_set()
                or not self._ready_to_submit_spot(previous["is_buy"])):
            st.last_action = "await account reconciliation"
            return None
        if st.reconcile_required or st.bid_oid or st.ask_oid:
            st.last_action = "await existing order reconciliation"
            return None
        request, reason = self.desired_spot_no_order(st)
        if not request or request["is_buy"] != previous["is_buy"]:
            st.last_action = reason if not request else "inventory changed; re-evaluate next cycle"
            return None
        px = float(request["limit_px"])
        if request["is_buy"]:
            reserved = self.funds.reserved_usdc() if getattr(self, "funds", None) else 0.0
            available = max(0.0, self.available_usdc - reserved)
            request["sz"] = min(request["sz"], float(math.floor(available / px)))
            if request["sz"] * px < self.cfg.min_order_usd:
                st.last_action = "waiting for available spot USDC"
                st.pending_until = time.time() + max(2.0, self.cfg.account_sync_sec)
                return None
        else:
            request["sz"] = min(request["sz"], float(math.floor(st.available_position)))
        if request["sz"] < 1:
            st.last_action = "waiting for available Outcome tokens"
            st.pending_until = time.time() + max(2.0, self.cfg.account_sync_sec)
            return None
        return request

    def _ready_to_submit_spot(self, buy):
        # With the shared account lock held, see earlier workers' accepted
        # orders in a REST balance instead of trusting a pre-trade WS frame.
        if not (buy and getattr(self, "funds", None)) and self.account_ready():
            return True
        return (time.time() >= getattr(self, "account_retry_at", 0.0)
                and self.sync_account(force=True))

    def can_send_action(self) -> bool:
        now = time.time()
        if now - self.last_global_action_ts < self.cfg.min_action_interval_sec:
            return False
        self.last_global_action_ts = now
        return True

    def cancel_all(self, reason: str, symbols: Optional[List[str]] = None) -> None:
        if not self.cfg.live or self.exchange is None:
            with self.lock:
                for st in self.states.values():
                    if symbols is None or st.spec.symbol in symbols:
                        st.last_action = f"dry cancel: {reason}"
            return
        reqs = []
        with self.lock:
            for symbol, st in self.states.items():
                if symbols is not None and symbol not in symbols:
                    continue
                for oid in (st.bid_oid, st.ask_oid):
                    if oid and time.time() >= st.cancel_retry_until:
                        reqs.append({"coin": symbol, "oid": int(oid)})
                st.last_action = f"cancel: {reason}"
        if not reqs:
            return
        if not self.can_send_action():
            with self.lock:
                for symbol in symbols or self.states.keys():
                    if symbol in self.states:
                        self.states[symbol].last_action = f"cancel throttled: {reason}"
            return
        try:
            with self.lock:
                for req in reqs:
                    self.states[req["coin"]].cancel_retry_until = time.time() + 2.0
            res = self.exchange.bulk_cancel(reqs)
            self.stats.cancels_sent += len(reqs)
            statuses = res.get("response", {}).get("data", {}).get("statuses", []) if isinstance(res, dict) and res.get("status") == "ok" else []
            cancelled = {}
            for index, req in enumerate(reqs):
                if index < len(statuses) and statuses[index] == "success":
                    cancelled.setdefault(req["coin"], set()).add(int(req["oid"]))
                    self._mark_terminal(req["oid"])
                    if self.cfg.auto_group_id:
                        capture_event("cancel", req["coin"], {"session": self.safety.session_id,
                            "policy": self.cfg.outcome_policy, "oid": int(req["oid"]), "reason": reason})
                else:
                    with self.lock:
                        self.states[req["coin"]].reconcile_required = True
            with self.lock:
                self._bump_account()
                for symbol, oids in cancelled.items():
                    st = self.states.get(symbol)
                    if st is None:
                        continue
                    if st.bid_oid in oids:
                        st.last_cancel = dict(at=time.time(), side='bid', oid=int(st.bid_oid),
                                              price=st.quoted_bid, quantity=st.bid_quantity, reason=reason)
                        st.pending_reprices.pop('bid', None)
                        st.bid_oid = None
                        st.opening_rearm_until = time.time() + self.cfg.maker_opening_rest_sec
                    if st.ask_oid in oids:
                        st.last_cancel = dict(at=time.time(), side='ask', oid=int(st.ask_oid),
                                              price=st.quoted_ask, quantity=st.ask_quantity, reason=reason)
                        st.pending_reprices.pop('ask', None)
                        st.ask_oid = None
                    if not st.bid_oid and not st.ask_oid:
                        st.cancel_retry_until = 0.0
                    st.pending_until = max(st.pending_until, time.time() + 0.35)
        except Exception as exc:
            with self.lock:
                for symbol in symbols or self.states.keys():
                    if symbol in self.states:
                        self.states[symbol].last_error = str(exc)[:120]
                        self.states[symbol].reconcile_required = True

    def place_or_requote(self, st: MarketState) -> None:
        if self.cfg.worldcup and self.cfg.is_maker and self.cfg.two_sided:
            self.place_bilateral(st)
            return
        side_label = (st.spec.outcome_side or self.cfg.outcome_side).upper()
        if not self.running or self.safety.stopped.is_set() or self.safety.phase == "recovering":
            return
        closing_inventory = st.position >= 1.0
        block = self.risk_block_reason(st, closing_inventory=closing_inventory)
        if block:
            feed_gap = block.startswith(("waiting bbo", "stale feed"))
            if (st.bid_oid or st.ask_oid) and not feed_gap:
                self.cancel_all(block, [st.spec.symbol])
            st.last_action = block
            return

        now = time.time()
        if now < st.pending_until:
            st.last_action = f"await {st.pending_side} sync"
            return
        if st.reconcile_required:
            st.last_action = "await account reconciliation"
            return
        if now - st.last_order_ts < self.cfg.market_cycle_cooldown_sec:
            st.last_action = "cycle cooldown"
            return

        req, reason = self.desired_spot_no_order(st)
        if not req:
            st.last_action = reason
            return
        if (self.cfg.is_maker and req["is_buy"] and not st.bid_oid
                and now < st.opening_rearm_until):
            st.last_action = "maker opening rearm"
            return

        # Mode maker: gérer l'ordre limite déjà au repos AVANT d'en envoyer un
        # autre (sinon on empile des limits). Si la quote en place est déjà au
        # prix cible -> on la garde (priorité de queue). Sinon cancel, et on
        # re-place au prochain cycle une fois le cancel acquitté.
        if self.cfg.is_maker:
            same_oid = st.bid_oid if req["is_buy"] else st.ask_oid
            same_quoted = st.quoted_bid if req["is_buy"] else st.quoted_ask
            other_oid = st.ask_oid if req["is_buy"] else st.bid_oid
            target_px = float(req["limit_px"])
            if same_oid and other_oid is None and abs(float(same_quoted) - target_px) < 1e-9:
                side_txt = "BID" if req["is_buy"] else "ASK"
                st.last_action = f"maker resting {side_txt} @ {target_px:g}"
                return
            if (req["is_buy"] and same_oid and other_oid is None
                    and float(same_quoted) < st.ask
                    and now - st.last_order_ts < self.cfg.maker_opening_rest_sec):
                st.last_action = "maker opening queue hold"
                return
            if same_oid or other_oid:
                self.cancel_all("maker requote", [st.spec.symbol])
                st.last_action = "maker requote (cancel d'abord)"
                return

        if not self.cfg.live:
            px = safe_float(req.get("limit_px"))
            sz = safe_float(req.get("sz"))
            dry_tag = "DRY MAKER" if self.cfg.is_maker else "DRY"
            if req["is_buy"]:
                st.position = round_size(st.position + sz, st.spec.sz_decimals)
                st.last_action = f"{dry_tag} BUY {side_label} {sz:g} @ {px:g}"
            else:
                st.position = round_size(max(0.0, st.position - sz), st.spec.sz_decimals)
                st.last_action = f"{dry_tag} SELL {side_label} {sz:g} @ {px:g}"
            st.last_order_ts = now
            self.stats.volume_usd += px * sz
            return

        order_value = float(req["sz"]) * float(req["limit_px"])
        min_live_value = max(EXCHANGE_MIN_ORDER_USD,
                             self.cfg.min_order_usd if req["is_buy"] else 0.0)
        if order_value < min_live_value:
            st.last_action = f"skip low value ${order_value:.2f}<${min_live_value:.2f}"
            return

        if self.exchange is None or not self.can_send_action():
            st.last_action = "global throttle"
            return

        try:
            # Serialize fresh balance reads and submission with Stop and cancels.
            with self.safety.lock, (self.funds.transaction() if getattr(self, "funds", None) else nullcontext()):
                if self.cfg.worldcup:
                    req = self._prepare_spot_request(st, req)
                    if req is None:
                        return
                with self.lock:
                    if st.reconcile_required or not self.running or self.safety.stopped.is_set():
                        return
                    st.pending_side = f"{'BUY' if req['is_buy'] else 'SELL'} {side_label}"
                    st.pending_until = now + 0.35
                # Keep the state lock free during signing/transport.
                res = self._submit_order(
                    name=req["coin"],
                    is_buy=bool(req["is_buy"]),
                    sz=float(req["sz"]),
                    limit_px=float(req["limit_px"]),
                    order_type=req["order_type"],
                    reduce_only=False,
                )
                with self.lock:
                    self.stats.orders_sent += 1
                    st.last_order_ts = now
                    self._parse_order_response(st, [req], res)
        except Exception as exc:
            st.last_error = str(exc)[:160]
            st.last_action = "order error"
            st.reconcile_required = True
            st.pending_until = time.time() + 2.0

    def _parse_order_response(self, st: MarketState, reqs: List[Dict[str, Any]], res: Any) -> None:
        self._bump_account()
        if not isinstance(res, dict):
            st.last_action = f"unknown response {str(res)[:80]}"
            st.reconcile_required = True
            st.pending_until = time.time() + 2.0
            return
        if res.get("status") != "ok":
            st.last_error = str(res)[:160]
            st.last_action = "rejected"
            self.stats.rejected += 1
            st.reconcile_required = True
            st.pending_until = time.time() + 2.0
            return
        statuses = res.get("response", {}).get("data", {}).get("statuses", [])
        ok_count = 0
        errors: List[str] = []
        fills: List[str] = []
        for req, status in zip(reqs, statuses):
            if self.cfg.auto_group_id and isinstance(status, dict):
                ack = status.get("resting") or status.get("filled") or {}
                if ack.get("oid"):
                    capture_event("order", st.spec.symbol, {"session": self.safety.session_id,
                        "policy": self.cfg.outcome_policy, "oid": int(ack["oid"]),
                        "buy": req["is_buy"], "price": req["limit_px"], "qty": req["sz"],
                        "reason": "maker requote" if st.last_cancel else "maker placement"})
            if isinstance(status, dict) and "resting" in status:
                oid = int(status["resting"]["oid"])
                self._clear_terminal(oid)  # exchange proves it is live
                if req["is_buy"]:
                    st.bid_oid = oid
                    st.quoted_bid = req["limit_px"]
                    st.bid_quantity = float(req["sz"])
                    st.bid_order_ts = time.time()
                else:
                    st.ask_oid = oid
                    st.quoted_ask = req["limit_px"]
                    st.ask_quantity = float(req["sz"])
                    st.ask_order_ts = time.time()
                ok_count += 1
            elif isinstance(status, dict) and "filled" in status:
                st.reconcile_required = True
                filled = status["filled"]
                self._mark_terminal(filled.get("oid"))
                filled_sz = safe_float(filled.get("totalSz"), safe_float(req.get("sz")))
                avg_px = safe_float(filled.get("avgPx"), safe_float(req.get("limit_px")))
                side = f"{'BUY' if req['is_buy'] else 'SELL'} {(st.spec.outcome_side or self.cfg.outcome_side).upper()}"
                fills.append(f"{side} filled {filled_sz:g} @ {avg_px:g}")
                ok_count += 1
            else:
                st.reconcile_required = True
                st.pending_until = time.time() + 2.0
                self.stats.rejected += 1
                errors.append(str(status)[:160])
        if len(statuses) != len(reqs):
            st.reconcile_required = True
            st.pending_until = time.time() + 2.0
            errors.append(f"partial ack {len(statuses)}/{len(reqs)}")
        st.last_order_ts = time.time()
        if ok_count > 0:
            st.last_error = ""
            if fills:
                st.last_action = " | ".join(fills)
            else:
                suffix = " partial" if ok_count != len(reqs) else ""
                st.last_action = f"accepted {ok_count}/{len(reqs)} orders{suffix}"
        else:
            st.last_error = errors[-1] if errors else ""
            st.last_action = f"accepted 0/{len(reqs)} orders"

    # --------------------------------------------------------------- runtime
    @staticmethod
    def _ask_float(label: str, current: float, minimum: float = 0.0) -> float:
        while True:
            raw = input(f"{label} [Enter={current:g}] : ").strip().replace(",", ".")
            if not raw:
                return current
            try:
                value = float(raw)
                if value < minimum:
                    print(f"  Nombre >= {minimum:g} attendu.")
                    continue
                return value
            except ValueError:
                print("  Nombre attendu.")

    def _launch_prompt(self) -> None:
        """Au clavier: choisir le marché, le %% de spread et la taille.
        Taker: le %% = gate d'entrée (max-spread-pct). Maker: le %% = offset
        derrière le touch. Enter partout = garder les défauts CLI/.env."""
        # JAMAIS en mode embarqué (dashboard): le bot tourne alors dans un
        # thread de bot_server et input() bloquerait le thread indéfiniment
        # (statut RUNNING mais aucun ordre). Menu = console directe uniquement.
        if os.getenv("OUTCOME_HEADLESS") == "1" or threading.current_thread() is not threading.main_thread():
            return
        try:
            if not sys.stdin.isatty():
                return
        except Exception:
            return
        mode_txt = "MAKER post-only" if self.cfg.is_maker else "TAKER IOC"
        print(f"\n--- {mode_txt} mode: market, spread, size ---")
        for i, spec in enumerate(self.specs, 1):
            print(f"  [{i}] {spec.display_name or spec.symbol}")
        while True:
            choice = input(f"Market? [1-{len(self.specs)} / name (e.g. france) / Enter=all]: ").strip().lower()
            if not choice:
                break
            picked = None
            try:
                idx = int(choice)
                if 1 <= idx <= len(self.specs):
                    picked = self.specs[idx - 1]
            except ValueError:
                matches = [s for s in self.specs
                           if choice in (s.display_name or "").lower() or choice in s.symbol.lower()]
                if len(matches) == 1:
                    picked = matches[0]
                elif len(matches) > 1:
                    print(f"  Ambiguous ({len(matches)} markets) — be more specific.")
                    continue
            if picked is None:
                print("  Not found — number, partial name, or Enter for all.")
                continue
            self.specs = [picked]
            with self.lock:
                self.states = {picked.symbol: MarketState(picked)}
            print(f"  -> {picked.display_name or picked.symbol} only")
            break

        if self.cfg.is_maker:
            self.cfg.maker_offset_pct = self._ask_float(
                "Maker spread in % behind the touch (e.g. 0.02 = 0.02%)",
                self.cfg.maker_offset_pct, minimum=0.0)
        else:
            self.cfg.max_spread_pct = self._ask_float(
                "Max spread in % to enter (taker gate, e.g. 0.02 = 0.02%)",
                self.cfg.max_spread_pct, minimum=0.0)

        value = self._ask_float("Order size in $ (exchange minimum 10)",
                                self.cfg.order_usd, minimum=10.0)
        self.cfg.order_usd = value
        # le sizing exige buy_value >= min_order_usd: l'aligner sur la taille
        # choisie sinon une taille < 45 (défaut) serait silencieusement bloquée
        self.cfg.min_order_usd = max(10.0, min(self.cfg.min_order_usd, value))

        pct_txt = (f"offset {self.cfg.maker_offset_pct:g}%" if self.cfg.is_maker
                   else f"spread< {self.cfg.max_spread_pct:g}%")
        print(f"{mode_txt} | {pct_txt} | order ${self.cfg.order_usd:g} | "
              f"{len(self.specs)} market(s)\n")

    def _trading_loop(self, refresh: float, live=None) -> None:
        """Boucle de trading. `live` = dashboard Rich (console directe) ou
        None (headless: lancé par bot_server, l'affichage est le web)."""
        last_sync = 0.0
        while self.running:
            try:
                self.loop_at = time.time()
                if self.cfg.worldcup and not self.safety.stopped.is_set():
                    session_loss = self.stats.net_pnl + self.cfg.risk_pnl_carry <= -abs(self.cfg.stop_loss_usd)
                    session_profit = self.cfg.take_profit_usd > 0 and self.stats.net_pnl >= self.cfg.take_profit_usd
                    if session_loss or session_profit:
                        self.request_maker_exit("Session stop loss: maker exit" if session_loss else "Session take profit: maker exit")
                    elif self.rotation_requested():
                        intent = read_json(self.cfg.rotation_file) if self.cfg.rotation_file and os.path.exists(self.cfg.rotation_file) else {}
                        self.request_maker_exit(intent.get("reason", "Session target: maker exit"))
                if self.safety.phase == "recovering":
                    self._try_recovery()
                else:
                    needs_sync = any(st.reconcile_required and time.time() >= st.pending_until for st in self.states.values())
                    inventory_sync = any(st.reconcile_required and time.time() >= st.pending_until
                                         and st.last_cancel.get("reason") == "finish inventory"
                                         for st in self.states.values())
                    loop_now = time.time()
                    if (inventory_sync or (needs_sync and not self.account_ready())
                            or loop_now - last_sync > self.cfg.account_reconcile_sec) \
                            and loop_now >= getattr(self, 'account_retry_at', 0.0):
                        self.sync_account(force=needs_sync)
                        last_sync = loop_now
                    self.restart_ws_if_needed()
                    self.apply_pending_ws_account()
                    self.refresh_rest_bbos()
                    if not self.running:
                        break
                    with self.lock:
                        states = list(self.states.values())
                    for st in states:
                        if not self.running:
                            break
                        if self.enforce_inventory_stop(st):
                            continue
                        if self.maybe_rotation_taker_exit(st):
                            continue
                        self.place_or_requote(st)
                    self.finish_rotation_if_flat()
                if live is not None:
                    live.update(self.render())
            except Exception as exc:
                if not self.cfg.worldcup:
                    raise
                self._pause_execution(exc)
                if not self.running:
                    break
            self.wake.wait(refresh)
            self.wake.clear()

    def run(self) -> None:
        # Headless quand lancé par bot_server (thread non principal): pas de
        # dashboard Rich dans le terminal (deux Live simultanés = clignotement),
        # les stats passent par le dashboard web.
        headless = os.getenv("OUTCOME_HEADLESS") == "1" or threading.current_thread() is not threading.main_thread()
        if not headless:
            self.console.print(self.scan_table())
        if self.cfg.scan_only:
            return
        if not headless:
            self._launch_prompt()

        try:
            initial = self._cleanup_snapshot() if self.cfg.live else []
            resume = self.cfg.resume_exit or self.cfg.resume_trading or self.rotation_requested()
            if resume:
                if any(not self.safety.owns(order) for _, _, orders in initial for order in orders):
                    raise RuntimeError("Cannot resume with unrelated Outcome orders")
                if any(abs(finite(position)) > 1e-9 for _, position, _ in initial) \
                        and not self.safety.exposure_started:
                    raise RuntimeError("Cannot resume unattributed Outcome inventory")
                if self.cfg.resume_exit:
                    for symbol, position, _ in initial:
                        if position and abs(self._attributed_inventory(symbol) - position) > 1e-9:
                            raise RuntimeError("Cannot resume: Outcome inventory attribution does not match")
                    self.request_maker_exit(
                        self.safety.metadata.get("stop_reason") or "Explicitly resumed maker exit")
                elif not self.cfg.resume_trading and self.rotation_requested():
                    from zeus.session_targets import MARKET_CUTOFF_REASON
                    if self._session_target_reason() != MARKET_CUTOFF_REASON:
                        self.request_maker_exit(
                            getattr(self, "exit_reason", "") or "Maker exit requested at start")
                else:
                    self.status = "resumed trading"
            elif any(position or orders for _, position, orders in initial):
                raise RuntimeError("Existing position/orders on selected market; manual reconciliation required")
            self.sync_account(force=True)
            if not self.running:
                return
            self.start_ws()
            if not self.running:
                return
            self.refresh_rest_bbos(force=True)
            if self.safety.phase != "recovering":
                self.safety.phase = "running" if self.running else "stopping"
            self.safety.publish()
            refresh = max(0.05, 1.0 / max(self.cfg.refresh_hz, 0.1))
            if headless:
                self._trading_loop(refresh, live=None)
            else:
                with Live(self.render(), console=self.console, screen=True, refresh_per_second=self.cfg.refresh_hz) as live:
                    self._trading_loop(refresh, live=live)
        except BaseException as exc:
            self.safety.fail(exc)
        finally:
            self.shutdown()

    def export_dashboard_stats(self, lock_timeout: float = 0.3) -> Optional[Dict[str, Any]]:
        """Return a JSON-safe stats snapshot for the web dashboard."""
        acquired = self.lock.acquire(timeout=lock_timeout)
        if not acquired:
            return None
        try:
            stats = self.stats
            total_position_usd = 0.0
            mid_prices: List[float] = []
            spreads: List[float] = []
            for state in self.states.values():
                total_position_usd += abs(state.position_usd)
                if state.mid and state.mid > 0:
                    mid_prices.append(state.mid)
                spread = state.spread_bps
                if spread is not None and math.isfinite(spread) and spread > 0:
                    spreads.append(spread)
            dust = {st.spec.symbol: self.residual_dust(st) for st in self.states.values()}
            total_qty = sum(max(0.0, st.position) for st in self.states.values())
            unsellable_qty = sum((item or {}).get("qty", 0.0) for item in dust.values())
            dust_usd = sum((item or {}).get("notional", 0.0) for item in dust.values())
            book_price_known = all(self._book_fresh(st) for st in self.states.values())

            avg_mid = sum(mid_prices) / len(mid_prices) if mid_prices else 0.0
            avg_spread = sum(spreads) / len(spreads) if spreads else 0.0
            now = time.time()
            quotes = [{"market": st.spec.symbol,
                       "best_bid": st.bid if st.has_bbo else None,
                       "best_ask": st.ask if st.has_bbo else None,
                       "bid_price": st.quoted_bid if st.bid_oid else None,
                       "bid_size": st.bid_quantity if st.bid_oid else 0,
                       "bid_age_sec": max(0, now-st.bid_order_ts) if st.bid_oid else None,
                       "ask_price": st.quoted_ask if st.ask_oid else None,
                       "ask_size": st.ask_quantity if st.ask_oid else 0,
                       "ask_age_sec": max(0, now-st.ask_order_ts) if st.ask_oid else None,
                       "book_age_ms": (lambda age: age*1000 if math.isfinite(age) else None)(self._book_age(st)[0]) if st.has_bbo else None,
                       "book_source": st.book_source,
                       "book_depth": ({
                           "bids": [{"px": px, "sz": sz} for px, sz in st.book_bids],
                           "asks": [{"px": px, "sz": sz} for px, sz in st.book_asks],
                           "age_ms": max(0, now-st.book_depth_ts)*1000 if st.book_depth_ts else None,
                       } if st.book_bids or st.book_asks else None),
                       "last_cancel": dict(st.last_cancel) or None} for st in self.states.values()]
            active_state = next(iter(self.states.values()), None)
            execution_state, blocked_reason = self.execution_status(active_state)
            opening_wait = bool(active_state and self.cfg.auto_group_id and stats.fills == 0
                and self.safety.phase == "running" and not self.rotation_requested()
                and active_state.position <= 1e-9 and not active_state.bid_oid
                and not active_state.reconcile_required and self._book_fresh(active_state)
                and not self.risk_block_reason(active_state, closing_inventory=False)
                and not self.dust_cap_reason(active_state))

            return {
                "status": self.status,
                "two_sided": self.cfg.two_sided,
                "full_size_quotes": self.cfg.full_size_quotes,
                "rotation_draining": self.rotation_requested(),
                "exit_requested": self.rotation_requested(),
                "stop_reason": getattr(self, "exit_reason", "") or getattr(self.safety, "metadata", {}).get("stop_reason", ""),
                "bid_open": any(s.bid_oid for s in self.states.values()),
                "ask_open": any(s.ask_oid for s in self.states.values()),
                "last_action": "; ".join(state.last_action for state in self.states.values() if state.last_action),
                "execution_state": execution_state,
                "blocked_reason": blocked_reason,
                "first_opening_wait": opening_wait,
                "outcome_policy": self.cfg.outcome_policy,
                "rotation_taker_enabled": self.cfg.rotation_taker_enabled,
                "adaptive_book_at": active_state.book_depth_ts if active_state else 0,
                "adaptive_shadow": getattr(active_state, "adaptive_shadow", None),
                "quotes": quotes,
                "inventory_risk_context": [{
                    "market": st.spec.symbol,
                    "entry_px": st.avg_entry_px if st.avg_entry_px > 0 else None,
                    "entry_basis_source": st.entry_basis_source,
                    "entry_basis_known": st.position < 1 or st.avg_entry_px > 0,
                    "cooldown_remaining_sec": max(0, st.inventory_stop_until-now),
                    "last_forced_exit": dict(st.last_inventory_exit) or None,
                } for st in self.states.values()] if self.cfg.worldcup else [],
                "gross_closed_pnl": stats.gross_closed_pnl,
                "orders_sent": stats.orders_sent,
                "cancels_sent": stats.cancels_sent,
                "requotes_skipped": stats.requotes_skipped,
                "rejected": stats.rejected,
                "forced_exits": stats.forced_exits,
                "last_fill_at": getattr(self, "last_fill_at", 0),
                "loop_at": getattr(self, "loop_at", 0.0),
                "account_sync_ms": getattr(self, "account_sync_ms", 0),
                "account_age_ms": max(0, now-self.account_synced_at)*1000 if getattr(self, "account_synced_at", 0) else None,
                "duration_sec": stats.elapsed_min * 60,
                "volume_usd": stats.volume_usd,
                "net_pnl": stats.net_pnl,
                "fees": stats.fees_paid,
                "cost_per_1m": -stats.pnl_per_million,
                "fills": stats.fills,
                "mid_price": avg_mid,
                "spread_bps": avg_spread,
                "position_usd": total_position_usd,
                "position_qty": total_qty,
                "unsellable_qty": unsellable_qty,
                "dust_usd": dust_usd,
                "book_price_known": book_price_known,
                "available_usdc": float(getattr(self, "available_usdc", 0.0) or 0.0),
                "active_markets": len(mid_prices),
            }
        finally:
            self.lock.release()

    # ------------------------------------------------------------- dashboard
    def execution_status(self, st):
        if st is None:
            return "Starting", ""
        if self.rotation_requested():
            intent = self._rotation_taker_intent()
            grace = getattr(self.safety, "metadata", {}).get("residual_ask_grace") or {}
            deadline = self._residual_ask_touch_deadline(st, float(grace.get("until", 0)))
            remaining = deadline - time.time()
            if st.reconcile_required:
                return "Draining inventory", "Vérification du solde et des ordres"
            if not self._book_fresh(st):
                return "Draining inventory", "Attente d’un carnet à jour"
            if intent and st.ask_oid and st.ask_oid == grace.get("oid") and remaining > 0:
                return "Draining inventory", f"Reliquat : vente maker conservée ({math.ceil(remaining)} s)"
            if st.ask_oid:
                taker_enabled = intent and self.cfg.rotation_taker_enabled
                if taker_enabled and st.spread_bps > self.cfg.rotation_taker_max_spread_bps:
                    return ("Draining inventory", "Vente maker en attente · spread "
                            f"{st.spread_bps:.2f} pb, seuil IOC {self.cfg.rotation_taker_max_spread_bps:g} pb")
                if taker_enabled and st.last_action.startswith(("rotation taker: awaiting", "rotation maker: bid depth")):
                    return "Draining inventory", "Vente maker en attente · vérification du carnet pour l’IOC"
                return "Draining inventory", "Vente maker en attente d’exécution"
            reason = getattr(self, "exit_reason", "") or intent.get("reason") or "Maker exit requested"
            started = getattr(self, "exit_started", 0.0) or intent.get("requested_at", 0.0)
            waited = time.time() - started if started else 0.0
            if waited > self.cfg.inventory_drain_timeout_sec:
                reason += " (sortie en attente %.0f s, aucune contrepartie)" % waited
            return "Draining inventory", reason
        if st.inventory_stop_until > time.time():
            return "Inventory stop", st.last_action
        if self.safety.phase == "recovering" or st.reconcile_required:
            return "Reconciling", ""
        if not st.has_bbo or not self._book_fresh(st):
            return "Waiting for book", ""
        risk = self.risk_block_reason(st, closing_inventory=False)
        dust_reason = self.dust_cap_reason(st)
        if dust_reason and not st.ask_oid:
            return "Dust cap", dust_reason
        queue_note = st.last_action if self.cfg.outcome_policy == "adaptive" and st.last_action.startswith("File conservée") else ""
        if st.bid_oid and st.ask_oid:
            return "Bid + Ask", risk or queue_note
        if st.bid_oid:
            return "Bid working", risk or queue_note
        if st.ask_oid:
            return "Ask working", risk or queue_note
        if risk:
            return "Spread too wide" if risk.startswith(("auto spread", "spread ")) else "Risk paused", risk
        if st.position > 0 and self.cfg.full_size_quotes and st.position*st.ask < 10.0:
            return "", ""
        if st.position <= 0 and getattr(self, "available_usdc", 0) < math.ceil(self.cfg.min_order_usd/st.bid)*st.bid:
            return "", ""
        return "", ""

    def render(self) -> Group:
        acquired = self.lock.acquire(timeout=1.0)
        if not acquired:
            return Group(Text("Dashboard lock busy — retrying…"))
        try:
            states = list(self.states.values())
            stats = SessionStats(
                start_ts=self.stats.start_ts,
                gross_closed_pnl=self.stats.gross_closed_pnl,
                fees_paid=self.stats.fees_paid,
                volume_usd=self.stats.volume_usd,
                fills=self.stats.fills,
                processed_fills=set(),
                best_net_pnl=self.stats.best_net_pnl,
                rejected=self.stats.rejected,
                orders_sent=self.stats.orders_sent,
                cancels_sent=self.stats.cancels_sent,
            )
            status = self.status
            cfg = self.cfg
        finally:
            self.lock.release()

        mode = "[bold red]LIVE[/]" if cfg.live else "[bold yellow]DRY-RUN[/]"
        exec_txt = (f"[bold green]MAKER post-only +{cfg.maker_offset_pct:g}%[/]"
                    if cfg.is_maker else "[bold magenta]TAKER IOC[/]")
        spread_txt = ("spread gate off (maker)" if cfg.is_maker
                      else f"spread< {cfg.max_spread_pct:.3f}% ({cfg.max_spread_bps:.3f}bps)")
        title = Text.from_markup(
            f"Hyperliquid HIP Spread Bot  {mode}  {exec_txt}  {spread_txt}"
        )

        runtime = int(time.time() - stats.start_ts)
        hh, rem = divmod(runtime, 3600)
        mm, ss = divmod(rem, 60)
        runtime_s = f"{hh}h {mm:02d}m {ss:02d}s" if hh else f"{mm}m {ss:02d}s"

        net_color = "green" if stats.net_pnl >= 0 else "red"
        top = Table.grid(expand=True)
        top.add_column(ratio=1)
        top.add_column(ratio=1)
        top.add_column(ratio=1)
        top.add_column(ratio=1)
        top.add_row(
            f"[dim]Runtime[/]\n[bold]{runtime_s}[/]",
            f"[dim]Net PnL[/]\n[{net_color}]{fmt_usd(stats.net_pnl)}[/]",
            f"[dim]Volume[/]\n[bold cyan]{fmt_usd(stats.volume_usd)}[/]",
            f"[dim]PnL/min[/]\n[bold]{fmt_usd(stats.pnl_per_min)}[/]",
        )
        top.add_row(
            f"[dim]PnL/$1M[/]\n[bold]{fmt_usd(stats.pnl_per_million)}[/]",
            f"[dim]Vol/min[/]\n[bold cyan]{fmt_usd(stats.volume_per_min)}[/]",
            f"[dim]Fills/min[/]\n[bold]{stats.fills_per_min:.2f}[/]",
            f"[dim]Orders/Cancels[/]\n[bold]{stats.orders_sent}/{stats.cancels_sent}[/]",
        )

        table = Table(box=box.SIMPLE_HEAVY, expand=True, show_lines=False)
        table.add_column("Market", style="bold cyan", no_wrap=True)
        table.add_column("Coin", style="magenta", no_wrap=True)
        table.add_column("Bid / Ask", justify="right")
        table.add_column("Spread", justify="right")
        table.add_column("Age", justify="right")
        table.add_column("Src", justify="center")
        table.add_column("Pos", justify="right")
        table.add_column("Oids", justify="center")
        table.add_column("Action", overflow="fold")

        for st in states:
            spread_color = "green" if st.spread_bps < cfg.max_spread_bps else "red"
            pos_color = "green" if st.position > 0 else "red" if st.position < 0 else "white"
            bidask = f"{st.bid:g} / {st.ask:g}" if st.has_bbo else "-- / --"
            spread = "--" if not math.isfinite(st.spread_bps) else f"[{spread_color}]{st.spread_bps:.3f}bps[/]"
            oids = f"{'B' if st.bid_oid else '-'}{'A' if st.ask_oid else '-'}"
            action = st.last_action
            if st.last_error:
                action += f" | [red]{st.last_error[:80]}[/]"
            table.add_row(
                st.spec.display_name or st.spec.symbol,
                st.spec.symbol,
                bidask,
                spread,
                fmt_age(st.last_book_ts),
                st.book_source,
                f"[{pos_color}]{st.position:+g}[/]\n[dim]{fmt_usd(st.position_usd)}[/]",
                oids,
                action,
            )

        footer = (
            f"Status: {status} | Mode: {'HIP-4 Outcome' if cfg.worldcup else 'perp/spot'} | "
            f"Dex: {cfg.perp_dex or 'main'} | "
            f"Order: {fmt_usd(cfg.order_usd)} per leg | "
            f"Cap: {fmt_usd(cfg.max_position_usd)} per market | "
            f"Started: {datetime.fromtimestamp(stats.start_ts).strftime('%H:%M:%S')}"
        )

        return Group(
            Align.center(title),
            Panel(top, box=box.ROUNDED),
            table,
            Panel(footer, box=box.ROUNDED, style="dim"),
        )


def build_config(argv: Optional[List[str]] = None) -> BotConfig:
    load_dotenv_light()

    parser = argparse.ArgumentParser(description="Hyperliquid HIP spread-volume bot")
    parser.add_argument("--live", action="store_true", help="send real orders; default is dry-run")
    parser.add_argument("--testnet", action="store_true", help="use Hyperliquid testnet")
    parser.add_argument("--dex", default=os.getenv("HL_PERP_DEX", "xyz"), help="perp dex, e.g. xyz or empty")
    parser.add_argument("--symbols", default=os.getenv("HL_SYMBOLS", ""), help="comma-separated exact symbols, #N coins, or Outcome slugs")
    parser.add_argument("--keywords", default=os.getenv("HL_KEYWORDS", DEFAULT_KEYWORDS), help="comma keywords")
    parser.add_argument("--worldcup", action="store_true", help="force HIP-4 Outcome mode")
    parser.add_argument("--legacy-scan", action="store_true", help="use old perp/HIP-3 keyword discovery instead of HIP-4 Outcome")
    parser.add_argument("--countries", default=os.getenv("HL_WORLDCUP_COUNTRIES", DEFAULT_WORLDCUP_COUNTRIES))
    parser.add_argument("--outcome-side", choices=("yes", "no"), default=os.getenv("HL_OUTCOME_SIDE", "no"))
    parser.add_argument("--max-symbols", type=int, default=int(os.getenv("HL_MAX_SYMBOLS", "8")))
    parser.add_argument("--order-usd", type=float, default=float(os.getenv("HL_ORDER_USD", "45")))
    parser.add_argument("--min-order-usd", type=float, default=float(os.getenv("HL_MIN_ORDER_USD", "45")))
    parser.add_argument("--close-min-order-usd", type=float, default=float(os.getenv("HL_CLOSE_MIN_ORDER_USD", "0")))
    parser.add_argument("--max-spread-pct", type=float, default=float(os.getenv("HL_MAX_SPREAD_PCT", str(DEFAULT_MAX_SPREAD_PCT))))
    parser.add_argument("--max-position-usd", type=float, default=float(os.getenv("HL_MAX_POSITION_USD", "250")))
    parser.add_argument("--min-action-interval", type=float, default=float(os.getenv("HL_MIN_ACTION_INTERVAL", "0.03")))
    parser.add_argument("--stale-sec", type=float, default=float(os.getenv("HL_STALE_SEC", "1.2")))
    parser.add_argument("--refresh-hz", type=float, default=float(os.getenv("HL_REFRESH_HZ", "12")))
    parser.add_argument("--rest-bbo-hz", type=float, default=float(os.getenv("HL_REST_BBO_HZ", "4")))
    parser.add_argument("--rest-workers", type=int, default=int(os.getenv("HL_REST_WORKERS", "24")))
    parser.add_argument("--rest-max-per-sweep", type=int, default=int(os.getenv("HL_REST_MAX_PER_SWEEP", "2")))
    parser.add_argument("--rest-429-backoff-sec", type=float, default=float(os.getenv("HL_REST_429_BACKOFF_SEC", "2.5")))
    parser.add_argument("--exec", dest="exec_mode", choices=("taker", "maker"),
                        default=os.getenv("HL_EXEC_MODE", "taker"),
                        help="taker = IOC crossing the spread (default) | maker = post-only limit (0 slippage, maker fees)")
    parser.add_argument("--maker-offset-pct", type=float,
                        default=float(os.getenv("HL_MAKER_OFFSET_PCT", "0")),
                        help="maker mode: %% behind the touch, same convention as --max-spread-pct "
                             "(e.g. 0.02 = 0.02%% = 2 bps; 0 = peg to BBO). Also selectable at launch.")
    parser.add_argument("--market-slippage-bps", type=float, default=float(os.getenv("HL_MARKET_SLIPPAGE_BPS", "5")))
    parser.add_argument("--market-cycle-cooldown", type=float, default=float(os.getenv("HL_MARKET_CYCLE_COOLDOWN", "0.12")))
    parser.add_argument("--account-sync-sec", type=float, default=float(os.getenv("HL_ACCOUNT_SYNC_SEC", "2")))
    parser.add_argument("--stop-loss-usd", type=float, default=float(os.getenv("HL_STOP_LOSS_USD", "50")))
    parser.add_argument("--take-profit-usd", type=float, default=float(os.getenv("HL_TAKE_PROFIT_USD", "0")))
    parser.add_argument(
        "--account",
        default=(
            os.getenv("HL_OUTCOME_ACCOUNT_ADDRESS")
            or os.getenv("WALLET_ADDRESS_OUTCOME")
            or os.getenv("HL_ACCOUNT_ADDRESS")
            or os.getenv("WALLET_ADDRESS", "")
        ),
    )
    parser.add_argument("--scan-only", action="store_true", help="only list matching markets")
    args = parser.parse_args(argv)

    private_key = (
        os.getenv("HL_OUTCOME_PRIVATE_KEY")
        or os.getenv("PRIVATE_KEY_OUTCOME")
        or os.getenv("HL_AGENT_PRIVATE_KEY")
        or os.getenv("PRIVATE_KEY", "")
    )
    base_url = constants.TESTNET_API_URL if args.testnet else constants.MAINNET_API_URL
    dex = args.dex.strip()
    symbols = parse_csv(args.symbols)
    looks_hip4 = any(
        symbol.strip().startswith("#") or "world-cup-champion" in symbol.lower()
        for symbol in symbols
    )
    worldcup = bool(args.worldcup or looks_hip4 or (not args.legacy_scan and not symbols))
    if worldcup:
        # HIP-4 must never silently sign with the general trading wallet.
        account_address = (
            os.getenv("HL_OUTCOME_ACCOUNT_ADDRESS")
            or os.getenv("WALLET_ADDRESS_OUTCOME", "")
        ).strip()
        private_key = (
            os.getenv("HL_OUTCOME_PRIVATE_KEY")
            or os.getenv("PRIVATE_KEY_OUTCOME", "")
        ).strip()
    else:
        account_address = args.account.strip()

    return BotConfig(
        base_url=base_url,
        perp_dex=dex,
        live=bool(args.live),
        symbols=symbols,
        keywords=parse_csv(args.keywords),
        max_symbols=max(1, args.max_symbols),
        order_usd=max(1.0, args.order_usd),
        min_order_usd=max(10.0, args.min_order_usd),
        close_min_order_usd=max(0.0, args.close_min_order_usd),
        max_spread_pct=max(0.0, args.max_spread_pct),
        max_position_usd=max(1.0, args.max_position_usd),
        min_action_interval_sec=max(0.01, args.min_action_interval),
        stale_sec=max(0.5, args.stale_sec),
        refresh_hz=max(0.5, args.refresh_hz),
        stop_loss_usd=max(1.0, args.stop_loss_usd),
        take_profit_usd=max(0.0, args.take_profit_usd),
        rest_bbo_hz=max(0.0, args.rest_bbo_hz),
        rest_workers=max(1, args.rest_workers),
        rest_max_per_sweep=max(1, args.rest_max_per_sweep),
        rest_429_backoff_sec=max(0.5, args.rest_429_backoff_sec),
        market_slippage_bps=max(0.0, args.market_slippage_bps),
        market_cycle_cooldown_sec=max(0.02, args.market_cycle_cooldown),
        account_sync_sec=max(0.5, args.account_sync_sec),
        account_address=account_address,
        private_key=private_key.strip(),
        scan_only=bool(args.scan_only),
        worldcup=worldcup,
        countries=parse_csv(args.countries),
        outcome_side=args.outcome_side,
        exec_mode=str(args.exec_mode).strip().lower(),
        maker_offset_pct=max(0.0, args.maker_offset_pct),
    )


def main(argv: Optional[List[str]] = None) -> int:
    cfg = build_config(argv)
    bot = HyperliquidSpreadBot(cfg)
    bot.run()
    return 0

# --- merged from outcome_reads.py ---

"""Parallel, read-only account snapshots with persistent per-thread HTTP sessions.

Exchange submissions never enter this module. Consumers still validate both
responses and reject snapshots overtaken by WebSocket account revisions.
"""
from concurrent.futures import ThreadPoolExecutor, wait
import threading

import requests

_local = threading.local()


def read_info(base_url, payload, *, timeout=10):
    global _INFO_BACKOFF_UNTIL, _INFO_BACKOFF_SEC
    now = time.monotonic()
    with _INFO_BACKOFF_LOCK:
        if now < _INFO_BACKOFF_UNTIL:
            raise RateLimited("429 backoff %.0fs" % (_INFO_BACKOFF_UNTIL-now))
    if not hasattr(_local, 'session'):
        _local.session = requests.Session()
    try:
        response = _local.session.post(base_url+'/info', json=payload, timeout=timeout)
        if response.status_code == 429:
            retry = response.headers.get('Retry-After', '')
            try:
                delay = max(1.0, float(retry))
            except (TypeError, ValueError):
                delay = min(60.0, max(1.0, _INFO_BACKOFF_SEC * 2))
            with _INFO_BACKOFF_LOCK:
                _INFO_BACKOFF_SEC = max(delay, _INFO_BACKOFF_SEC)
                _INFO_BACKOFF_UNTIL = time.monotonic() + _INFO_BACKOFF_SEC
            raise RateLimited("429 backoff %.0fs" % _INFO_BACKOFF_SEC,
                              retry_after=_INFO_BACKOFF_SEC)
        response.raise_for_status()
        with _INFO_BACKOFF_LOCK:
            _INFO_BACKOFF_SEC = 0.0
            _INFO_BACKOFF_UNTIL = 0.0
        return response.json()
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 429:
            with _INFO_BACKOFF_LOCK:
                _INFO_BACKOFF_SEC = min(60.0, max(1.0, _INFO_BACKOFF_SEC * 2))
                _INFO_BACKOFF_UNTIL = time.monotonic() + _INFO_BACKOFF_SEC
            raise RateLimited("429 backoff %.0fs" % _INFO_BACKOFF_SEC,
                              retry_after=_INFO_BACKOFF_SEC) from exc
        raise


class OutcomeAccountReads:
    """Parallel spot balances + open orders for strict reconciliation.

    The account hot path is websocket-driven (spotState/openOrders). This
    reader is only used at startup, every account_reconcile_sec, recovery and
    cleanup, so it deliberately has no cache and never returns stale data.
    """

    def __init__(self, base_url, account, *, read=read_info):
        self.base_url, self.account, self.read = base_url, account, read
        self.lock = threading.Lock()
        self.closed = False
        self.backoff_sec = 0.0
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='outcome-account')

    def snapshot(self, **_kwargs):
        with self.lock:
            if self.closed:
                raise RuntimeError('Outcome account reader closed')
        futures = [self.pool.submit(self.read, self.base_url, {'type': kind, 'user': self.account})
                   for kind in ('spotClearinghouseState', 'openOrders')]
        wait(futures)
        try:
            return tuple(future.result() for future in futures)
        except RateLimited as exc:
            self.backoff_sec = max(1.0, float(exc.retry_after or 0) or self.backoff_sec * 2)
            raise
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 429:
                self.backoff_sec = min(60.0, max(1.0, self.backoff_sec * 2))
                raise RateLimited('account /info 429', retry_after=self.backoff_sec) from exc
            raise

    def close(self):
        with self.lock:
            if not self.closed:
                self.closed = True
                self.pool.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    raise SystemExit(main())
