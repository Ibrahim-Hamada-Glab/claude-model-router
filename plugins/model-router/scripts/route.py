"""Route a handoff plan to an implementer model, score results, and report.

Usage:
  route.py route  <plan.md> [--escalate] [--dial MODE]   pick model, write '## Routing' into the plan, print the command
  route.py record <plan.md> --result pass|fail --rounds N --bugs N [--files N --lines N]
  route.py stats                             scores per size/model/work, time/tokens, planner calibration, Claude savings
  route.py dashboard                         write dashboard.html to the data folder
  route.py dial   [MODE]                     show or set quality/cost dial (quality, balanced, save, or 0.0-1.0)
  route.py doctor [--repo R --base REF --task T] [--no-live]   pre-flight checks (exit 1 on errors)
  route.py container build                   build the Docker image for headless agy runs
  route.py agy-login                         print the one-time container sign-in command

Config and scores live in ~/.claude/plugins/data/model-router/. routing.json there overrides the plugin's
defaults key by key (copied on first run).
"""
import argparse
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

DATA = Path.home() / ".claude" / "plugins" / "data" / "model-router"
CONFIG = DATA / "routing.json"
SCORES = DATA / "scores.jsonl"
WAIT_POLL_SECONDS = 15
WAIT_START_SECONDS = 600          # how long wait gives a just-launched pipeline to write its first status
WAIT_START_SLACK_SECONDS = 120    # a run started this long before wait was launched still counts as new
WAIT_TIMEOUT_SECONDS = 6 * 3600   # longer than any pipeline run (implementer timeout x fix rounds)
WAIT_OK_STATUSES = ("PASS", "DRY_RUN")
STATUS_FILE_RETRIES = 5
STATUS_FILE_RETRY_SECONDS = 0.2
RUNNING = "running"
DASHBOARD = DATA / "dashboard.html"
DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "routing.json"
PLUGIN_JSON = Path(__file__).resolve().parents[1] / ".claude-plugin" / "plugin.json"
ROUTING_HEADER = "## Routing"
BUILD_RE = re.compile(r"`((?:dotnet (?:build|publish)|npx tsc|npx ng build|ng build|npm run build|"
                      r"mvn [\w -]*package|gradle\w* build|cargo build|go build)[^`]*)`")
LIVE_CHECK_PROMPT = "Reply with the single word OK."
EFFORT_HEADER = "## Effort"
LEARNINGS_HEADER = "## Learnings from past tasks"


# ---------- config and plan parsing ----------

def load_config():
    config = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    if not CONFIG.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(DEFAULT_CONFIG, CONFIG)
        return config
    for key, value in json.loads(CONFIG.read_text(encoding="utf-8")).items():
        if isinstance(value, dict) and isinstance(config.get(key), dict):
            config[key].update(value)
        else:
            config[key] = value
    return config


def section(text, header):
    m = re.search(rf"^{re.escape(header)}\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1) if m else None


def field_line(block, name):
    m = re.search(rf"^\s*[-*]\s*\**{name}\**\s*:\s*(.+)$", block or "", re.M | re.I)
    return m.group(1).strip().strip("*`").strip() if m else None


def field(block, name):
    value = field_line(block, name)
    m = re.match(r"[\w./-]+", value or "")
    return m.group(0) if m else None


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


FILES_HEADING_RE = re.compile(r"^#+\s*Files\b(.*?)(?=^#+\s|\Z)", re.M | re.S | re.I)
FILES_BULLET_RE = re.compile(r"^\s*[-*]\s*\*\*Files\*\*(.*?)(?=^#+\s|^\s*[-*]\s*\*\*\w|\Z)", re.M | re.S | re.I)
PATH_RE = re.compile(r"[\w.\-/\\]+\.[A-Za-z][\w]{0,7}\b")
# A bare name (no folder) counts as a file only with one of these extensions, so code words in the plan's prose
# ("chunk.FromUtc", "input.From", "cfg.get") are not taken for files
FILE_EXTENSIONS = frozenset(
    "cs csproj sln props targets razor cshtml ts tsx js jsx mjs cjs vue py pyi ipynb go rs java kt kts rb php swift "
    "c h cpp hpp m sql json jsonc yml yaml toml ini xml config env md txt html htm css scss sass less sh bash ps1 psm1 "
    "bat cmd proto graphql gradle lock dockerfile tf bicep".split())


def planned_paths(plan_text):
    """Everything path-like in the plan's Files section (the review's scope check matches changed files against it)."""
    m = FILES_HEADING_RE.search(plan_text) or FILES_BULLET_RE.search(plan_text)
    if not m:
        return None
    paths = {p.replace("\\", "/").strip("./").lower() for p in PATH_RE.findall(m.group(1))}
    return paths or None


def planned_file_count(plan_text):
    """Files the plan will touch, for the size check. Code words in the prose ("chunk.FromUtc", "cfg.get") are left out:
    a bare name counts only with a FILE_EXTENSIONS extension. Entries with a folder win when there are any (bare names
    next to them are usually references such as "same style as X.cs")."""
    paths = {p for p in planned_paths(plan_text) or () if "/" in p or p.rsplit(".", 1)[-1] in FILE_EXTENSIONS}
    with_folder = {p for p in paths if "/" in p}
    return len(with_folder or paths)


def size_from_files(cfg, count):
    """First size whose file limit fits count; the size after the last limited one when count exceeds all."""
    if not count:
        return None
    sizes, limits = cfg["sizes"], cfg.get("sizeFileLimits", {})
    limited = [s for s in sizes if s in limits]
    for size in limited:
        if limits[size] >= count:
            return size
    return sizes[min(sizes.index(limited[-1]) + 1, len(sizes) - 1)] if limited else None


def checked_level(cfg, info, plan_text, reasons):
    """Level of the declared size, raised when the plan lists more files than that size allows."""
    sizes, planned = cfg["sizes"], info["planned_size"]
    check = cfg.get("sizeCheck", {})
    if not check.get("enabled", True):
        return sizes.index(planned)
    count = max(planned_file_count(plan_text), int(info["files"] or 0))
    file_size = size_from_files(cfg, count)
    cap = check.get("maxSize", "L")
    if file_size and cap in sizes and sizes.index(file_size) > sizes.index(cap):
        file_size = cap
    if file_size and sizes.index(file_size) > sizes.index(planned):
        limit = cfg.get("sizeFileLimits", {}).get(planned)
        reasons.append(f"plan lists {count} files (> {planned} limit {limit}): routed as {file_size}")
        return sizes.index(file_size)
    return sizes.index(planned)


def plan_info(text):
    effort, routing = section(text, EFFORT_HEADER), section(text, ROUTING_HEADER)
    tags = re.split(r"[,\s]+", (field_line(effort, "Tags") or "").replace("`", "").lower())
    return {
        "planned_size": (field(effort, "Size") or "").upper(),
        "risk": (field(effort, "Risk") or "").lower(),
        "files": number(field(effort, "Files")),
        "work": (field(effort, "Work") or "").lower(),
        "tags": sorted(t for t in tags if t),
        "routed_size": (field(routing, "Routed size") or "").upper(),
        "model": field(routing, "Model"),
        "cli": field(routing, "CLI"),
        "duration_s": number(field(routing, "Duration")),
        "tokens": number(field(routing, "Tokens")),
        "startup_tokens": number(field(routing, "Startup tokens")),
        "review_tokens": number(field(routing, "Review tokens")),
        "route_kind": field_line(routing, "Route kind"),
        "routed_at": field_line(routing, "Routed at"),
        "build": build_command(text, effort),
        "test": field_line(effort, "Test"),
        # Comma-separated items kept whole, so "no mcp" stays one (unknown) item and never turns MCP on
        "needs": sorted(t.strip() for t in (field_line(effort, "Needs") or "").replace("`", "").lower().split(",")
                        if t.strip()),
    }


def build_command(text, effort):
    """'- Build:' line in the Effort block, else the first backticked build command anywhere in the plan."""
    explicit = field_line(effort, "Build")
    if explicit:
        return explicit
    m = BUILD_RE.search(text.split(LEARNINGS_HEADER, 1)[0])
    return m.group(1).strip() if m else None


def repo_name(plan):
    """Main repository folder name (worktrees resolve to their main repo)."""
    result = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            capture_output=True, text=True, cwd=Path(plan).parent)
    return Path(result.stdout.strip()).parent.name if result.returncode == 0 else None


