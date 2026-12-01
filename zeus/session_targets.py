"""A target stops new purchases; the existing maker drain confirms the exit."""
MARKET_CUTOFF_REASON = 'Market schedule cutoff: finishing maker exit'


def market_cutoff_reason(cutoff, now):
    return MARKET_CUTOFF_REASON if cutoff is not None and now >= cutoff else None


def rotation_exit_reason(reason):
    return str(reason or '').lower().startswith('low executed') or reason == MARKET_CUTOFF_REASON


def finish_reason(config, current_volume, now):
    deadline = config.get('session_expires_at')
    if deadline is not None and now >= deadline:
        return 'Session duration reached: finishing maker exit'
    target = config.get('target_volume_usd')
    if target is not None and current_volume is not None:
        if config.get('session_volume_carry', 0)+current_volume >= target:
            return 'Session volume reached: finishing maker exit'
    return None
