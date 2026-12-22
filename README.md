# Irish Rail Timetable JSON API (v0.2.0)

A local, cached, rate-limited, normalised JSON API combining:
1. **Irish Rail Realtime XML** (`https://api.irishrail.ie/realtime/realtime.asmx`) — live 5–90 min departures, running trains, and stop movements.
2. **NTA GTFS Static** (`https://www.transportforireland.ie/transitData/Data/GTFS_Irish_Rail.zip`, **CC BY 4.0 — National Transport Authority**) — indexed local SQLite full-day & future-date scheduled timetables with `ETag`/`Last-Modified` conditional refresh.
3. **NTA GTFS-Realtime v2** (`https://api.nationaltransport.ie/gtfsr/v2`, **CC BY 4.0 — National Transport Authority**) — optional Trip Updates & Vehicle Positions wired via `NTA_GTFS_R_API_KEY`, with graceful degradation when the key is unset.

## Try it live

The API and its web front end are hosted on Render's free tier:

- **Live Web Front End (GUI):** https://irish-rail-api.onrender.com
- **Interactive API Docs (Swagger UI):** https://irish-rail-api.onrender.com/docs
- **Health Endpoint:** https://irish-rail-api.onrender.com/health

Open these in a browser to test the JSON output:

- Journeys from Dublin Connolly to Bray: https://irish-rail-api.onrender.com/journeys?from=CNLLY&to=BRAY
- Next trains from Dublin Heuston: https://irish-rail-api.onrender.com/next-train?from=Heuston
- All stations: https://irish-rail-api.onrender.com/stations

Or with `curl`:

```bash
curl -s "https://irish-rail-api.onrender.com/health"
curl -s "https://irish-rail-api.onrender.com/journeys?from=CNLLY&to=BRAY"
curl -s "https://irish-rail-api.onrender.com/next-train?from=Heuston&limit=3"
curl -s "https://irish-rail-api.onrender.com/stations/HSTON/departures?mins=60"
```

> **Note:** The free Render instance sleeps after 15 minutes of inactivity, so the first request after idle takes about 30–50 seconds to wake up. Requests after that are fast.

## Quickstart

```bash
cd irish-rail-api

# 1. Refresh / index NTA GTFS Static into data/gtfs_irish_rail.sqlite (polite ETag/304 cache)
./venv/bin/python scripts/refresh_gtfs_static.py

# 2. Run the local API server (binds to localhost only; unhosted by default)
./venv/bin/uvicorn irish_rail_api.app:app --host 127.0.0.1 --port 8765

# Swagger UI:   http://127.0.0.1:8765/docs
# OpenAPI JSON: http://127.0.0.1:8765/openapi.json (exported to ./openapi.json)
```

### Tests & Scripts

```bash
# Dev/test deps are split out of production requirements
./venv/bin/pip install -r requirements-dev.txt

# Offline unit & fixture test suite
./venv/bin/pytest -v

# Re-export openapi.json after schema changes
./venv/bin/python scripts/export_openapi.py

# Polite live smoke check (against a running local server)
BASE_URL=http://127.0.0.1:8765 ./venv/bin/python scripts/smoke_live.py
```

## Endpoints

| Method & Path | Source | Key Query Params | Cache TTL |
|---|---|---|---|
| `GET /health` | System | — (shows XML circuit breaker, GTFS static status, GTFS-R v2 status) | None |
| `GET /stations` | Irish Rail XML | `type` (`A\|M\|S\|D`), `q` (name/alias/code substring) | 24h |
| `GET /stations/{code}` | Irish Rail XML | — (case-insensitive, 404 if unknown) | 24h |
| `GET /stations/{code}/departures` | Irish Rail XML | `mins` (5–90), `direction`, `destination`, `train_type` | 30s |
| `GET /stations/{code}/schedule` | NTA GTFS Static | `date` (ISO `YYYY-MM-DD`), `from_time`, `to_time`, `destination`, `limit` (1–500) | 24h (ETag/304) |
| `GET /trains` | Irish Rail XML | `type` (`A\|M\|S\|D`), `status` (`R\|N\|T`) | 30s |
| `GET /trains/{train_id}` | Irish Rail XML | `date` (ISO `YYYY-MM-DD`, default today in `Europe/Dublin`) | 45s |
| `GET /next-train` | XML + GTFS Static | `from`, `to`, `date` (future dates use GTFS static), `include_schedule`, `mins`, `limit` | 30s / 24h |
| `GET /gtfs-r/trip-updates` | NTA GTFS-R v2 | `trip_id`, `route_id`, `stop_id`, `irish_rail_only` (default `true`) | 30s |
| `GET /gtfs-r/vehicles` | NTA GTFS-R v2 | `trip_id`, `route_id`, `irish_rail_only` (default `true`) | 30s |

### Graceful Degradation (When `NTA_GTFS_R_API_KEY` Is Unset)