def set_routing_fields(plan, updates):
    """Replace or append '- Key: value' lines inside the plan's '## Routing' section."""
    plan = Path(plan)
    text = plan.read_text(encoding="utf-8-sig")
    block = section(text, ROUTING_HEADER)
    if block is None:
        block = "\n"
        text = text.rstrip() + f"\n\n{ROUTING_HEADER}\n"
    new_block = block
    for key, value in updates.items():
        line = f"- {key}: {value}"
        pattern = rf"^\s*[-*]\s*{re.escape(key)}\s*:.*$"
        if re.search(pattern, new_block, re.M):
            new_block = re.sub(pattern, lambda _: line, new_block, count=1, flags=re.M)
        else:
            new_block = new_block.rstrip("\n") + "\n" + line + "\n"
    text = re.sub(rf"^{re.escape(ROUTING_HEADER)}\s*$.*?(?=^## |\Z)",
                  lambda _: ROUTING_HEADER + "\n" + new_block.lstrip("\n").rstrip("\n") + "\n\n",
                  text, count=1, flags=re.M | re.S)
    plan.write_text(text, encoding="utf-8", newline="")


# ---------- quota and scores ----------

def quota_remaining(cfg):
    """Return {pool: lowest remaining %} from the quota command, or None if it cannot run."""
    try:
        out = subprocess.run(cfg["quota"]["command"], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"warning: quota check failed ({e}); quota-pool targets skipped", file=sys.stderr)
        return None
    pools = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[2].strip().endswith("%"):
            pct = float(parts[2].strip().rstrip("%"))
            pools[parts[0]] = min(pct, pools.get(parts[0], 100.0))
    return pools


def pool_ok(target, pools, cfg):
    pool = target.get("pool")
    return pool is None or bool(pools) and pools.get(pool, -1) >= cfg["quota"]["minRemainingPct"]


def load_scores():
    if not SCORES.exists():
        return []
    return [json.loads(line) for line in SCORES.read_text(encoding="utf-8").splitlines() if line.strip()]


def weighted_average(records, cfg):
    """Score average where a record's weight halves every halfLifeDays."""
    if not records:
        return None
    today = date.today()
    weights = [0.5 ** ((today - date.fromisoformat(r["date"])).days / cfg["scoring"]["halfLifeDays"])
               for r in records]
    return sum(w * r["score"] for w, r in zip(weights, records)) / sum(weights)


def model_score(records, size, model, work, tags, cfg):
    """Most specific (avg, n, level) with at least minSamples: size+work+tag, then size+work, then size."""
    same = [r for r in records if r["size"] == size and r["model"] == model]
    levels = [
        ("size+work+tag", [r for r in same if work and r.get("work") == work and set(tags) & set(r.get("tags", []))]),
        ("size+work", [r for r in same if work and r.get("work") == work]),
        ("size", same),
    ]
    for label, group in levels:
        if len(group) >= cfg["scoring"]["minSamples"]:
            return weighted_average(group, cfg), len(group), label
    return None, len(same), "size"


# ---------- routing ----------

FORCED_KIND = "forced"
DEFAULT_DIAL_PRESETS = {"quality": 0.0, "balanced": 0.25, "save": 0.5}
DEFAULT_COST_BY_CLI = {"agy": 0.2, "claude": 0.8}


def resolve_dial(cfg, override=None):
    """Resolve (label, weight) from override or cfg['dial']['mode']; missing dial defaults to ('quality', 0.0)."""
    dial_cfg = cfg.get("dial") or {}
    raw = override if override is not None else dial_cfg.get("mode")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if override is not None:
            sys.exit(f"--dial must be a preset name or a number in [0.0, 1.0], got '{override}'")
        return "quality", 0.0
    presets_raw = dial_cfg.get("presets") if "presets" in dial_cfg and dial_cfg["presets"] is not None else DEFAULT_DIAL_PRESETS
    presets = {str(k).lower(): float(v) for k, v in presets_raw.items()}
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key in presets:
            w = presets[key]
            if not math.isfinite(w) or w < 0.0 or w > 1.0:
                sys.exit(f"dial preset '{key}' weight must be in [0.0, 1.0], got {w}")
            return key, w
    if isinstance(raw, bool):
        sys.exit(f"invalid dial '{raw}': expected preset ({', '.join(presets)}) or number in [0.0, 1.0]")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        sys.exit(f"invalid dial '{raw}': expected preset ({', '.join(presets)}) or number in [0.0, 1.0]")
    if not math.isfinite(val) or val < 0.0 or val > 1.0:
        sys.exit(f"invalid dial '{raw}': weight must be in [0.0, 1.0]")
    return f"{val:.2f}", val


