# Zeus

Hyperliquid market-making dashboard with two strategies and a HIP-4 Outcome bot.

## Wallet workspace

The new multiuser workspace runs independently on **http://127.0.0.1:8081**.
On Windows, double-click [START-WORKSPACE.bat](START-WORKSPACE.bat).

```sh
pip install -r requirements.txt
npm ci --prefix frontend/workspace
npm run build --prefix frontend/workspace
python -m zeus.workspace
```

Each wallet signs its own login message and approves its own Hyperliquid agent.
The four views cover launch, sessions, performance and account authorization.
No trading starts merely by opening the workspace. Installed EVM wallets work
directly; mobile WalletConnect requires `ZEUS_WALLETCONNECT_PROJECT_ID`.
See [workspace operation](docs/WORKSPACE.md) for account isolation, production
configuration, tests and migration. The private dashboard below remains on 8080.

To replace the public EC2 site, use [the workspace deployment guide](deploy/WORKSPACE.md).
It prepares production storage and switches the existing Caddy site to the new service.

## Run

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp deploy/zeus-bot.service /etc/systemd/system/   # optional: systemd deploy
python bot_server.py                              # serves API + frontend on :8080
```

The dashboard is static ([frontend/](frontend/)) and served by the FastAPI app.
Rebuild the deployable copy with `node frontend/build.mjs` (writes `frontend/dist/`).
`config.js` in a build supplies `apiBase`, `apiToken` and an optional `wsUrl`;
locally the page falls back to the current origin and asks for the access code.

## Outcome Auto experiments

The per-tenant operator setting is `outcome-policy.json` in the tenant state directory.
It contains one `mode` field. Missing or invalid settings use `legacy`.

| Mode | New Auto legs |
| --- | --- |
| `legacy` | Current selector, quoting, and sizing |
| `shadow` | Current execution with experimental decisions recorded in capture |
| `adaptive` | Experimental selector, rotation, queue retention, and sizing at the touch |

Set `ZEUS_OUTCOME_CAPTURE` on the workspace service to collect its public market data
and attributed execution telemetry. Use a dedicated directory per pilot. Captures
are compressed in 10-minute segments with a 72-hour retention window and a 250 MiB
rolling budget for closed segments. Changing policy applies to new Auto legs and
keeps an ongoing exit on its original safety path.

```powershell
python -m zeus.outcome_experiment capture output/outcome-capture --hours 49 --side no --nominal 50
python -m zeus.outcome_experiment replay output/outcome-capture --nominal 50 --funds 120 --cap 120
python -m zeus.outcome_experiment report output/outcome-pilot
python -m zeus.outcome_experiment promotion output/outcome-pilot
```

The standalone capture uses public data and requires no trading credentials. Replay
compares conservative maker scenarios, including the inside-spread tick. It marks
the sample insufficient until it covers 48 hours and 120 eligible windows. The live
promotion report evaluates attributed fills from complete, single-group windows.
The report leaves the tenant setting untouched. Authorize the live pilot separately
before enabling adaptive execution.

## Layout

- [zeus/server.py](zeus/server.py) — legacy private-dashboard API and shared
  compatibility exports. The multiuser workspace must not instantiate its global
  manager; see [docs/PROJECT_STRUCTURE.md](docs/PROJECT_STRUCTURE.md).
- [zeus/config.py](zeus/config.py) — side-effect-free `.env` loader and project paths.
- [zeus/workspace/](zeus/workspace/) — tenant-isolated multiuser API and managers.
- [zeus/dashboard.py](zeus/dashboard.py) — snapshot projection, localization and the
  shared read broker (one collection and one JSON encoding per revision).
- [zeus/outcome_flow.py](zeus/outcome_flow.py) — public Outcome flow scanner and
  L2 book subscriptions.
- [zeus/outcome_rotation.py](zeus/outcome_rotation.py) — Auto Outcome drain, flat
  rotation and replacement lifecycle.
- [zeus/outcome_supervisor.py](zeus/outcome_supervisor.py) — per-market Outcome
  process supervisor, recovery and durable snapshots.
- [zeus/bots/order_book.py](zeus/bots/order_book.py) — BBO/MID market maker.
- [zeus/bots/worldcup.py](zeus/bots/worldcup.py) — HIP-4 Outcome execution worker.
- [zeus/safety.py](zeus/safety.py) — atomic journals, signing and submission guards.
- [.zeus-state/](.zeus-state/) — live session journals. Never edit or delete these:
  they are the durable record used to verify stops. `SAFETY_AUDIT.md` documents the
  risk model; read it before changing execution paths.
- [deploy/](deploy/) — systemd unit and Caddy config.
