# claude-model-router

A Claude Code plugin that load-balances coding work between **Claude** and **Gemini**.
Claude plans; the router sends each approved plan to the cheapest model likely to do it well; an
**independent, cross-model review** checks the result against the plan; every outcome is scored so routing
improves over time. A dashboard app shows where your quota goes and which model is good at what.

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Install](#install)
- [Usage](#usage)
- [Routing rules](#routing-rules)
- [Review and scoring](#review-and-scoring)
- [Configuration](#configuration)
- [Dashboard](#dashboard)
- [Repository layout](#repository-layout)
- [Limitations](#limitations)

## How it works

```
 you: "plan it: <task>"        Claude writes .plans/<task>.md with an Effort block (size, risk, work, tags)
 you: "approved"           ->  pipeline starts in the background
                               0. doctor    claude signed in and usable, base ref, free worktree (agy issues only warn)
                               1. route     pick model by size + risk, past scores, quota left
                               2. worktree  ../<repo>-<task> on branch ai/<task>, plan + confirmed learnings + matching memory decisions copied in
                               3. implement routed model runs headless (agy or claude) and commits;
                                            sign-in/quota/permission failures are not scored: retry on the fallback
                               4. review    build gate -> test gate -> scope check -> reviewer from the OTHER model family -> verifier
                               5. score     result, fix rounds, confirmed bugs, time, tokens -> scores.jsonl
                               6. fix       on FAIL: up to 2 rounds (same model, then one size up), each re-reviewed
 you: optionally "pr <task>" for a draft PR, or merge the branch (manual "fix" / "escalate" only after the 2 automatic rounds)
```

| Piece | What it does |
|---|---|
| `route.py` | Picks the implementer, writes a `## Routing` section into the plan, records scores, prints stats, writes a quick HTML report, runs `doctor` pre-flight checks |
| `learner.py` | Pure-stdlib contextual LinUCB learner (size, work, tags, repo, file count, time decay) for uncertainty-driven routing |
| `review.py` | Build gate, test gate, free scope check, independent first-pass review, verifier pass, automatic scoring |
| `tips.py` | Distills confirmed review findings into per-model, per-repo tips (`tips.jsonl`) added to later plans |
| `pipeline.py` | Hands-off run: route, worktree, headless implementer, review, score, learning record |
| `container.py` | Runs headless `agy` inside an isolated Docker container when host `agy --mode auto` is auto-denied; host commits edits |
| `pr.py` | Pushes a pipeline branch and opens a draft GitHub PR (plan goal, review report, commit review) via `gh` |
| `route-task` skill | Tells Claude when and how to run the scripts (`run`, `route`, `review`, `router stats`) |
| `dashboard/` | .NET 10 API + Angular 22 app (Docker) with usage insights |

## Requirements

- [Claude Code](https://claude.com/claude-code) (`claude` on PATH, signed in)
- [Antigravity CLI](https://antigravity.google) (`agy` on PATH, signed in) for Gemini and agy-hosted Claude models
- Python 3.10+ and git
- Optional: Docker (dashboard), .NET 10 SDK and Node 24 (dashboard development)

Plans come from the bundled `handoff-plan` skill (Goal, Base, Files, Reuse, Steps, Decisions, Effort, Done checklist):
ask Claude to "plan it" and approve the plan to start the pipeline. Any plan file with a `## Effort` block and a Done checklist works. Add `- Build: <command>` to the Effort block so the
build gate knows what to run (otherwise the first backticked build command in the plan is used).

## Install

```powershell
git clone https://github.com/Ibrahim-Hamada-Glab/claude-model-router.git
claude plugin marketplace add ./claude-model-router
claude plugin install model-router@softec-local
```

Restart Claude Code. Both skills, `handoff-plan` and `route-task`, come with the plugin; nothing else needs creating.
On first run the router copies `routing.json` to
`~/.claude/plugins/data/model-router/`, where your config and scores live (outside the plugin cache, so updates
keep them).

To update after pulling changes:

```powershell
claude plugin marketplace update softec-local
claude plugin update model-router@softec-local
```

## Usage

In a Claude Code session inside a git repo:

| Say | Result |
|---|---|
| `plan it: <task>` | Claude writes `.plans/<task>.md` and stops for approval |
| `approved` / `run <task>` | Full pipeline in the background; you get PASS/FAIL and the branch name |
| `quick <task text>` | One-line task: writes `.plans/quick-<slug>.md` and runs the full pipeline (size S/M only) |
| `pr <task>` | Push the branch and open a draft PR (GitHub only, needs `gh auth login`) |
| `land <task>` | Commit leftover tests, merge the target in, run tests, bump the plugin version, fast-forward the target, remove the worktree and update the installed plugin (nothing is pushed) |
| `route <task>` | Only picks the model and prints the interactive command for you to run |
| `review <task>` | Independent review of the current branch against the plan |
| `fix them` / `escalate` | Another fix round, or re-route one size up |
| `router stats` | Scores, time, tokens, planner calibration and estimated Claude tokens saved in the terminal |
| `router dashboard` | Quick local HTML report (includes Claude savings & dial) |
| `route.py wait TASK [--repo PATH]` | Blocks until a pipeline run started from now on ends and prints its verdict; no tokens used while waiting (route-task starts it in the background so Claude reports back) |
| `router dial [mode]` | Show or persist the quality/cost dial (`quality`, `balanced`, `save`, or `0.0`-`1.0`) |

`<task>` is the plan's file name without `.md` (e.g. `.plans/trips-excel-export.md` -> `run trips-excel-export`).
Reports land next to the plan as `<task>.review.md`.

Scripts can also be run directly:

```powershell
python plugins/model-router/scripts/pipeline.py .plans/<task>.md --base main [--dial MODE] [--dry-run]
python plugins/model-router/scripts/pr.py .plans/<task>.md --base main [--dry-run]
python plugins/model-router/scripts/quick.py "<task>" [--size M] [--done "..."] [--dry-run]
python plugins/model-router/scripts/route.py route .plans/<task>.md [--dial MODE]
python plugins/model-router/scripts/route.py dial [quality|balanced|save|0.0..1.0]
python plugins/model-router/scripts/review.py .plans/<task>.md --base main --round 0
python plugins/model-router/scripts/route.py stats
python plugins/model-router/scripts/route.py commands --repo . [--set-build CMD] [--set-test CMD] (an empty CMD clears it)
python plugins/model-router/scripts/route.py doctor --repo . --base main --task <task>
python plugins/model-router/scripts/route.py container build
python plugins/model-router/scripts/route.py agy-login
```

### Gemini in a container

On hosts where `agy`'s native sandbox is unavailable (such as Windows 10), headless `agy --mode auto` auto-denies shell commands. The pipeline tries host `agy --mode auto` first once; on permission denial it remembers that for the current OS build + `agy` version (unless `agy`'s log shows its safety check was only temporarily unavailable, e.g. HTTP 503; then only this run moves) and runs `agy` (first run and fix rounds) inside a Docker container with `--dangerously-skip-permissions`, `--cap-drop ALL` and `no-new-privileges`.

One-time setup:

1. Start Docker Desktop.
2. Build the image: `python plugins/model-router/scripts/route.py container build`
3. Print the interactive sign-in command and run it once in your own terminal: `python plugins/model-router/scripts/route.py agy-login`

Only the task's worktree (`/work`) and the dedicated `model-router-agy-auth` volume (`/home/agent/.gemini`) are mounted — never your host home directory, `~/.ssh`, the Docker socket or the main repo's `.git`. The container has no git access; after `agy` finishes editing, building and testing, the host pipeline commits its changes.

## Routing rules

1. **Size**: the plan's Effort size (S, M, L, XL). `Risk: high` bumps it one size.
2. **Quota**: a size's models are its `routes` plus `candidates` whose `agy usage` pool has at least 25% left
   (Claude Code has no pool). A target marked `"standIn": true` is an `agy` model from the other pool: it is offered
   only when none of the size's own pooled routes (not candidates) has quota, so a low pool switches agy family instead of leaving
   agy. With none left, the last route is the fallback.
3. **Contextual LinUCB learner** (default, `learner.enabled: true`): fits a time-decayed (60-day half-life),
   ridge-regularized linear model per implementer over historical non-forced scores using **size, work type, tag
   overlap, repo match, and file count**. Picks the model with the highest utility (`ucb - cost_weight * cost` where
   `ucb = mean + alpha * std`, config order breaks ties), exploring uncertain or unscored models naturally and retiring
   poor performers once uncertainty shrinks. If all available models at a size have at least `minSamples` (3) scores and
   the best raw predicted mean is below `escalateBelow` (0.6), the task moves up one size (unscored models at that size
   are tried first).
4. **Legacy fixed rules** (`learner.enabled: false`): every 5th task of a size explores an available model with fewer
   than 3 scores; otherwise the highest utility (`avg - cost_weight * cost` on the most specific match with >=3 samples:
   size + work + tag, then size + work, then size) wins, trying an unscored model or escalating one size up when raw `avg`
   is below 0.6.
5. **Quality / cost dial** (`dial` config, `route.py dial [MODE]`, or `--dial MODE` on `route.py route` / `pipeline.py`):
   sets `cost_weight` via presets (`quality` = `0.0`, `balanced` = `0.25` default, `save` = `0.5`) or a float in `[0.0, 1.0]`.
   Each target's effective cost combines its configured `cost` (or `defaultCostByCli`) with a pool-scarcity penalty
   (`(100 - remainingPct) / 100 * quotaWeight`) so nearly depleted pools are spared while escalation decisions remain
   purely quality-driven.
6. **Forced**: `--target <cli>:<model>` on `route.py route` or `pipeline.py` skips the rules above. The run is scored
   with route kind `forced`: it shows in stats but never picks or skips a model, and the pipeline does not fall back.

Default routes:

| Size | First choice | Stand-in when its pool is low | Fallback |
|---|---|---|---|
| S, M | `agy` gemini-4-carbon-medium | `agy` claude-sonnet-5-5-medium | `claude` claude-sonnet-5-5 |
| L | `agy` gemini-4-carbon-high | `agy` claude-sonnet-5-5-high | `claude` claude-sonnet-5-5 |
| XL | `agy` gemini-4-neon-high | `agy` claude-opus-5-5-high | `claude` claude-opus-5-5 |

## Review and scoring

- **Lean headless sessions**: reviewers and the tips call get only `Read,Grep,Glob` with no MCP servers or skills
  (`--tools`, `--strict-mcp-config`, `--disable-slash-commands`); the Claude implementer keeps its default tools but
  loads no MCP servers or skills. This cuts about 35k re-sent tokens per turn. A plan whose Effort block has
  `- Needs: mcp` runs its Claude implementer with MCP servers and skills.
- **Build gate** (free): the plan's build command runs first. A failed build is a fix round (`BUILD_FAIL`) and no
  review tokens are spent.
- **Test gate** (free): after the build passes, the plan's `- Test:` command (else the repo's remembered one) runs the
  full suite. A failure is a fix round (`TEST_FAIL`) and no review tokens are spent.
- **Baseline check** (free): when the build or test gate fails, the same command runs on the merge-base commit. For
  tests, the failing test names of both runs are compared (xUnit, vstest, pytest, Jest): when every failing test also
  fails on the base, the gate passes and the review runs; a test failing only with the change keeps the fix round.
  When names cannot be read, a base that fails with the same last lines of output gives `BASELINE_FAIL`: not scored,
  no fix round; fix the base, then re-run the review. A base that fails differently, or that may lack ignored setup
  (`node_modules`, a venv, `.env` files), keeps the normal fix round. A fix round that makes no commit after a build
  or test gate failure checks the gates again instead of stopping.
- **Scope check** (free): files changed outside the plan's Files list are flagged.
- **First pass**: a fresh headless reviewer with no conversation context, from the other model family than the
  implementer (Gemini in read-only `agy --mode plan` for Claude-written code, Claude Opus for Gemini-written code).
  It checks the Done checklist, missing work, scope drift, ignored reuse and defects, with read-only access to the
  repo and its sibling repos.
- **Verifier**: a headless Claude tries to disprove each finding against the real code; only confirmed findings count.
- **Reviewer models per size**: `reviewers.claude.firstPassBySize` / `verifierBySize` pick the Claude model by routed
  size (default: Sonnet first pass for S/M, Sonnet verifier for S, Opus otherwise).
- **Review diff**: files matching `reviewDiffExclude` (lock files, designer/snapshot/minified files) are left out of the
  reviewer's diff and listed in the scope note; scope checks and diff size still count them. If nothing else changed,
  the full diff is used.
- **Review tokens**: the Claude tokens a review spends are recorded as `review_tokens`; `route.py stats` and the
  dashboard show "Claude review tokens" and "Net saved" (estimated saved tokens minus review tokens).
- **Tips**: confirmed findings are distilled (Haiku) into 1-3 general one-line tips that later runs of that model in
  that repo receive at the end of their plan.
- **Bug-fix round**: a PASS with confirmed High/Medium bugs gets one automatic fix round by the same model, then a full re-review that is not scored again (the first PASS is the score).
- **Score** = `1 - 0.25 x fix rounds - 0.1 x confirmed bugs` (fail = 0), recorded on PASS or after the last fix round.
- **Not scored**: setup failures (sign-in expired, quota, permission denials, CLI missing). The pipeline resets the
  worktree and retries once on the fallback target, so a broken environment never lowers a model's score.

## Configuration

`~/.claude/plugins/data/model-router/repos.json` remembers each repo's build and test commands (detected from project files, saved once a build passes the review gate); plans without a `- Build:` line and quick tasks use them. Show or set them with `route.py commands`.

`~/.claude/plugins/data/model-router/routing.json` overrides the plugin defaults key by key:

| Key | Meaning |
|---|---|
| `routes.<size>` | Targets `{cli, model, pool?, cost?, standIn?}`; highest utility wins, config order breaks ties; `standIn` targets only when the size's own pools are low |
| `candidates.<size>` | Extra models to explore and then compete on utility |
| `dial` | Quality-vs-cost dial (`mode`: `"balanced"`, `presets`: `quality`/`balanced`/`save`, `quotaWeight`, `defaultCostByCli`) |
| `headless` / `clis` | Command templates for pipeline runs / interactive runs |
| `notify` | A Windows toast appears when a pipeline run ends; disable with `"notify": {"enabled": false}` |
| `container` | Isolated Docker runtime for `agy` (`enabled`, `image`, `authVolume`, `agyInstall`, `cpus`, `memory`) |
| `reviewers` | First-pass reviewer models (`claude` with `firstPassBySize` / `verifierBySize`, `agy`) |
| `reviewDiffExclude` | Git pathspec globs left out of the reviewer's diff (lock/generated files) |
| `quota.minRemainingPct` | Quota threshold for agy pools (default 25) |
| `learner` | Contextual LinUCB learner (`enabled`, `alpha`, `ridge`, `prior`, `minScores`: scores needed before it runs, default 30); set `"enabled": false` for legacy fixed rules |
| `scoring` | `minSamples`, `escalateBelow`, penalties, `halfLifeDays`, `exploreEvery` and `exploreLowRisk` (legacy mode: explore every Nth task, and every low-risk task of these sizes, with the least-tried model) |
| `sizeCheck` | `enabled`, `maxSize`: route a plan up when it lists more files than its Size allows (default on, capped at L) |
| `sizeFileLimits` | Files per size, used by the size check and planner calibration |
| `pipeline` | Branch prefix, timeout, implementer and fix-round prompts |

## Dashboard

```powershell
cd dashboard
docker compose up -d --build
```

Open http://localhost:8085. The router data folder is mounted read-only (override with `ROUTER_DATA` and
`DASHBOARD_PORT`). Tabs:

- **Overview**: tasks, pass and first-pass rate, estimated Claude tokens saved, quota fallback and escalation rates, results per repo
- **Models**: score, bugs per 100 lines, scope drift, time, tokens, lead time; heatmaps by work type and tag; exploration results
- **Reviews**: first-pass reviewer precision (share of findings the verifier confirmed)
- **Planning**: planned vs actual size
- **Trends**: weekly score per model

See [dashboard/README.md](dashboard/README.md) for local development.

### Learnings dashboard

The pipeline records one learning per run with the bundled `scripts/learn.py` (in each repo's `.learnings/`, kept out
of git). Recall ranks records by tag overlap with the task, then by confidence; it marks a record
`[possibly stale]` (and ranks it lower) when a file in its `files` list has a commit after it was written, shows its
optional `why`, and ends with one line listing the ids of records it did not show. To browse them across repos:

```powershell
cd learnings-dashboard
$env:LEARNINGS_ROOT = "D:\Projects"   # the folder that holds your repos
docker compose up -d --build
```

Open http://localhost:8086. See [learnings-dashboard/README.md](learnings-dashboard/README.md).

## Repository layout

```
.claude-plugin/marketplace.json      local marketplace (softec-local)
plugins/model-router/
  .claude-plugin/plugin.json
  routing.json                       default config
  scripts/route.py | learner.py | review.py | pipeline.py | pr.py | quick.py | learn.py
  skills/handoff-plan/SKILL.md       writes .plans/<task>.md
  skills/route-task/SKILL.md         routes, runs and reviews it
learnings-dashboard/                 .NET API + Angular app (Docker) for per-repo learnings
dashboard/
  backend/                           ASP.NET Core minimal API + Dockerfile
  frontend/                          Angular app + nginx Dockerfile
  docker-compose.yml
```

## Limitations

- Learnings are recorded and recalled by the bundled `scripts/learn.py`. No Stop hook is installed: to be asked for
  a learning after every coding turn, add `python "<plugin>/scripts/learn.py" stop-hook` as a Stop hook yourself.
- Headless agy may deny commands it cannot prompt for. If an agy run ends as a "permission denied" setup failure
  (not scored; the pipeline retries on the Claude fallback), add an allow rule for commands under
  `permissions.allow` in agy's `settings.json`, as agy's own error message describes.

- Headless implementers need permission to edit, build and commit. `agy --mode auto` is not available on every
  account (agy then falls back to its default mode); adjust `headless` in `routing.json` if runs cannot write.
- The first-pass review prompt carries a few project conventions (for example, the intentional bidi-override CSS);
  edit `COMMON_RULES` in `review.py` for your own projects.
- Time and token stats are captured only for pipeline runs, not interactive ones.
- Merging the `ai/<task>` branch is always left to you.