def target_cost(target, pools, cfg):
    """Compute effective relative cost in [0.0, 1.0], adding remaining-quota scarcity penalty when applicable."""
    dial_cfg = cfg.get("dial") or {}
    default_by_cli = dial_cfg.get("defaultCostByCli") if "defaultCostByCli" in dial_cfg and dial_cfg["defaultCostByCli"] is not None else DEFAULT_COST_BY_CLI
    if "cost" in target and target["cost"] is not None:
        raw_base = float(target["cost"])
    else:
        raw_base = float(default_by_cli.get(target.get("cli"), 0.5))
    base = min(1.0, max(0.0, raw_base))
    quota_penalty = 0.0
    pool = target.get("pool")
    if pool and pools and pool in pools:
        quota_weight = float(dial_cfg.get("quotaWeight", 0.2))
        quota_penalty = max(0.0, (100.0 - float(pools[pool])) / 100.0) * quota_weight
    return min(1.0, max(0.0, base + quota_penalty))


def routing_records(records):
    """Scores that steer routing; forced runs are kept for stats but never pick or skip a model."""
    return [r for r in records if FORCED_KIND not in (r.get("route_kind") or "").split("+")]


def available_targets(cfg, size, pools):
    """Routes then candidates of a size, without duplicates, that have enough quota, in config order. A target marked
    "standIn" (an agy model from another quota pool) is offered only when none of the size's own pooled routes (not
    candidates) has enough quota, so a low pool switches to the other agy family instead of leaving agy."""
    seen, targets = set(), []
    configured = cfg["routes"][size] + cfg.get("candidates", {}).get(size, [])
    own_pool_ok = any(t.get("pool") and not t.get("standIn") and pool_ok(t, pools, cfg) for t in cfg["routes"][size])
    for target in configured:
        if target.get("standIn") and own_pool_ok:
            continue
        key = (target["cli"], target["model"])
        if key not in seen and pool_ok(target, pools, cfg):
            seen.add(key)
            targets.append(target)
    return targets


def first_unscored(cfg, size, targets, records):
    """Available model with the fewest scores at this size, below minSamples; config order breaks ties,
    so a candidate nobody has tried comes before a route model with one or two scores."""
    counts = [(sum(1 for r in records if r["size"] == size and r["model"] == t["model"]), i, t)
              for i, t in enumerate(targets)]
    unscored = [c for c in counts if c[0] < cfg["scoring"]["minSamples"]]
    return min(unscored, key=lambda c: (c[0], c[1]))[2] if unscored else None


def pick_unscored(cfg, size, targets, records, info=None):
    """Every exploreEvery-th task of a size, and every low-risk task of a size in exploreLowRisk (cheap to get
    wrong), goes to the least-tried available model with fewer than minSamples scores."""
    low_risk = size in cfg["scoring"].get("exploreLowRisk", []) and (info or {}).get("risk", "low") == "low"
    routed = sum(1 for r in records if r["size"] == size)
    if not low_risk and (routed + 1) % cfg["scoring"]["exploreEvery"]:
        return None
    return first_unscored(cfg, size, targets, records)


def pick_best(targets, records, size, info, cfg, costs=None, cost_weight=0.0):
    """Highest utility (avg - cost_weight * cost) among scored models; unscored picks lowest cost when weighted."""
    cost_weight = float(cost_weight)
    scored = []
    for i, target in enumerate(targets):
        avg, n, label = model_score(records, size, target["model"], info["work"], info["tags"], cfg)
        cost = float(costs[i]) if costs is not None else 0.0
        if avg is not None:
            scored.append((avg - cost_weight * cost, -i, avg, n, label, target))
    if not scored:
        if costs is not None and cost_weight > 0.0:
            best_idx = min(range(len(targets)), key=lambda i: (float(costs[i]), i))
            return targets[best_idx], None, 0, None
        return targets[0], None, 0, None
    # Never let a sub-threshold cheap model out-utility a passing model and trigger spurious escalation
    threshold = cfg["scoring"]["escalateBelow"]
    eligible = [s for s in scored if s[2] >= threshold] or scored
    _, _, avg, n, label, target = max(eligible, key=lambda s: (s[0], s[1]))
    return target, avg, n, label


def parse_target(text, cfg):
    """'cli:model' from --target, checked against the configured CLIs."""
    cli, _, model = text.partition(":")
    clis = [name for name in cfg["headless"] if name in cfg["clis"]]
    if cli not in clis or not model:
        sys.exit(f"--target must be <cli>:<model> with cli one of {', '.join(clis)}, got '{text}'")
    return {"cli": cli, "model": model}


def route_plan(plan, cfg, escalate=False, forced=None, dial=None):
    """Pick size and target; forced ({cli, model} from --target) skips selection and is scored as forced."""
    plan = Path(plan)
    text = plan.read_text(encoding="utf-8-sig")
    info = plan_info(text)
    sizes = cfg["sizes"]
    if info["planned_size"] not in sizes:
        sys.exit(f"{plan}: missing '{EFFORT_HEADER}' block with '- Size: {'|'.join(sizes)}'")
    reasons = [f"size {info['planned_size']}, risk {info['risk'] or 'n/a'}"]
    level = checked_level(cfg, info, text, reasons) + cfg["riskBump"].get(info["risk"], 0)
    if escalate and info["routed_size"] in sizes:
        level = sizes.index(info["routed_size"]) + 1
        reasons.append("escalated")

    kinds = ["escalated"] if escalate and "escalated" in reasons else []
    if forced:
        size, target = sizes[min(level, len(sizes) - 1)], forced
        reasons.append("forced by --target")
        kinds = [FORCED_KIND]
    else:
        size, target = select_target(cfg, info, level, reasons, kinds, repo=repo_name(plan), dial=dial)

    prompt = cfg["prompt"].format(plan=plan.as_posix())
    command = cfg["clis"][target["cli"]].format(model=target["model"], prompt=prompt)
    set_routing_fields(plan, {"Routed size": size, "CLI": target["cli"], "Model": target["model"],
                              "Why": "; ".join(reasons), "Command": f"`{command}`",
                              "Route kind": "+".join(kinds) or "primary",
                              "Routed at": datetime.now().isoformat(timespec="seconds"),
                              "Duration": "-", "Tokens": "-", "Startup tokens": "-", "Review tokens": "-"})
    return {"size": size, "target": target, "reasons": reasons, "command": command}


