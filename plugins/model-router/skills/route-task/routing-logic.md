# Routing logic and trying another model

4. Routing logic (for explaining results): a plan listing more files (Files section or `- Files: N`, whichever is larger) than its Size's `sizeFileLimits` is routed at the size that fits, at most `sizeCheck.maxSize` (L); then risk high bumps one size. A size's models are its `routes` plus `candidates`
   with enough quota (25% in `agy usage`; Claude has no pool). The quality/cost `dial` (`quality` = `0.0`, `balanced` = `0.25`
   default, `save` = `0.5`, or `0.0`-`1.0` via `dial.mode`, `route.py dial`, or `--dial`) sets `cost_weight`; each target's
   effective cost combines its `cost` (else `defaultCostByCli`) with `(100 - remainingPct) / 100 * quotaWeight`. By default
   (`learner.enabled: true`), a pure-Python contextual LinUCB learner (`learner.py`) fits time-decayed (60-day half-life)
   ridge regression per model over size, work type, tag overlap, repo match, and file count, picking the highest utility
   (`ucb - cost_weight * cost` where `ucb = mean + alpha * std`, config order breaks ties). It explores where uncertainty is
   high (`route_kind: exploring`) and stops exploring models proven weak; if every available model at the size has
   `>= minSamples` (3) scores and the best raw predicted mean is below `escalateBelow` (0.6), the task escalates one size up
   (trying any unscored model at that size first). Setting `"learner": {"enabled": false}` restores legacy fixed rules
   (explore every 5th task, and every low-risk task of a size in `scoring.exploreLowRisk` (default S), with the least-tried model under 3 scores, else highest `avg - cost_weight * cost` on size+work+tag -> size+work -> size,
   keeping raw `avg` for escalation). `--target <cli>:<model>` (route.py route / pipeline.py) skips all of this:
   the run is scored with route kind `forced`, shown in stats, but never used to pick or skip a model; pipeline uses no fallback.
   The learner runs only with `learner.minScores` (30) or more scores; with fewer, the plain rules above apply.

9. Trying another model: add it to `candidates.<size>` (or `routes.<size>`) in the data-folder routing.json; it is explored
   until it has 3 scores, then competes on score, e.g.
   `{"cli": "agy", "model": "gemini-4-neon-high", "pool": "Gemini Models"}`.