- `/health` stays `status: "ok"` and reports `gtfs_realtime: { configured: false, status: "disabled_no_api_key" }`.
- All Irish Rail XML endpoints and NTA GTFS Static schedule endpoints continue working 100% normally.
- `/gtfs-r/trip-updates` and `/gtfs-r/vehicles` return HTTP `503 Service Unavailable` with a structured JSON message referencing `NTA_GTFS_R_API_KEY` and `https://developer.nationaltransport.ie/`.

### Example Queries

```bash
# Next trains leaving Dublin Connolly right now
curl -s "http://127.0.0.1:8765/next-train?from=Connolly&limit=3"

# Full-day schedule for Dublin Heuston tomorrow morning
curl -s "http://127.0.0.1:8765/stations/HSTON/schedule?date=2026-12-22&from_time=07:00&to_time=10:00"

# Future-date /next-train (automatically uses NTA GTFS Static)
curl -s "http://127.0.0.1:8765/next-train?from=CNLLY&to=Howth&date=2026-12-22&limit=5"

# NTA GTFS-R v2 Irish Rail trip updates (once NTA_GTFS_R_API_KEY is set)
curl -s "http://127.0.0.1:8765/gtfs-r/trip-updates?irish_rail_only=true"
```

## 2-Minute NTA GTFS-R v2 API Key Setup