def select_target(cfg, info, level, reasons, kinds, repo=None, dial=None):
    """Size and target by exploration, best score, escalation and quota; appends to reasons and kinds."""
    dial_label, cost_weight = resolve_dial(cfg, dial)
    sizes = cfg["sizes"]
    pools = quota_remaining(cfg)
    records = routing_records(load_scores())
    learner_cfg = cfg.get("learner") or {}
    min_scores = learner_cfg.get("minScores", 30)
    learned = bool(learner_cfg.get("enabled", False)) and len(records) >= min_scores
    if learner_cfg.get("enabled", False) and not learned:
        reasons.append(f"learner off: {len(records)} of {min_scores} scores")
    if learned:
        import learner
    while True:
        level = min(level, len(sizes) - 1)
        size = sizes[level]
        targets = available_targets(cfg, size, pools)
        if not targets:
            reasons.append("no target with enough quota, last route as fallback")
            kinds.append("fallback")
            return size, cfg["routes"][size][-1]
        costs = [target_cost(t, pools, cfg) for t in targets]
        if learned:
            winner, winner_pred, is_exploring, best_mean_target, best_mean_pred = learner.pick_learned(
                targets, records, size, info, repo, cfg, costs=costs, cost_weight=cost_weight)
            min_samples = cfg["scoring"]["minSamples"]
            all_confident = all(
                sum(1 for r in records if r.get("model") == t["model"] and r.get("size") == size) >= min_samples
                for t in targets
            )
            if (level < len(sizes) - 1
                    and all_confident
                    and best_mean_pred["mean"] < cfg["scoring"]["escalateBelow"]):
                reasons.append(
                    f"{best_mean_target['model']} predicted {best_mean_pred['mean']:.2f} "
                    f"(±{best_mean_pred['std']:.2f}, n={best_mean_pred['n']}) on {size}, up one size"
                )
                level += 1
                if "escalated" not in kinds:
                    kinds.append("escalated")
                continue
            if is_exploring:
                if "exploring" not in kinds:
                    kinds.append("exploring")
                reasons.append(
                    f"exploring {winner['model']} (pred {winner_pred['mean']:.2f}±{winner_pred['std']:.2f}, "
                    f"ucb {winner_pred['ucb']:.2f}, n={winner_pred['n']})"
                )
            else:
                reasons.append(
                    f"learned {winner_pred['mean']:.2f}±{winner_pred['std']:.2f} "
                    f"(ucb {winner_pred['ucb']:.2f}, n={winner_pred['n']})"
                )
            if cost_weight > 0.0:
                reasons.append(
                    f"dial {dial_label} (w={cost_weight:.2f}, cost={winner_pred['cost']:.2f}, "
                    f"util={winner_pred['utility']:.2f})"
                )
            pool = winner.get("pool")
            if pool:
                reasons.append(f"{pool} {pools[pool]:.0f}% left")
            return size, winner
        explore = pick_unscored(cfg, size, targets, records, info)
        if explore:
            reasons.append(f"exploring {explore['model']} (fewer than {cfg['scoring']['minSamples']} scores)")
            kinds.append("exploring")
            return size, explore
        target, avg, n, label = pick_best(targets, records, size, info, cfg, costs=costs, cost_weight=cost_weight)
        if avg is not None and avg < cfg["scoring"]["escalateBelow"]:
            # A weak best score is no reason to skip a model nobody has scored yet at this size
            unknown = first_unscored(cfg, size, targets, records)
            if unknown:
                reasons.append(f"{target['model']} scores {avg:.2f} ({label}, n={n}) on {size}; "
                               f"trying unscored {unknown['model']} first")
                kinds.append("exploring")
                return size, unknown
        if avg is not None and avg < cfg["scoring"]["escalateBelow"] and level < len(sizes) - 1:
            reasons.append(f"{target['model']} scores {avg:.2f} ({label}, n={n}) on {size}, up one size")
            level += 1
            if "escalated" not in kinds:
                kinds.append("escalated")
            continue
        if avg is not None:
            reasons.append(f"best score {avg:.2f} ({label}, n={n})")
        elif cost_weight > 0.0:
            reasons.append("no scores yet, lowest cost")
        else:
            reasons.append("no scores yet, first in config order")
        if cost_weight > 0.0:
            eff_cost = costs[targets.index(target)]
            reasons.append(f"dial {dial_label} (w={cost_weight:.2f}, cost={eff_cost:.2f})")
        pool = target.get("pool")
        if pool:
            reasons.append(f"{pool} {pools[pool]:.0f}% left")
        return size, target


def record_score(plan, result, rounds, bugs, cfg, files=None, lines=None, review=None):
    """Append one score; review holds reviewer stats (reviewer, findings, rejected, scope, checklist)."""
    plan = Path(plan)
    info = plan_info(plan.read_text(encoding="utf-8-sig"))
    if not info["routed_size"] or not info["model"]:
        sys.exit(f"{plan}: no '{ROUTING_HEADER}' section; run 'route' first")
    sc = cfg["scoring"]
    score = 0.0 if result == "fail" else max(0.0, 1 - sc["fixRoundPenalty"] * rounds - sc["bugPenalty"] * bugs)
    record = {"date": date.today().isoformat(), "plan": plan.stem, "size": info["routed_size"],
              "planned_size": info["planned_size"], "model": info["model"], "cli": info["cli"],
              "work": info["work"], "tags": info["tags"], "result": result, "rounds": rounds, "bugs": bugs,
              "score": round(score, 2), "files_changed": files, "lines_changed": lines,
              "duration_s": info["duration_s"], "tokens": info["tokens"], "startup_tokens": info["startup_tokens"], "repo": repo_name(plan),
              "route_kind": info["route_kind"], "routed_at": info["routed_at"],
              "verdict_at": datetime.now().isoformat(timespec="seconds"), **(review or {})}
    DATA.mkdir(parents=True, exist_ok=True)
    with SCORES.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    return f"recorded {info['model']} on {info['routed_size']}: score {score:.2f}"


# ---------- reporting ----------

