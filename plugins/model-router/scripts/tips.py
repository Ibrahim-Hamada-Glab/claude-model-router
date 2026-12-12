"""Per-model tips: confirmed review findings distilled into one-line tips that later runs of that model receive."""
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from route import DATA  # noqa: E402

TIPS = DATA / "tips.jsonl"
TIPS_HEADER = "## Tips for this model (from past reviews)"
MAX_TIP_CHARS = 200
DISTILL_PROMPT = """Below are the confirmed findings from a code review of work done by an AI implementer.
Write between 1 and {limit} general, reusable one-line tips that would have prevented these findings.
Rules: imperative voice, at most 140 characters each, no file names or line numbers, no task names.
Output one tip per line, each starting with "- ". If nothing general can be learned, output exactly NONE.

Confirmed findings:
"""


def distill(confirmed, repo, cfg):
    """Ask the tips model for general tips; never raises (a failure only prints a warning)."""
    import review  # imported late: review imports this module
    settings = cfg["tips"]
    prompt = DISTILL_PROMPT.format(limit=settings["maxPerReview"]) + confirmed
    try:
        answer, _ = review.run_claude(prompt, repo, settings["model"])
    except (SystemExit, subprocess.SubprocessError, OSError) as error:
        print(f"warning: tip distillation failed: {error}", file=sys.stderr)
        return []
    tips = [line[2:].strip() for line in answer.splitlines() if line.startswith("- ")]
    return [t for t in tips if t and len(t) <= MAX_TIP_CHARS][:settings["maxPerReview"]]


def read_all():
    """Every stored tip record; unreadable lines are skipped with a warning."""
    if not TIPS.is_file():
        return []
    records = []
    try:
        lines = TIPS.read_text(encoding="utf-8-sig").splitlines()
    except OSError as error:
        print(f"warning: cannot read {TIPS}: {error}", file=sys.stderr)
        return []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            record["tip"], record["repo"], record["model"]
            records.append(record)
        except (ValueError, KeyError, TypeError):
            print(f"warning: {TIPS} line {number} skipped (unreadable)", file=sys.stderr)
    return records


def save(repo_name, model, task, tips):
    known = {r["tip"].lower() for r in read_all() if r["repo"] == repo_name and r["model"] == model}
    fresh = []
    for tip in tips:
        if tip.lower() not in known:
            known.add(tip.lower())
            fresh.append({"date": date.today().isoformat(), "repo": repo_name, "model": model,
                          "task": task, "tip": tip})
    if not fresh:
        return 0
    try:
        TIPS.parent.mkdir(parents=True, exist_ok=True)
        with TIPS.open("a", encoding="utf-8", newline="") as f:
            for record in fresh:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as error:
        # Tips are best-effort: a locked or full data folder must not stop the review
        print(f"warning: cannot write {TIPS}: {error}", file=sys.stderr)
        return 0
    return len(fresh)


def load(repo_name, model, limit):
    seen, tips = set(), []
    for record in reversed(read_all()):
        if record["repo"] != repo_name or record["model"] != model or record["tip"].lower() in seen:
            continue
        seen.add(record["tip"].lower())
        tips.append(record["tip"])
        if len(tips) >= limit:
            break
    return tips


TIPS_BLOCK_RE = re.compile(rf"\n*^{re.escape(TIPS_HEADER)}\s*$.*?(?=^## |\Z)", re.M | re.S)


def append_to_plan(plan, repo_name, model, limit):
    """Give the plan this model's tips, replacing tips added earlier for another model (setup fallback)."""
    plan = Path(plan)
    text = plan.read_text(encoding="utf-8-sig")
    stripped = TIPS_BLOCK_RE.sub("", text)
    if stripped != text:
        plan.write_text(stripped, encoding="utf-8", newline="")
    tips = load(repo_name, model, limit)
    if not tips:
        return
    body = "".join(f"- {tip}\n" for tip in tips)
    with plan.open("a", encoding="utf-8", newline="") as f:
        f.write(f"\n\n{TIPS_HEADER}\nMistakes this model made in earlier reviews of this repo; avoid them:\n\n{body}")