1. Visit **https://developer.nationaltransport.ie/** and click **Sign up** (or **Sign in**).
2. Confirm your email and sign in to the NTA Developer Portal.
3. Open **Products** -> select the free **GTFS-R** (v2) product -> click **Subscribe** (instant approval under NTA's fair usage policy).
4. Open your **Profile** (top right) -> under **Subscriptions**, click **Show** next to **Primary key** and copy it.
5. Save the key as **`NTA_GTFS_R_API_KEY`** in Vault / your shell environment before starting the server. The client sends it via the verified `x-api-key` header to `https://api.nationaltransport.ie/gtfsr/v2/TripUpdates?format=json` and `/Vehicles?format=json`.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `IRISH_RAIL_BASE_URL` | `https://api.irishrail.ie/realtime/realtime.asmx` | Irish Rail XML base URL |
| `IRISH_RAIL_USER_AGENT` | `irish-rail-api/0.2.0 (...)` | Polite identifying User-Agent |
| `IRISH_RAIL_TIMEOUT_SECONDS` | `12.0` | Upstream HTTP request timeout |
| `IRISH_RAIL_TTL_STATIONS` | `86400` | Stations cache TTL (s) |
| `IRISH_RAIL_TTL_DEPARTURES` | `30` | Departures cache TTL (s) |
| `IRISH_RAIL_TTL_TRAINS` | `30` | Current trains cache TTL (s) |
| `IRISH_RAIL_TTL_MOVEMENTS` | `45` | Train movements cache TTL (s) |
| `IRISH_RAIL_TTL_GTFS_R` | `30` | NTA GTFS-R v2 cache TTL (s) |
| `IRISH_RAIL_MAX_STALE_SECONDS` | `600` | Max stale window on upstream error (s) |
| `IRISH_RAIL_MIN_INTERVAL_SECONDS` | `0.25` | Minimum gap between upstream calls (s) |
| `IRISH_RAIL_MAX_RETRIES` | `3` | Retries on 429/5xx/network errors |
| `IRISH_RAIL_CB_FAILURE_THRESHOLD` | `5` | Consecutive failures to open circuit breaker |
| `IRISH_RAIL_CB_RECOVERY_SECONDS` | `30.0` | Cooldown before half-open probe (s) |
| `IRISH_RAIL_GTFS_STATIC_URL` | `https://www.transportforireland.ie/transitData/Data/GTFS_Irish_Rail.zip` | NTA GTFS Static zip URL |
| `IRISH_RAIL_GTFS_DB_PATH` | `data/gtfs_irish_rail.sqlite` (relative to working dir) | Indexed local SQLite DB path |
| `IRISH_RAIL_GTFS_MIN_REFRESH_SECONDS` | `86400` | Min interval between static zip checks (s) |
| `IRISH_RAIL_NTA_GTFS_R_BASE_URL` | `https://api.nationaltransport.ie/gtfsr/v2` | NTA GTFS-R v2 base URL |
| `NTA_GTFS_R_API_KEY` | *(unset)* | Free NTA developer portal key (`x-api-key`) |

## Deploy: Azure App Service Always Free (F1, Linux, Python)

The repo can be deployed as-is to Azure App Service Linux on the **F1 (Free, €0/mo)** plan.

```bash
az group create -n rg-irish-rail-api -l northeurope
az appservice plan create -g rg-irish-rail-api -n asp-irish-rail-api-f1 --is-linux --sku F1 -l northeurope
az webapp create -g rg-irish-rail-api -p asp-irish-rail-api-f1 -n <unique-app-name> --runtime "PYTHON:3.12"
az webapp config appsettings set -g rg-irish-rail-api -n <unique-app-name> --settings SCM_DO_BUILD_DURING_DEPLOYMENT=true
az webapp config set -g rg-irish-rail-api -n <unique-app-name> --startup-file "bash startup.sh"
az webapp deployment source config -g rg-irish-rail-api -n <unique-app-name> --repo-url https://github.com/LeighdePaor/irish-rail-api --branch main --manual-integration
```

- **Startup command:** `bash startup.sh` -> `gunicorn -w 1 -k uvicorn.workers.UvicornWorker --bind=0.0.0.0:${PORT:-8000} --timeout 120 asgi:app` (single worker keeps RAM low and the in-memory cache coherent).
- **Persistent GTFS cache:** when `WEBSITE_SITE_NAME` is set (App Service), the SQLite DB defaults to `/home/data/gtfs_irish_rail.sqlite` (persistent `/home` storage). If missing on first start, it is seeded once in the background (`IRISH_RAIL_GTFS_AUTO_SEED`, default `true` on Azure, `false` locally) without blocking startup or `/health`.
- **GTFS-R v2:** add `NTA_GTFS_R_API_KEY` as an App Setting (never commit it). Without it, `/gtfs-r/*` returns 503 and everything else works.
- F1 has no Always On, so the first request after idle has a cold start of several seconds.

## Deploy: Docker & Azure Container Apps (Consumption, Scale-to-Zero)

Build and run locally with Docker (single worker, non-root user, port `8000`):

```bash
docker build --platform linux/amd64 -t ghcr.io/leighdepaor/irish-rail-api:latest .
docker run --rm -p 8000:8000 ghcr.io/leighdepaor/irish-rail-api:latest
```

Push a **public** image to GHCR (free for public images; avoids creating a paid ACR) and deploy to Azure Container Apps Consumption (`min-replicas 0`, `0.25 vCPU`, `0.5Gi`, within the €0 monthly free grant):

```bash
# 1. Push public image to GHCR (requires a token with write:packages)
docker push ghcr.io/leighdepaor/irish-rail-api:latest

# 2. Deploy to Azure Container Apps (Consumption, scale-to-zero, no Log Analytics or ACR)
az provider register --namespace Microsoft.App --wait
az group create -n rg-irish-rail-api-aca -l northeurope
az containerapp env create \
  -n cae-irish-rail-api \
  -g rg-irish-rail-api-aca \
  -l northeurope \
  --logs-destination none
az containerapp create \
  -n irish-rail-api \
  -g rg-irish-rail-api-aca \
  --environment cae-irish-rail-api \
  --image ghcr.io/leighdepaor/irish-rail-api:latest \
  --target-port 8000 \
  --ingress external \
  --min-replicas 0 \
  --max-replicas 1 \
  --cpu 0.25 \
  --memory 0.5Gi \
  --env-vars IRISH_RAIL_GTFS_AUTO_SEED=true IRISH_RAIL_GTFS_DB_PATH=/tmp/gtfs_irish_rail.sqlite
```

- Add `NTA_GTFS_R_API_KEY` later as a Container Apps secret/env var if desired.
- With `min-replicas 0`, idle containers scale to zero; the first request after idle triggers a short cold start and seeds `/tmp/gtfs_irish_rail.sqlite` in the background without blocking `/health`.

## Deploy: Render Free Web Service (Frankfurt, EU, €0/mo)

The repo includes a `render.yaml` Blueprint (Free plan, `frankfurt`, Python `3.13.5`). The build pre-seeds the NTA GTFS Static SQLite DB (`data/gtfs_irish_rail.sqlite`), so schedules work straight after each cold start.

1. Open https://dashboard.render.com/blueprints and click **New Blueprint Instance**.
2. Connect GitHub and pick `LeighdePaor/irish-rail-api` (branch `main`).
3. Click **Apply**. The live instance runs at `https://irish-rail-api.onrender.com`; your own Blueprint instance gets the `.onrender.com` URL Render assigns.

- **Free plan:** sleeps after 15 min idle; the first request after that takes about 30–50 seconds to wake (see [Try it live](#try-it-live)).
- **Refresh timetables:** run **Manual Deploy** (or call a Render Deploy Hook) to rebuild and re-seed GTFS when NTA publishes a new feed.
- **Optional GTFS-R:** add `NTA_GTFS_R_API_KEY` later under the service's **Environment** tab. Without it, `/gtfs-r/*` returns 503 and everything else works. An empty value is treated as unset.

## Attribution & Licences

- **Irish Rail Realtime XML:** Provided as-is by Iarnród Éireann (`https://api.irishrail.ie/realtime/`).
- **NTA GTFS Static & GTFS-Realtime v2:** Licensed under **Creative Commons Attribution 4.0 (CC BY 4.0)**, attributed to the **National Transport Authority** (`https://www.transportforireland.ie/transitData/PT_Data.html`, `https://data.gov.ie/dataset/nta-gtfs`).