def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def model_rows(records, cfg):
    groups = defaultdict(list)
    for r in records:
        groups[(r["size"], r["model"], r.get("work") or "-")].append(r)
    rows = []
    for (size, model, work), group in sorted(groups.items()):
        duration = mean([r.get("duration_s") for r in group])
        rows.append({"size": size, "model": model, "work": work, "n": len(group),
                     "score": weighted_average(group, cfg),
                     "minutes": duration / 60 if duration is not None else None,
                     "tokens": mean([r.get("tokens") for r in group]),
                     "startup_tokens": mean([r.get("startup_tokens") for r in group])})
    return rows


def calibration_rows(records, cfg):
    groups = defaultdict(list)
    for r in records:
        if r.get("planned_size") and r.get("files_changed") is not None:
            groups[r["planned_size"]].append(r)
    rows = []
    for size in cfg["sizes"]:
        group = groups.get(size)
        if not group:
            continue
        files = mean([r["files_changed"] for r in group])
        limit = cfg["sizeFileLimits"].get(size)
        rows.append({"size": size, "n": len(group), "files": files,
                     "lines": mean([r.get("lines_changed") for r in group]),
                     "rounds": mean([r["rounds"] for r in group]),
                     "flag": f"underestimated: avg {files:.1f} files > {limit}" if limit and files > limit else ""})
    return rows


def is_claude_record(record):
    """True when record was executed via the claude CLI (falls back to model prefix when cli is absent)."""
    cli = record.get("cli")
    if cli:
        return cli == "claude"
    return (record.get("model") or "").lower().startswith("claude")


def claude_tokens_saved(records):
    """Estimate Claude tokens saved across passed offloaded tasks."""
    claude_by_size = defaultdict(list)
    all_claude_tokens = []
    claude_tokens_sum = 0.0
    claude_tasks = 0
    offloaded_records = []

    for r in records:
        if is_claude_record(r):
            claude_tasks += 1
            tok = r.get("tokens")
            if tok is not None:
                t_val = float(tok)
                claude_tokens_sum += t_val
                all_claude_tokens.append(t_val)
                if r.get("size"):
                    claude_by_size[r["size"]].append(t_val)
        else:
            offloaded_records.append(r)

    claude_avg_by_size = {sz: mean(vals) for sz, vals in claude_by_size.items()}
    overall_claude_avg = mean(all_claude_tokens)

    saved_tokens = 0.0
    offloaded_passed = 0
    by_size_accum = defaultdict(lambda: {"offloaded": 0, "saved_tokens": 0.0})

    for r in offloaded_records:
        if r.get("result") != "pass":
            continue
        offloaded_passed += 1
        sz = r.get("size") or "-"
        if sz in claude_avg_by_size and claude_avg_by_size[sz] is not None:
            est = float(claude_avg_by_size[sz])
        elif overall_claude_avg is not None:
            est = float(overall_claude_avg)
        else:
            est = float(r.get("tokens") or 0.0)
        saved_tokens += est
        by_size_accum[sz]["offloaded"] += 1
        by_size_accum[sz]["saved_tokens"] += est

    all_sizes = set(claude_avg_by_size.keys()) | set(by_size_accum.keys())
    size_order = {"S": 0, "M": 1, "L": 2, "XL": 3}
    by_size = {}
    for sz in sorted(all_sizes, key=lambda s: (size_order.get(s, 99), s)):
        acc = by_size_accum.get(sz, {"offloaded": 0, "saved_tokens": 0.0})
        by_size[sz] = {
            "offloaded": acc["offloaded"],
            "saved_tokens": acc["saved_tokens"],
            "claude_avg": claude_avg_by_size.get(sz),
        }

    review_tokens = sum(float(r.get("review_tokens") or 0) for r in records)
    total_tasks = len(records)
    offload_pct = (offloaded_passed / total_tasks * 100.0) if total_tasks > 0 else None
    return {
        "saved_tokens": saved_tokens,
        "review_tokens": review_tokens,
        "net_saved_tokens": saved_tokens - review_tokens,
        "offloaded_passed": offloaded_passed,
        "offloaded_total": len(offloaded_records),
        "claude_tokens": claude_tokens_sum,
        "claude_tasks": claude_tasks,
        "total_tasks": total_tasks,
        "offload_pct": offload_pct,
        "by_size": by_size,
    }


def fmt(value, pattern="{:.2f}"):
    return "-" if value is None else pattern.format(value)


def cmd_stats(args, cfg):
    records = load_scores()
    if not records:
        print("no scores yet")
        return
    print("size model                        work         n  score  min   tokens   startup")
    for row in model_rows(records, cfg):
        print(f"{row['size']:4} {row['model']:28} {row['work']:11} {row['n']:3}  {fmt(row['score'])}  "
              f"{fmt(row['minutes'], '{:.0f}'):4}  {fmt(row['tokens'], '{:.0f}'):7}  "
              f"{fmt(row['startup_tokens'], '{:.0f}')}")
    calibration = calibration_rows(records, cfg)
    if calibration:
        print("\nplanner calibration (planned size -> actual)")
        for row in calibration:
            print(f"{row['size']:3} n={row['n']:<3} files {fmt(row['files'], '{:.1f}')}  lines {fmt(row['lines'], '{:.0f}')}"
                  f"  rounds {fmt(row['rounds'], '{:.1f}')}  {row['flag']}")
    savings = claude_tokens_saved(records)
    dial_label, dial_weight = resolve_dial(cfg)
    pct_str = f" ({savings['offload_pct']:.0f}%)" if savings["offload_pct"] is not None else ""
    print("\nclaude savings")
    print(f"dial: {dial_label} (weight {dial_weight:.2f})")
    print(f"offloaded passed: {savings['offloaded_passed']} / {savings['total_tasks']}{pct_str}"
          f" (offloaded total: {savings['offloaded_total']})")
    print(f"estimated Claude tokens saved: {savings['saved_tokens']:,.0f}")
    print(f"Claude review tokens: {savings['review_tokens']:,.0f}")
    print(f"Net saved: {savings['net_saved_tokens']:,.0f}")
    print(f"Claude tokens spent: {savings['claude_tokens']:,.0f} ({savings['claude_tasks']} tasks)")
    if savings["offloaded_passed"] > 0:
        for sz, info in savings["by_size"].items():
            if info["offloaded"] > 0:
                avg_str = fmt(info["claude_avg"], "{:,.0f}")
                print(f"  {sz:3} offloaded={info['offloaded']:<3} saved={info['saved_tokens']:,.0f}  claude_avg={avg_str}")


