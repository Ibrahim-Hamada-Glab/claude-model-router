---
name: route-task
description: Use when the user says "route TASK", "run TASK", "pipeline TASK", "quick TASK TEXT", "which model should implement this", "router stats", "router dashboard", "router dial", "pr TASK" (push and open a draft GitHub PR), "land TASK" (merge a reviewed branch onto its target), or right after a handoff plan is approved. Picks the Antigravity (agy) or Claude Code model for .plans/TASK.md from its Effort size/work/tags, quality/cost dial, quota left and past review scores; can run the whole implement + independent cross-model review + scoring pipeline in a worktree.
---

# Route an approved plan to an implementer model

Scripts: `R="${CLAUDE_PLUGIN_ROOT}/scripts"`. Config: `~/.claude/plugins/data/model-router/routing.json` (overrides the plugin defaults key by key).

1. Find `<repo>/.plans/<task-slug>.md`. It must have a `## Effort` block (written by this plugin's `handoff-plan` skill):
   `- Size: S|M|L|XL`, `- Risk: low|medium|high`, `- Files: N`, `- Work: boilerplate|feature|refactor|bugfix`, `- Tags: a,b`, `- Build: <command>`, `- Test: <command, optional>`, `- Reason: ...`.
   If missing, fill it from the plan using the rubric below, show it to the user, and wait for approval.
2. Pick the mode (never ask: plan approval or "run" means pipeline, "route" means manual):
   - **Pipeline (hands-off; default for "run <task>" and for approving a plan written by `handoff-plan`)**: start it right away, no extra confirmation:
     `python "$R/pipeline.py" "<plan>" --base <plan's Base ref> [--dial <mode>]`.
     Where a Terminal panel tool (`run_in_terminal`) is available, start it in a new Terminal tab opened at the repo folder
     (full absolute path) and link that tab, so the user watches the live `[implementer]` progress; read the tab
     (`read_terminal`) for the verdict when it ends. Otherwise run it in the background.
     It runs pre-flight checks first (`route.py doctor`: claude signed in and usable, base ref, free worktree/branch;
     agy problems only warn), then routes, creates worktree `../<repo>-<task>` on branch `ai/<task>`, runs the model headless there
     (agy `--mode auto` / claude `--permission-mode auto`), appends confirmed past learnings (the bundled `scripts/learn.py recall`) and matching Claude memory decisions (project/feedback memories sharing a word with the repo name or tags, not already cited in the plan, max 1500 chars) to the worktree plan, records time + tokens, then runs the independent review, scores it and adds a learning record. If the review fails, the pipeline runs up to 2 fix rounds itself (round 1 by the same model, round 2 escalated one size up unless the target was forced or is already XL), re-reviewing after each, before reporting. A PASS with confirmed High/Medium bugs gets one extra bug-fix round by the same model, re-reviewed but not scored again.
     Several plans can run in parallel (one worktree each). When done, relay the verdict in <=10 lines and say where the branch is.
     Merging stays with the user: merge only when they say "land <task>" (or follow your worktree rules, if any).
     After relaying a PASS (never a FAIL), end with one question: open a draft PR for branch `<branch>`? On yes run `python "$R/pr.py" "<plan>" --base <Base ref>` and relay the PR URL. Never ask for an ADO work item or hours in this flow (GitHub only).
   - **PR ("pr <task>")**: ask the same one question, then run `python "$R/pr.py" "<plan>" --base <Base ref>` (pushes the branch, opens a draft GitHub PR, needs `gh auth login`) and relay the URL.
   - **Land ("land <task>")**: run `python "$R/route.py" land "<task>" [--target <branch>] [--patch]` (commits leftover tests, merges the target in, runs tests, bumps the plugin version, fast-forwards the target, removes the worktree and branch, updates the installed plugin; never pushes) and relay its output. A plan should not bump `plugin.json`; `land` does it.
   - **Manual ("route <task>")**: `python "$R/route.py" route "<plan>" [--dial <mode>]`, then tell the user the routed model and the interactive command. Do not run it.
   - **Dial ("router dial [mode]")**: `python "$R/route.py" dial [quality|balanced|save|0.0..1.0]` shows or persists `dial.mode` in `routing.json`.
3. Quick task (`quick <text>` / `route quick <text>`): when the user says `quick <text>` / `route quick <text>`, run in the
   background `python "$R/quick.py" "<text>" --done "<item>" ...` with 1-3 `--done` items written from the request; add
   `--size M` only for 3-5 files. Never use it for debugging, investigations or anything needing back-and-forth; never for
   L/XL (write a handoff plan instead). Relay the result like a pipeline run.
4. Routing logic (for explaining results): risk high bumps one size. A size's models are its `routes` plus `candidates`
   with enough quota (25% in `agy usage`; Claude has no pool). The quality/cost `dial` (`quality` = `0.0`, `balanced` = `0.25`
   default, `save` = `0.5`, or `0.0`-`1.0` via `dial.mode`, `route.py dial`, or `--dial`) sets `cost_weight`; each target's
   effective cost combines its `cost` (else `defaultCostByCli`) with `(100 - remainingPct) / 100 * quotaWeight`. By default
   (`learner.enabled: true`), a pure-Python contextual LinUCB learner (`learner.py`) fits time-decayed (60-day half-life)
   ridge regression per model over size, work type, tag overlap, repo match, and file count, picking the highest utility
   (`ucb - cost_weight * cost` where `ucb = mean + alpha * std`, config order breaks ties). It explores where uncertainty is
   high (`route_kind: exploring`) and stops exploring models proven weak; if every available model at the size has
   `>= minSamples` (3) scores and the best raw predicted mean is below `escalateBelow` (0.6), the task escalates one size up
   (trying any unscored model at that size first). Setting `"learner": {"enabled": false}` restores legacy fixed rules
   (explore every 5th task with <3 scores, else highest `avg - cost_weight * cost` on size+work+tag -> size+work -> size,
   keeping raw `avg` for escalation). `--target <cli>:<model>` (route.py route / pipeline.py) skips all of this:
   the run is scored with route kind `forced`, shown in stats, but never used to pick or skip a model; pipeline uses no fallback.
5. Review ("review <task>", or after a manual run):
   a. `review.py` runs the plan's `- Build:` command first (or the first backticked build command in the plan). A failed build
      is a fix round (BUILD_FAIL, no review tokens spent): fix it, then review again with the next round.
      The test gate runs after the build gate (the plan's `- Test:` line, else the repo's remembered test command);
      a failure is a TEST_FAIL fix round the same way.
      If the build or test command also fails on the base commit with the same output, the verdict is BASELINE_FAIL: not scored, no fix round;
      tell the user to fix the base, then re-run the review.
   b. In the background: `python "$R/review.py" "<plan>" --base <Base ref> --round <fix rounds done, 0 first>`.
      Free scope pre-check, then a first-pass reviewer from the other model family than the implementer (Gemini via read-only
      `agy --mode plan` for Claude-written code, Claude Opus otherwise; Claude if Gemini quota is low), then a Claude verifier
      that tries to disprove each finding. Report: `.plans/<task>.review.md`.
   c. Relay only the verified result (scope flags, Checklist NOT MET, Confirmed findings), <=10 lines. Do not re-review it yourself.
   d. The script records the score itself on PASS, or on FAIL at round 2. Do not call `record` by hand.
   e. Manual flow, for runs outside the pipeline (the pipeline does its own fix rounds). FAIL before round 2: fix the confirmed items (or re-route with `route.py route "<plan>" --escalate`), then repeat b with the next round.
   f. Setup failures (sign-in, quota, permission denials, missing CLI) are never scored: the pipeline resets the worktree and
      retries once on the size's fallback target. If both fail, nothing is scored; tell the user what to fix.
   `python "$R/route.py" commands [--repo <repo>] [--set-build CMD] [--set-test CMD] (an empty CMD clears it)` shows or sets a repo's remembered build/test commands; plans without a `- Build:` line use them.
6. Pre-flight only: `python "$R/route.py" doctor --repo <repo> --base <ref> [--task <task>]`.
   **Gemini in a container**: host `agy --mode auto` runs first; when it hits a permission denial (e.g. Windows 10 lacks `agy`'s sandbox), that machine state is remembered and `agy` implementer runs (first run and fix rounds) run with `--dangerously-skip-permissions` inside an isolated Docker container. One-time setup: start Docker Desktop, run `python "$R/route.py" container build`, then run the command printed by `python "$R/route.py" agy-login` in your own terminal. Only `<worktree>:/work` and `<authVolume>:/home/agent/.gemini` are mounted (never host home, `~/.ssh`, the Docker socket or the main repo `.git`), and the host pipeline commits `agy`'s edits.
7. Reporting: `python "$R/route.py" stats` (scores per size/model/work, avg minutes/tokens, planner calibration, and
   `claude savings` showing the current dial, offloaded tasks, estimated Claude tokens saved, and Claude tokens spent) and
   `python "$R/route.py" dashboard` (writes a local HTML file including a `Claude savings & dial` section and prints its path; open it in the browser).
   Full dashboard app: `docker compose up -d` in the `dashboard` folder of the claude-model-router repo, then http://localhost:8085.
8. Manual score only when the review script could not run:
   `python "$R/route.py" record "<plan>" --result pass|fail --rounds N --bugs N [--files N --lines N]`.
   Score = 1 - 0.25 per fix round - 0.1 per confirmed bug (fail = 0).
9. Trying another model: add it to `candidates.<size>` (or `routes.<size>`) in the data-folder routing.json; it is explored
   until it has 3 scores, then competes on score, e.g.
   `{"cli": "agy", "model": "gemini-4-neon-high", "pool": "Gemini Models"}`.

## Effort rubric
- **S**: 1-2 files, boilerplate/CRUD/rename/docs following an existing pattern.
- **M**: 3-5 files, a feature in one layer, reuses existing helpers, no data-model change.
- **L**: 6+ files or cross-layer (API + UI), new logic with edge cases, or touches shared libs.
- **XL**: architecture, data model/migration, concurrency, security/auth, or unclear requirements.
- **Risk high** (bumps one size): data loss possible, auth/permissions, migrations, public API contracts, money.
- **Tags**: 1-3 lowercase tech/domain tags (e.g. `angular`, `dotnet`, `efcore`, `couchbase`, `reports`); reuse existing tags (see `route.py stats`).
