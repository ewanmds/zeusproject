#!/usr/bin/env python3
"""Read-only performance history API for the workspace.

The live workspace process owns the workers and must not be restarted while a
position is open. This small sidecar validates the same wallet cookie and
serves the pre-aggregated history index, so the Performance page can show
7/30/90-day data without touching live trading.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("ZEUS_WORKSPACE_ONLY", "1")

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
import uvicorn  # noqa: E402

from zeus.config import load_dotenv  # noqa: E402
from zeus.journal_archive import HISTORY_FILE, build_history_index, load_history  # noqa: E402
from zeus.workspace.storage import Store  # noqa: E402

load_dotenv(ROOT / ".env.workspace")

STATE = Path(os.getenv("ZEUS_WORKSPACE_STATE", ROOT / ".zeus-workspace"))
DATABASE_URL = os.getenv("ZEUS_WORKSPACE_DATABASE_URL") or (
    "sqlite:///" + str((STATE / "workspace.db").resolve()).replace("\\", "/")
)
STORE = Store(DATABASE_URL, os.environ["ZEUS_WORKSPACE_KEY"])
COOKIE = "zeus_workspace"

app = FastAPI(title="Zeus performance history", docs_url=None, redoc_url=None)


def tenant_root(wallet: str) -> Path:
    return STATE / "tenants" / wallet[2:]


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/v2/history")
def history(request: Request, days: int = 90):
    if not 1 <= days <= 365:
        raise HTTPException(422, "History window must be between 1 and 365 days")
    token = request.cookies.get(COOKIE, "")
    who = STORE.identity(token)
    if not who:
        raise HTTPException(401, "Connect your wallet to continue")
    root = tenant_root(who["wallet"])
    if not (root / HISTORY_FILE).exists():
        build_history_index(root)
    return {"sessions": load_history(root, days)}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("ZEUS_HISTORY_PORT", "8082")))