def bar(value):
    width = 0 if value is None else max(0, min(100, value * 100))
    color = "#2e7d32" if value is not None and value >= 0.8 else "#f9a825" if value is not None and value >= 0.6 else "#c62828"
    return f'<div class="bar"><span style="width:{width:.0f}%;background:{color}"></span></div>'


def table(headers, rows):
    head = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body or '<tr><td colspan=9>No data yet</td></tr>'}</tbody></table>"


def cmd_dashboard(args, cfg):
    records = load_scores()
    esc = html.escape
    models = table(["Size", "Model", "Work", "n", "Weighted score", "", "Avg min", "Avg tokens"],
                   [[r["size"], esc(r["model"]), esc(r["work"]), r["n"], fmt(r["score"]), bar(r["score"]),
                     fmt(r["minutes"], "{:.0f}"), fmt(r["tokens"], "{:,.0f}")] for r in model_rows(records, cfg)])
    monthly = defaultdict(list)
    for r in records:
        monthly[(r["date"][:7], r["model"])].append(r["score"])
    timeline = table(["Month", "Model", "n", "Avg score", ""],
                     [[m, esc(model), len(s), fmt(mean(s)), bar(mean(s))] for (m, model), s in sorted(monthly.items())])
    pools = quota_remaining(cfg) or {}
    quota = table(["Pool", "Remaining", ""], [[esc(p), f"{v:.0f}%", bar(v / 100)] for p, v in sorted(pools.items())])
    calibration = table(["Planned size", "n", "Avg files", "Avg lines", "Avg fix rounds", "Flag"],
                        [[r["size"], r["n"], fmt(r["files"], "{:.1f}"), fmt(r["lines"], "{:.0f}"),
                          fmt(r["rounds"], "{:.1f}"), esc(r["flag"])] for r in calibration_rows(records, cfg)])
    savings = claude_tokens_saved(records)
    dial_label, dial_weight = resolve_dial(cfg)
    pct_str = f" ({savings['offload_pct']:.0f}%)" if savings["offload_pct"] is not None else ""
    savings_summary = (
        f"<p>Dial: <strong>{esc(dial_label)}</strong> (weight {dial_weight:.2f}) &middot; "
        f"Offloaded passed: <strong>{savings['offloaded_passed']} / {savings['total_tasks']}</strong>{pct_str} "
        f"({savings['offloaded_total']} offloaded total) &middot; "
        f"Estimated Claude tokens saved: <strong>{savings['saved_tokens']:,.0f}</strong> &middot; "
        f"Claude review tokens: <strong>{savings['review_tokens']:,.0f}</strong> &middot; "
        f"Net saved: <strong>{savings['net_saved_tokens']:,.0f}</strong> &middot; "
        f"Claude tokens spent: <strong>{savings['claude_tokens']:,.0f}</strong> ({savings['claude_tasks']} tasks)</p>"
    )
    savings_table = table(
        ["Size", "Offloaded passed", "Est. Claude tokens saved", "Claude avg tokens"],
        [[esc(sz), info["offloaded"], f"{info['saved_tokens']:,.0f}", fmt(info["claude_avg"], "{:,.0f}")]
         for sz, info in savings["by_size"].items()],
    )
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Model router dashboard</title><style>
body{{font:14px system-ui,sans-serif;margin:24px;color:#222}}h1{{font-size:20px}}h2{{font-size:16px;margin-top:28px}}
table{{border-collapse:collapse;min-width:560px}}th,td{{padding:4px 10px;border-bottom:1px solid #ddd;text-align:left}}
.bar{{width:120px;height:10px;background:#eee;border-radius:5px;overflow:hidden}}.bar span{{display:block;height:100%}}
.muted{{color:#777}}</style></head><body><h1>Model router dashboard</h1>
<p class="muted">{len(records)} scored tasks, generated {date.today().isoformat()}. Scores weighted with a
{cfg['scoring']['halfLifeDays']}-day half-life.</p>
<h2>Claude savings &amp; dial</h2>{savings_summary}{savings_table}
<h2>Scores by size / model / work</h2>{models}<h2>Scores over time</h2>{timeline}
<h2>Quota now</h2>{quota}<h2>Planner calibration</h2>{calibration}</body></html>"""
    DATA.mkdir(parents=True, exist_ok=True)
    DASHBOARD.write_text(page, encoding="utf-8")
    print(DASHBOARD)


# The Claude desktop app routes its child processes through its own endpoint; a headless claude must not inherit it
APP_ENV_OVERRIDES = ("ANTHROPIC_BASE_URL",)
# Set only in processes the Claude desktop app starts; a user's own terminal does not have it
DESKTOP_APP_MARKER = "CLAUDE_CODE_DESKTOP_APP_VERSION"
# Long-lived token from `claude setup-token`, saved as a user environment variable
TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"


def user_env_var(name):
    """A user-level environment variable on Windows (set after this process started), else None."""
    if sys.platform != "win32":
        return None
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def claude_env(**extra):
    """Environment for a headless claude run: no app-injected override, plus the saved token when not inherited."""
    env = dict(os.environ)
    if DESKTOP_APP_MARKER in env:
        for key in APP_ENV_OVERRIDES:
            env.pop(key, None)
    if not env.get(TOKEN_VAR):
        token = user_env_var(TOKEN_VAR)
        if token:
            env[TOKEN_VAR] = token
    env.update(extra)
    return env


def check_claude(live):
    """Errors for the claude CLI used by reviews and the Claude fallback."""
    claude = shutil.which(os.environ.get("CLAUDE_BIN", "claude"))
    if not claude:
        return ["claude CLI not found on PATH (or CLAUDE_BIN)"]
    try:
        status = subprocess.run([claude, "auth", "status"], capture_output=True, text=True, timeout=60, env=claude_env())
        logged_in = json.loads(status.stdout).get("loggedIn")
    except (OSError, subprocess.TimeoutExpired) as e:
        return [f"claude auth status failed: {e}"]
    except json.JSONDecodeError:
        logged_in = False
    if not logged_in:
        return ["claude is not signed in (run: claude auth login)"]
    if live:
        env = claude_env(CLAUDE_CODE_REVIEW_ACTIVE="1")
        try:
            result = subprocess.run([claude, "-p", "--model", "haiku", LIVE_CHECK_PROMPT], capture_output=True,
                                    text=True, encoding="utf-8", timeout=180, env=env)
        except subprocess.TimeoutExpired:
            return ["claude live check timed out"]
        except OSError as e:
            return [f"claude live check could not start: {e}"]
        if result.returncode != 0 or "OK" not in result.stdout:
            detail = (result.stderr or result.stdout).strip().splitlines()[-1:] or ["no output"]
            return [f"claude session is not usable (sign in again: claude auth login): {detail[0][:200]}"]
    return []


def check_agy(cfg):
    """Warnings only: without agy the router falls back to Claude Code."""
    warnings = []
    if not shutil.which("agy"):
        warnings.append("agy CLI not found: agy targets will be skipped (Claude Code fallback)")
    else:
        pools = quota_remaining(cfg)
        if not pools:
            warnings.append("agy usage returned no quota (not signed in?): agy targets will be skipped")
        else:
            low = [f"{pool} {pct:.0f}%" for pool, pct in pools.items() if pct < cfg["quota"]["minRemainingPct"]]
            if low:
                warnings.append(f"agy quota below {cfg['quota']['minRemainingPct']}%: {', '.join(low)} (falls back)")
    if (cfg.get("container") or {}).get("enabled"):
        import container
        reason = container.docker_status(cfg)
        if reason:
            warnings.append(f"agy container unavailable: {reason} "
                            "(agy runs fall back to Claude; run 'route.py container build' / 'route.py agy-login')")
    return warnings


def check_git(cfg, repo, base, task):
    errors = []
    if not repo:
        return errors
    repo = Path(repo)
    def ok(*args):
        return subprocess.run(["git", *args], capture_output=True, text=True, cwd=repo).returncode == 0
    if not ok("rev-parse", "--show-toplevel"):
        return [f"{repo} is not a git repository"]
    if base and not ok("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"):
        errors.append(f"base ref '{base}' does not exist")
    if task:
        top = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                                  cwd=repo).stdout.strip())
        worktree = top.parent / f"{top.name}-{task}"
        branch = cfg["pipeline"]["branchPrefix"] + task
        if worktree.exists():
            errors.append(f"worktree folder already exists: {worktree}")
        if ok("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
            errors.append(f"branch {branch} already exists")
    return errors


def doctor(cfg, repo=None, base=None, task=None, live=True):
    """(errors, warnings) for a pipeline run. Errors must block it; warnings only change routing."""
    errors = check_claude(live) + check_git(cfg, repo, base, task)
    return errors, check_agy(cfg)


def plugin_version():
    try:
        return json.loads(PLUGIN_JSON.read_text(encoding="utf-8")).get("version", "unknown")
    except (OSError, json.JSONDecodeError):
        return "unknown"


def cmd_doctor(args, cfg):
    errors, warnings = doctor(cfg, args.repo, args.base, args.task, not args.no_live)
    print(f"model-router {plugin_version()}")
    for message in errors:
        print(f"ERROR   {message}")
    for message in warnings:
        print(f"WARNING {message}")
    print("doctor: " + ("failed" if errors else "ok"))
    sys.exit(1 if errors else 0)


def cmd_route(args, cfg):
    forced = parse_target(args.target, cfg) if args.target else None
    routed = route_plan(args.plan, cfg, args.escalate, forced, dial=getattr(args, "dial", None))
    print(f"{routed['size']}: {routed['target']['cli']} / {routed['target']['model']} ({'; '.join(routed['reasons'])})")
    print(routed["command"])


def cmd_dial(args, cfg):
    dial_cfg = cfg.get("dial") or {}
    presets_raw = dial_cfg.get("presets") if "presets" in dial_cfg and dial_cfg["presets"] is not None else DEFAULT_DIAL_PRESETS
    presets_str = ", ".join(f"{k}={float(v):.2f}" for k, v in presets_raw.items())
    if getattr(args, "value", None) is None:
        label, weight = resolve_dial(cfg)
        print(f"dial: {label} (weight {weight:.2f})")
        print(f"presets: {presets_str}")
        return
    label, weight = resolve_dial(cfg, args.value)
    DATA.mkdir(parents=True, exist_ok=True)
    if not CONFIG.exists():
        user_cfg = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    else:
        user_cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    if not isinstance(user_cfg.get("dial"), dict):
        default_dial = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8")).get("dial", {})
        user_cfg["dial"] = dict(default_dial)
    mode_value = label if label in {str(k).lower() for k in presets_raw} else weight
    user_cfg["dial"]["mode"] = mode_value
    CONFIG.write_text(json.dumps(user_cfg, indent=2) + "\n", encoding="utf-8", newline="")
    print(f"dial: {label} (weight {weight:.2f})")


def cmd_record(args, cfg):
    print(record_score(args.plan, args.result, args.rounds, args.bugs, cfg, args.files, args.lines))


def cmd_commands(args, cfg):
    import repo_commands
    folder = Path(args.repo or ".").resolve()
    # Detect at the repository root, as quick.py and review.py do, even when run from a subfolder
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, cwd=folder)
    repo = Path(top.stdout.strip()) if top.returncode == 0 and top.stdout.strip() else folder
    name = repo_name(repo / "x") or repo.name
    for kind, value in (("build", args.set_build), ("test", args.set_test)):
        if value is None:
            continue
        if value.strip():
            repo_commands.remember(name, kind, value)
        else:
            repo_commands.forget(name, kind)  # --set-build "" clears the remembered command
    if args.set_commit_tests is not None:
        repo_commands.set_commit_tests(name, args.set_commit_tests == "true")
    stored = repo_commands.remembered(name)
    detected = repo_commands.detect(repo)
    print(f"repo: {name}")
    for kind in repo_commands.KINDS:
        if stored.get(kind):
            print(f"{kind}: {stored[kind]} (remembered)")
        elif detected[kind]:
            print(f"{kind}: {detected[kind]} (detected)")
        else:
            print(f"{kind}: none")


def cmd_land(args, cfg):
    import land
    land.run(args, cfg)


def cmd_container(args, cfg):
    settings = cfg["container"]
    context_dir = Path(__file__).resolve().parents[1] / "container"
    result = subprocess.run(["docker", "build", "-t", settings["image"],
                             "--build-arg", f"AGY_INSTALL={settings['agyInstall']}", str(context_dir)])
    if result.returncode != 0:
        sys.exit(result.returncode)


# ---------- run status (route.py wait) ----------

def run_key(repo, task):
    """Status file name: main repo folder + task, so equal plan names in two repos do not share a file."""
    return f"{repo}--{task}"


def run_key_for_repo(repo, task):
    """Key the pipeline and 'wait' both build: main repo name from git (worktrees and subfolders resolve to it),
    else the folder name when git is missing or the folder is not a repository."""
    repo = Path(repo).resolve()
    try:
        name = repo_name(repo / "x")
    except OSError:  # git not installed
        name = None
    return run_key(name or repo.name, task)


def run_key_for_plan(plan):
    """Plans live in <repo>/.plans/."""
    plan = Path(plan).resolve()
    return run_key_for_repo(plan.parent.parent, plan.stem)


def run_status_path(key):
    """<data>/runs/<key>.json; DATA is read at call time so tests can redirect it."""
    return DATA / "runs" / f"{key}.json"


def retry_on_lock(action):
    """Windows refuses to read or replace a file another process has open; that lasts milliseconds, so retry."""
    for _ in range(STATUS_FILE_RETRIES - 1):
        try:
            return action()
        except PermissionError:
            time.sleep(STATUS_FILE_RETRY_SECONDS)
    return action()


def read_run_status(key):
    path = run_status_path(key)
    try:
        return json.loads(retry_on_lock(lambda: path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None


def write_run_status(key, **fields):
    """Merge fields into the run's status; written to a temp file and replaced, so a reader never sees half."""
    path = run_status_path(key)
    status = {**(read_run_status(key) or {}), **fields}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    retry_on_lock(lambda: os.replace(tmp, path))


def pid_alive(pid):
    """True while the process runs. Never signals it (os.kill(pid, 0) would terminate it on Windows)."""
    if sys.platform == "win32":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        query_limited_information, still_active = 0x1000, 259
        handle = kernel32.OpenProcess(query_limited_information, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def started_since(status, since):
    try:
        return datetime.fromisoformat(status["started"]) >= since
    except (KeyError, TypeError, ValueError):
        return False


def wait_for_run(key, launched, slack=WAIT_START_SLACK_SECONDS, timeout=WAIT_TIMEOUT_SECONDS,
                 start_timeout=WAIT_START_SECONDS, poll=WAIT_POLL_SECONDS, sleep=time.sleep, clock=time.monotonic):
    """Block until the run that wait is for ends, and return its final status. Calls no model.
    A run counts when it started after wait was launched, or when it was seen running and started at most slack
    seconds before (the pipeline may start first). A verdict from any earlier run is ignored."""
    begin = clock()
    earliest = launched - timedelta(seconds=slack)
    watched_pid = None
    while True:
        status = read_run_status(key)
        if status and started_since(status, earliest):
            if status.get("status") == RUNNING:
                watched_pid = status["pid"]
                if not pid_alive(watched_pid):
                    # The run may have written its verdict and exited between the read above and this check
                    latest = read_run_status(key)
                    if latest and latest.get("status") != RUNNING:
                        return latest
                    write_run_status(key, status="crashed", result="the pipeline process ended without a verdict",
                                     ended=datetime.now().isoformat(timespec="seconds"))
                    return read_run_status(key)
                if clock() - begin > timeout:
                    sys.exit(f"{key} still running after {timeout // 3600} hours; stopped waiting (pid {watched_pid})")
            elif started_since(status, launched) or (watched_pid is not None and status.get("pid") == watched_pid):
                return status
        if watched_pid is None and clock() - begin > start_timeout:
            sys.exit(f"no run of {key} started within {start_timeout // 60} minutes")
        sleep(poll)


def cmd_wait(args, cfg):
    folder = Path(args.repo or ".").resolve()
    if not folder.is_dir():
        sys.exit(f"--repo {folder} is not a folder")
    status = wait_for_run(run_key_for_repo(folder, args.task), datetime.now())
    print(f"{args.task}: {status['status']}: {status.get('result') or '-'}")
    if status["status"] not in WAIT_OK_STATUSES:
        sys.exit(1)


def cmd_agy_login(args, cfg):
    import container
    print(" ".join(container.login_command(cfg)))


def main():
    # Model-written review text (arrows, quotes) must not crash a cp1252 Windows console
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    route = sub.add_parser("route")
    route.add_argument("plan")
    route.add_argument("--escalate", action="store_true")
    route.add_argument("--target", help="force <cli>:<model>, e.g. claude:claude-opus-5-5 (scored as forced)")
    route.add_argument("--dial", help="quality/cost dial: quality, balanced, save, or 0.0-1.0")
    dial_parser = sub.add_parser("dial")
    dial_parser.add_argument("value", nargs="?", help="quality, balanced, save, or 0.0-1.0")
    record = sub.add_parser("record")
    record.add_argument("plan")
    record.add_argument("--result", choices=["pass", "fail"], required=True)
    record.add_argument("--rounds", type=int, default=0)
    record.add_argument("--bugs", type=int, default=0)
    record.add_argument("--files", type=int)
    record.add_argument("--lines", type=int)
    sub.add_parser("stats")
    sub.add_parser("dashboard")
    check = sub.add_parser("doctor")
    check.add_argument("--repo")
    check.add_argument("--base")
    check.add_argument("--task")
    check.add_argument("--no-live", action="store_true", help="skip the tiny live claude call")
    commands = sub.add_parser("commands")
    commands.add_argument("--repo")
    commands.add_argument("--set-build")
    commands.add_argument("--set-test")
    commands.add_argument("--set-commit-tests", choices=["true", "false"],
                          help="whether land commits leftover tests (false: save a patch and discard)")
    import land
    land.add_arguments(sub.add_parser("land"))
    container_parser = sub.add_parser("container")
    container_sub = container_parser.add_subparsers(dest="container_cmd", required=True)
    container_sub.add_parser("build")
    sub.add_parser("agy-login")
    wait = sub.add_parser("wait", help="block until a pipeline run ends (no tokens used while waiting)")
    wait.add_argument("task")
    wait.add_argument("--repo", help="repository of the plan (default: current folder)")
    args = parser.parse_args()
    handlers = {"route": cmd_route, "record": cmd_record, "stats": cmd_stats, "dashboard": cmd_dashboard,
                "doctor": cmd_doctor, "commands": cmd_commands, "container": cmd_container,
                "agy-login": cmd_agy_login, "land": cmd_land, "dial": cmd_dial, "wait": cmd_wait}
    handlers[args.cmd](args, load_config())


if __name__ == "__main__":
    main()
