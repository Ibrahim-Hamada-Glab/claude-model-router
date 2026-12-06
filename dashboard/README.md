# Model router dashboard

Usage insights for the `model-router` plugin: an ASP.NET Core API (`backend/`) that reads the router's
`scores.jsonl` and `routing.json`, and an Angular app (`frontend/`) served by nginx, which proxies `/api` to the API.

## Run with Docker

```powershell
docker compose up -d --build
```

Open http://localhost:8085. The router data folder (`%USERPROFILE%\.claude\plugins\data\model-router`) is mounted
read-only. Override with `ROUTER_DATA` (folder) and `DASHBOARD_PORT` environment variables.

## Run locally

```powershell
dotnet run --project backend
```

```powershell
cd frontend; npx ng serve
```

`ng serve` proxies `/api` to http://localhost:5080 (see `proxy.conf.json`).

## Tabs

- **Overview**: tasks, pass and first-pass rate, Claude tokens saved (estimate), quota fallback and escalation rates, results per repo.
- **Models**: score, first-pass rate, bugs per 100 lines, scope drift, time, tokens and lead time per size/model; heatmaps by work type and tag; exploration results.
- **Reviews**: first-pass reviewer precision (share of findings the verifier confirmed).
- **Planning**: planned size vs actual files/lines/fix rounds.
- **Trends**: weekly average score per model.

Records written before plugin 0.5.0 lack repo, reviewer and timing fields; those cells show `-`.
