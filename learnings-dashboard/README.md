# Learnings dashboard

Shows the per-repo learnings that `plugins/model-router/scripts/learn.py` records in each repo's
`.learnings/learnings.jsonl`: records by type and outcome, failure rates, recall vs use, prune candidates.

```powershell
$env:LEARNINGS_ROOT = "D:\Projects"   # the folder that holds your repos
docker compose up -d --build
```

Open http://localhost:8086 (override with `LEARNINGS_DASHBOARD_PORT`). The repos folder is mounted read-only.

Local development: set `Learnings:Root` in `api/appsettings.Development.json` (or the `Learnings__Root` environment
variable), run the API with `dotnet run --project api`, and the web app with `npm start` in `web` (proxied to the API).
