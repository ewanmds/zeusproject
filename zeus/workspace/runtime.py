"""Tenant-owned managers and public read projections. No global env mutation."""
from contextlib import nullcontext
import math
import os
from pathlib import Path
import threading
import time
import uuid

from .accounts import AccountContext
from zeus.journal_archive import HISTORY_FILE, build_history_index, load_history
from zeus.safety import safe_error


def manager_guard(manager):
    """Serialize process-registry snapshots without requiring a fake lock."""
    lock = getattr(manager, 'lock', None)
    return lock if lock is not None else nullcontext()


class CapacityError(RuntimeError):
    """The workspace cannot open another tenant manager right now."""


def number(value):
    """Best-effort float for archived statistics; unknown/invalid reads as 0."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def visible_session(row, kind):
    cfg = row.get('config', {})
    phase = row.get('phase', 'connecting')
    complete = row.get('accounting_complete', True) and not row.get('stale') and all(
        isinstance(row.get(k), (int, float)) and not isinstance(row[k], bool) and math.isfinite(row[k])
        for k in ('volume_usd', 'net_pnl', 'fees', 'fills'))
    config = {k: cfg.get(k) for k in ('selection_mode', 'boosted', 'exec_mode', 'order_size_usd',
              'max_position_usd', 'outcome_side', 'strategy', 'offset_bps', 'auto_max_spread_bps',
              'session_duration_sec', 'target_volume_usd', 'session_expires_at', 'session_stop_loss_usd') if k in cfg}
    reason = (row.get('error') or row.get('cleanup_error') or row.get('blocked_reason')
              or row.get('recovery_error') or row.get('auto_rotation_reason') or row.get('stop_reason') or '')
    reason = safe_error(reason) if reason else ''
    if reason.startswith('Placement still unconfirmed'):
        reason = 'Placement non confirmé : vérification du CLOID en cours'
    elif reason.startswith('Placement client IDs remain unconfirmed'):
        reason = 'Placement non confirmé : réconciliation manuelle requise'
    return {'id': row.get('session_id') or row.get('key') or row.get('token'), 'kind': kind,
        'strategy': 'outcome' if kind == 'outcome' else cfg.get('strategy', 'bbo'),
        'name': row.get('market_name') or row.get('symbol') or row.get('market') or row.get('token', 'Session'),
        'market': row.get('market') or row.get('symbol'), 'phase': phase,
        'running': bool(row.get('running')), 'cleanup_confirmed': row.get('cleanup_confirmed') is True,
        'started': row.get('started') or 0, 'duration_sec': row.get('duration_sec') or 0,
        'volume_usd': row.get('volume_usd') if complete else None,
        'net_pnl': row.get('net_pnl') if complete else None, 'fees': row.get('fees') if complete else None,
        'fills': row.get('fills') if complete else None, 'cost_per_1m': row.get('cost_per_1m') if complete else None,
        'known_volume_usd': row.get('known_volume_usd', row.get('volume_usd')),
        'known_net_pnl': row.get('known_net_pnl', row.get('net_pnl')),
        'known_fees': row.get('known_fees', row.get('fees')),
        'known_fills': row.get('known_fills', row.get('fills')),
        'position_usd': row.get('position_usd'), 'stale': bool(row.get('stale')),
        'accounting_complete': bool(complete), 'config': config, 'quotes': row.get('quotes', []),
        'state': row.get('execution_state') or row.get('action') or phase,
        'reason': reason,
        'exit_requested': bool(row.get('exit_requested') or phase == 'draining'),
        'stop_reason': row.get('stop_reason') or '',
        'rotations': row.get('auto_rotations', 0),
        'rank': row.get('auto_market_rank'),
        'best_rank': row.get('auto_best_rank'),
        'best_market': row.get('auto_best_market'),
        'rotation_state': row.get('auto_rotation_state') or '',
        'recovery_error': safe_error(row.get('recovery_error') or ''),
        'recovery_since': row.get('recovery_since') or 0,
        'no_fill_sec': row.get('auto_no_fill_sec'),
        'inventory_blocked_sec': row.get('auto_inventory_blocked_sec') or 0,
        'position_qty': row.get('position_qty'),
        'unsellable_qty': row.get('unsellable_qty'),
        'dust_usd': row.get('dust_usd'),
        'available_usdc': row.get('available_usdc')}


HISTORY_LIMIT = 100


def compact_sessions(sessions, limit=HISTORY_LIMIT):
    """Keep the payload bounded while preserving every unresolved session.

    Completed rows dominate long-running accounts. Their order book is no
    longer needed, and the UI only renders a recent history, so drop the heavy
    quotes and cap the terminal list. Live/unconfirmed rows are never dropped.
    """
    live, done = [], []
    for session in sessions:
        if session.get("running") or not session.get("cleanup_confirmed"):
            live.append(session)
        else:
            done.append(session)
    done.sort(key=lambda row: row.get("started") or 0, reverse=True)
    kept = live + done[:max(0, int(limit))]
    for session in kept:
        if not session.get("running"):
            session["quotes"] = []
    return kept


class Runtimes:
    def __init__(self, root, store, accounts, manager_factory=None):
        self.root, self.store, self.accounts = Path(root), store, accounts
        self.factory = manager_factory
        self.items, self.locks, self.read_locks, self.cache = {}, {}, {}, {}
        self.outcome_history = {}
        self.history_cache = {}
        self.guard = threading.RLock()
        self.source = uuid.uuid4().hex
        self.revisions = {}
        # Each tenant manager owns a recovery thread and caches. SIWE is free,
        # so an unbounded map lets any new wallet exhaust the process.
        self.max_managers = 64
        self.touched = {}

    def tenant_lock(self, owner):
        with self.guard: return self.locks.setdefault(owner, threading.RLock())

    @staticmethod
    def _idle(manager):
        """Safe to drop: no live worker and no unresolved journal."""
        if manager.obi_procs or manager.outcome.procs:
            return False
        return all(record.get('cleanup_confirmed') for _, record in manager._session_files())

    def _evict_idle(self):
        with self.guard:
            items = list(self.items.items())
        if len(items) < self.max_managers:
            return True
        now = time.monotonic()
        for owner, manager in items:
            # Only a long-idle tenant is a candidate: a launch that just
            # fetched this manager must never see it closed underneath.
            if now - self.touched.get(owner, 0) < 600:
                continue
            try:
                if not self._idle(manager):
                    continue
            except Exception:
                continue
            with self.guard:
                if self.items.get(owner) is not manager:
                    continue
                self.items.pop(owner, None)
                self.cache.pop(owner, None)
                self.outcome_history.pop(owner, None)
                self.history_cache.pop(owner, None)
                self.revisions.pop(owner, None)
                self.touched.pop(owner, None)
                # Keep the (tiny) per-owner locks: a thread may already be
                # waiting on one, and replacing it would break serialization.
            try:
                close = getattr(manager.outcome, "close", None)
                if close is not None:
                    close()
                else:
                    manager.outcome.rotation.close()
                manager.stop_grid(None, False)
            except Exception as exc:
                import logging
                from zeus.safety import safe_error
                logging.getLogger(__name__).error('Workspace tenant eviction cleanup failed: %s', safe_error(exc))
            return True
        return False

    def manager(self, owner):
        with self.guard:
            if owner in self.items:
                self.touched[owner] = time.monotonic()
                return self.items[owner]
        if not self._evict_idle():
            raise CapacityError('Workspace is at capacity; try again later')
        with self.guard:
            if owner not in self.items:
                factory = self.factory
                if factory is None:
                    from zeus.server import BotManager
                    factory = BotManager
                agent = self.store.agent(owner, secret=True)
                context = AccountContext(owner, owner, agent['address'] if agent else '',
                                         agent['private_key'] if agent else '')
                self.items[owner] = factory(state_dir=self.root/'tenants'/owner[2:], account_context=context)
            self.touched[owner] = time.monotonic()
            return self.items[owner]

    def invalidate(self, owner):
        with self.guard: self.cache.pop(owner, None)

    def execution_revision(self, owner):
        manager = self.manager(owner)
        journals = {str(path) for path, _ in manager._session_files(fresh=True)}
        with manager_guard(manager):
            processes = {(key, info['proc'].pid) for key, info in manager.obi_procs.items()}
            processes.update((key, info['proc'].pid) for key, info in manager.outcome.procs.items())
        return frozenset(journals), frozenset(processes)

    def snapshot(self, owner):
        with self.guard:
            read_lock = self.read_locks.setdefault(owner, threading.Lock())
        # Starting/stopping can perform slow exchange reads. They must not
        # hold the lock used by this tenant's dashboard or live stream.
        with read_lock:
            cached = self.cache.get(owner)
            if cached and time.monotonic()-cached[0] < .25: return cached[1]
            manager = self.manager(owner)
            with manager_guard(manager):
                outcome_procs = dict(manager.outcome.procs)
                grid_procs = dict(manager.obi_procs)
            outcome = manager.get_worldcup_stats()
            active = outcome.get('display_bots', [])
            active_groups = {r['session_id'] for r in active}
            sessions = [visible_session(b, 'outcome') for b in active]
            sessions.extend(self._outcome_history(owner, manager.outcome, outcome_procs, active_groups))
            grid = manager.get_grid_stats()
            attached_grid = {Path(i['safety_file']).stem for i in grid_procs.values() if i.get('safety_file')}
            for b in grid.get('bots', []):
                row = dict(b)
                row.setdefault('session_id', b.get('token') or b.get('key') or b.get('symbol'))
                row.setdefault('config', {})
                row['config'] = {**row['config'], 'strategy': b.get('strategy', row['config'].get('strategy', 'bbo'))}
                if row['session_id'] not in attached_grid and row.get('phase') == 'failed':
                    row['running'] = False
                sessions.append(visible_session(row, 'grid'))
            known = {s['id'] for s in sessions}
            for _, record in manager._session_files():
                session_id = record.get('session_id')
                symbols = record.get('symbols') or []
                if record.get('account_kind') != 'perp' or not session_id or session_id in known or not symbols:
                    continue
                snap = {}
                try:
                    from zeus.safety import read_json
                    candidate = read_json(record['stats_file'])
                    if candidate.get('symbol') == symbols[0] and candidate.get('start_time', 0) >= record.get('started', 0)-5:
                        for field in ('volume', 'rpnl', 'fees', 'fills'):
                            if candidate.get(field) is not None:
                                float(candidate[field])
                        snap = candidate
                except (OSError, KeyError, ValueError, TypeError):
                    snap = {}
                complete = bool(snap) and snap.get('accounting_complete') is not False
                row = {**record, 'running': False, 'symbol': symbols[0],
                       'accounting_complete': complete, 'volume_usd': snap.get('volume'),
                       'net_pnl': number(snap.get('rpnl', 0))-number(snap.get('fees', 0)) if complete else None,
                       'fees': snap.get('fees'), 'fills': snap.get('fills'),
                       'position_usd': 0 if record.get('cleanup_confirmed') else None,
                       'duration_sec': max(0, number(snap.get('end_time') or snap.get('ts') or 0)-number(snap.get('start_time') or 0))}
                row['cost_per_1m'] = -row['net_pnl']*1e6/row['volume_usd'] if complete and row['volume_usd'] else None
                sessions.append(visible_session(row, 'grid'))
            sessions = compact_sessions(sessions)
            sessions.sort(key=lambda b: b.get('started') or 0, reverse=True)
            # The account summary and the "En cours" count describe live
            # execution only. Unconfirmed stopped rows stay available in
            # "Terminées", but they are not current activity.
            active_rows = [s for s in sessions if s['running']]
            metrics = self.metrics(active_rows)
            self.revisions[owner] = self.revisions.get(owner, 0)+1
            result = {'type': 'workspace', 'owner': owner, 'source_id': self.source,
                      'revision': self.revisions[owner], 'published_at': time.time(),
                      'sessions': sessions, 'metrics': metrics}
            self.cache[owner] = (time.monotonic(), result)
            return result

    def history(self, owner, days=90):
        """Read the compact performance index; never scan archive on live ticks."""
        days = max(1, min(365, int(days)))
        key = (owner, days)
        with self.guard:
            cached = self.history_cache.get(key)
            if cached and time.monotonic() - cached[0] < 30:
                return cached[1]
        root = self.root / 'tenants' / owner[2:]
        if not (root / HISTORY_FILE).exists():
            # First Performance view: build once in this request's worker
            # thread. Live snapshots keep their own cache and locks.
            build_history_index(root)
        rows = load_history(root, days)
        with self.guard:
            self.history_cache[key] = (time.monotonic(), rows)
        return rows

    def _outcome_history(self, owner, outcome, procs, active_groups):
        groups = {}
        for path, record in outcome.records():
            group = (record.get('config') or {}).get('auto_group_id') or record['session_id']
            if group not in active_groups:
                groups.setdefault(group, []).append((path, record))
        cached = self.outcome_history.get(owner, {})
        next_cache, rows = {}, []
        for group, records in groups.items():
            # Active groups are already projected by status(). A confirmed
            # archive only needs rebuilding when its journal or stats change.
            version = tuple(self._archive_version(r) for _, r in records)
            previous = cached.get(group)
            if previous is not None and previous[0] == version:
                row = previous[1]
            else:
                members = [outcome._entry(p, r, procs.get(r['session_id'])) for p, r in records]
                row = self._outcome_history_row(group, members)
            if row['cleanup_confirmed'] and all(version):
                next_cache[group] = (version, row)
            rows.append(row)
        self.outcome_history[owner] = next_cache
        return rows

    @staticmethod
    def _archive_version(record):
        stats_file = record.get('stats_file')
        if record.get('cleanup_confirmed') is not True:
            return None
        if not stats_file:
            return (record, None, None)
        try:
            stats = os.stat(stats_file)
        except FileNotFoundError:
            return (record, None, None)
        except OSError:
            return None
        return (record, stats.st_mtime_ns, stats.st_size)

    @staticmethod
    def _outcome_history_row(group, members):
        row = dict(max(members, key=lambda b: b.get('started', 0)))
        row['session_id'] = group
        row['started'] = min(b.get('started', 0) for b in members)
        complete = all(b.get('accounting_complete') and not b.get('stale') for b in members)
        for field in ('volume_usd', 'net_pnl', 'fees', 'fills'):
            row[field] = sum(b.get(field) or 0 for b in members) if complete else None
            known = [b.get(field) for b in members
                     if isinstance(b.get(field), (int, float)) and math.isfinite(b.get(field))]
            row[f'known_{field}'] = sum(known) if known else None
        row['accounting_complete'] = complete
        row['running'] = any(b.get('running') for b in members)
        unresolved = [b for b in members if b.get('cleanup_confirmed') is not True]
        row['cleanup_confirmed'] = not unresolved
        row['phase'] = ('draining' if any(b.get('phase') == 'draining' for b in members)
                        else 'failed' if unresolved else row.get('phase'))
        if unresolved:
            # Keep the market and error of the leg that blocks reconciliation.
            blocker = max(unresolved, key=lambda b: b.get('started', 0))
            row['market'] = blocker.get('market') or row.get('market')
            row['market_name'] = blocker.get('market_name') or row.get('market_name')
            for field in ('error', 'cleanup_error', 'recovery_error',
                          'blocked_reason', 'stop_reason'):
                row[field] = blocker.get(field) or row.get(field)
        row['exit_requested'] = any(b.get('exit_requested') or b.get('phase') == 'draining'
                                    for b in members)
        row['cost_per_1m'] = -row['net_pnl']*1e6/row['volume_usd'] if complete and row['volume_usd'] else None
        return visible_session(row, 'outcome')

    @staticmethod
    def metrics(rows):
        result = {'active': sum(r['running'] for r in rows), 'accounting_complete':
                  all(r['accounting_complete'] for r in rows)}
        for k in ('volume_usd', 'net_pnl', 'fees', 'fills'):
            result[k] = sum(r[k] or 0 for r in rows) if result['accounting_complete'] else None
        result['cost_per_1m'] = -result['net_pnl']*1e6/result['volume_usd'] if result['volume_usd'] else None
        return result

    def launch(self, owner, payload):
        from zeus.server import WorldcupStartRequest, GridStartRequest, manager as legacy
        with self.tenant_lock(owner):
            context = self.accounts.context(owner)  # Independently verify current approval before launch.
            legacy_accounts = {os.getenv('WALLET_ADDRESS', '').lower(), os.getenv('WALLET_ADDRESS_OUTCOME', '').lower()}
            if owner in legacy_accounts:
                for _, row in legacy._session_files(fresh=True):
                    if not row.get('cleanup_confirmed'):
                        raise ValueError('Stop and verify the previous private workspace before starting this account here')
            manager = self.manager(owner)
            manager.account_context = context
            if payload['strategy'] == 'outcome':
                mode = str(payload.get('selection_mode') or 'auto')
                if mode == 'manual':
                    market = str(payload.get('market') or '').strip()
                    if not market:
                        raise ValueError('Choose an Outcome market')
                    rotate = bool(payload.get('manual_auto_rotate', False))
                    req = WorldcupStartRequest(
                        selection_mode='manual', market=market,
                        outcome_side=payload['side'], exec_mode='maker',
                        two_sided=True, full_size_quotes=True,
                        order_size_usd=payload['order_usd'],
                        max_position_usd=payload['position_cap'],
                        auto_max_spread_bps=payload['spread_bps'],
                        auto_rotate=rotate, manual_auto_rotate=rotate,
                        auto_rotation_after_sec=180,
                        session_duration_sec=payload.get('duration_sec'),
                        target_volume_usd=payload.get('target_volume_usd'),
                        session_stop_loss_usd=payload.get('stop_loss_usd', 50))
                else:
                    req = WorldcupStartRequest(selection_mode='auto', boosted=mode == 'boosted',
                          outcome_side=payload['side'], exec_mode='maker',
                          two_sided=True, full_size_quotes=True, order_size_usd=payload['order_usd'],
                          max_position_usd=payload['position_cap'], auto_max_spread_bps=payload['spread_bps'],
                          # Low fills rotate to the next market. The logical
                          # session stays visible under one auto_group_id; it never
                          # ends unless the user presses Stop. Keep a long enough
                          # window for the post-only queue to actually fill.
                          auto_rotate=True, auto_rotation_after_sec=180,
                          session_duration_sec=payload.get('duration_sec'), target_volume_usd=payload.get('target_volume_usd'),
                          session_stop_loss_usd=payload.get('stop_loss_usd', 50))
                result = manager.start_worldcup(req)
            else:
                req = GridStartRequest(token=payload['market'], strategy=payload['strategy'], mode='live',
                      order_size_usd=payload['order_usd'], offset_bps=payload['offset_bps'])
                manager.start_grid(req)
                token_key = (req.token or 'SP500').strip().upper()
                with manager_guard(manager):
                    info = manager.obi_procs.get(token_key)
                if info is None:
                    raise RuntimeError('Session started but its worker was not registered; verify before retrying')
                result = {'session_id': Path(info['safety_file']).stem, 'phase': 'connecting'}
            self.invalidate(owner)
            return result

    def stop(self, owner, session_id, *, immediate=False):
        with self.tenant_lock(owner):
            self.invalidate(owner)
            row = next((s for s in self.snapshot(owner)['sessions'] if s['id'] == session_id), None)
            if not row: raise KeyError('Session not found')
            if not row['running'] and row['cleanup_confirmed']: return self.snapshot(owner)
            manager = self.manager(owner)
            if row['kind'] == 'outcome':
                if immediate:
                    manager.outcome.stop_now(session_id)
                else:
                    manager.stop_worldcup(session_id)
            else:
                # Resolve only this tenant's known Grid identity to its actual token.
                with manager_guard(manager):
                    grid_items = list(manager.obi_procs.items())
                token = next((key for key, info in grid_items
                              if key == session_id or info.get('safety_file') and Path(info['safety_file']).stem == session_id), None)
                if token is None: raise ValueError('Interrupted session: verify its stop first')
                manager.stop_grid(token)
            self.invalidate(owner)
            return self.snapshot(owner)

    def resume_exit(self, owner, session_id):
        """Start an exit-only worker for a stopped, unconfirmed Outcome session."""
        with self.tenant_lock(owner):
            manager = self.manager(owner)
            result = manager.resume_worldcup_exit(session_id)
            self.invalidate(owner)
            snapshot = self.snapshot(owner)
            return {**snapshot, 'resumed_session_id': result.get('session_id')}

    def resume_trading(self, owner, session_id):
        """Resume bid+ask trading on the same market after an interruption."""
        with self.tenant_lock(owner):
            manager = self.manager(owner)
            result = manager.resume_worldcup_trading(session_id)
            self.invalidate(owner)
            snapshot = self.snapshot(owner)
            return {**snapshot, 'resumed_session_id': result.get('session_id')}

    def outcome_busy_markets(self, owner):
        """Markets that cannot be launched now, mapped to the UI reason.

        Use the supervisor's latest record per market rather than the grouped
        workspace sessions: an unresolved old rotation leg must block its own
        market, never the latest market of its group.
        """
        stats = self.manager(owner).get_worldcup_stats() or {}
        busy = {}
        for bot in stats.get('bots') or []:
            market = bot.get('market') or bot.get('symbol')
            if not market:
                continue
            if bot.get('running'):
                busy[market] = 'Déjà en session'
            elif bot.get('cleanup_confirmed') is not True:
                busy[market] = 'Arrêt non confirmé sur ce marché'
        return busy

    def reconcile(self, owner):
        with self.tenant_lock(owner):
            result = self.manager(owner).reconcile_sessions()
            self.invalidate(owner)
            return result

    def close(self):
        import logging
        from zeus.safety import safe_error
        for manager in list(self.items.values()):
            try:
                close = getattr(manager.outcome, "close", None)
                if close is not None:
                    close()
                else:
                    manager.outcome.rotation.close()
            except Exception as exc:
                logging.getLogger(__name__).error('Workspace outcome close failed: %s', safe_error(exc))
            # Run every tenant's existing cleanup even if one cannot confirm.
            for stop in (lambda: manager.stop_grid(None, False), manager.stop_worldcup):
                try: stop()
                except Exception as exc:
                    logging.getLogger(__name__).error('Workspace cleanup unconfirmed: %s', safe_error(exc))
