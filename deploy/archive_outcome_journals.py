#!/usr/bin/env python3
"""Move old confirmed Outcome journals out of the hot tenant directory.

Run from the repository root or via the systemd timer. No network and no
credentials are needed: this only reads/writes session journals.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from zeus.journal_archive import (  # noqa: E402
    archive_terminal_journals,
    build_history_index,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--tenants",
        default=str(ROOT / ".zeus-workspace" / "tenants"),
        help="Directory containing one subdirectory per wallet account",
    )
    parser.add_argument("--keep-recent", type=int, default=100)
    parser.add_argument("--recent-sec", type=float, default=7200.0)
    args = parser.parse_args()
    tenants = Path(args.tenants)
    if not tenants.is_dir():
        print(f"tenants directory not found: {tenants}")
        return 0
    moved = 0
    indexed = 0
    for tenant in sorted(tenants.iterdir()):
        if not tenant.is_dir():
            continue
        moved += archive_terminal_journals(
            tenant, keep_recent=args.keep_recent, recent_sec=args.recent_sec)
        indexed += len(build_history_index(tenant))
    print(f"archived {moved} terminal journals; indexed {indexed} performance buckets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
