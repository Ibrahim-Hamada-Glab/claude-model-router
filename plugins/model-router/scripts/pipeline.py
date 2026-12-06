"""Hands-off run of an approved plan: route, worktree, headless implementer, independent review, score.

Usage: pipeline.py <plan.md> --base <ref> [--dry-run]

Creates ../<repo>-<task> on branch <branchPrefix><task> from <base>, copies the plan into its .plans/,
runs the routed model headless there (it must commit its work), records time and tokens, then runs
review.py round 0. --dry-run stops after creating the worktree and printing the implementer command.
Merging the branch back is left to the user.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review import executable, git, run_review  # noqa: E402
from route import load_config, plan_info, record_score, route_plan, set_routing_fields  # noqa: E402

PLANS_EXCLUDE = ".plans/"
LEARN = Path.home() / ".claude" / "hooks" / "learn.py"
LEARNINGS_HEADER = "## Learnings from past tasks"
WORK_TO_TYPE = {"bugfix": "bugfix", "refactor": "refactor", "feature": "feature", "boilerplate": "feature"}
FIELD_LIMIT = 200


def learn(*args):
    """Run learn.py; return its stdout, or "" when it is missing or fails (learnings never block the pipeline)."""
    if not LEARN.exists():
        return ""
    result = subprocess.run([sys.executable, str(LEARN), *args], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        print(f"warning: learn.py {args[0]} failed: {result.stderr.strip()[:300]}", file=sys.stderr)
        return ""
    return result.stdout.strip()


def add_recalled_learnings(repo, plan, tags):
    """Append confirmed past learnings for this repo/tags to the worktree plan, so any model sees them."""
    recalled = learn("recall", str(repo), *(["--tags", ",".join(tags)] if tags else []))
    if recalled:
        with plan.open("a", encoding="utf-8", newline="") as f:
            f.write(f"\n\n{LEARNINGS_HEADER}\nGuidance from earlier tasks (prefer [confirmed] records, "
                    f"avoid listed failures):\n\n{recalled}\n")


def record_learning(repo, info, outcome, worked, failed, approach):
    summary = f"{info['planned_size']} {info['work'] or 'task'} plan implemented by {info['model']} via pipeline"
    tags = ",".join([*info["tags"], "model-router"])
    print(learn("add", str(repo), "--type", WORK_TO_TYPE.get(info["work"], "feature"),
                "--summary", summary[:FIELD_LIMIT], "--approach", approach[:FIELD_LIMIT], "--outcome", outcome,
                "--worked", worked[:FIELD_LIMIT], "--failed", failed[:FIELD_LIMIT], "--confidence", "0.6",
                "--tags", tags))


def ensure_plans_excluded(repo):
    common = Path(git(["rev-parse", "--git-common-dir"], repo).strip())
    exclude = (common if common.is_absolute() else repo / common) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if PLANS_EXCLUDE not in current.split():
        with exclude.open("a", encoding="utf-8") as f:
            f.write(("" if current.endswith("\n") or not current else "\n") + PLANS_EXCLUDE + "\n")


def run_stats(stdout):
    """(seconds, tokens, response text) from agy or claude --output-format json."""
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None, None, stdout[-2000:]
    seconds = data.get("duration_seconds") or (data.get("duration_ms") or 0) / 1000 or None
    usage = data.get("usage") or {}
    tokens = usage.get("total_tokens") or (usage.get("input_tokens", 0) + usage.get("output_tokens", 0)) or None
    return seconds, tokens, str(data.get("response") or data.get("result") or "")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("plan")
    parser.add_argument("--base", required=True, help="branch/commit the work starts from (the plan's Base)")
    parser.add_argument("--dry-run", action="store_true", help="stop before starting the model")
    args = parser.parse_args()

    cfg = load_config()
    plan = Path(args.plan).resolve()
    if not plan.is_file():
        sys.exit(f"plan not found: {plan}")
    repo = Path(git(["rev-parse", "--show-toplevel"], plan.parent).strip())
    task = plan.stem
    worktree = repo.parent / f"{repo.name}-{task}"
    branch = cfg["pipeline"]["branchPrefix"] + task
    if worktree.exists():
        sys.exit(f"worktree folder already exists: {worktree}")

    routed = route_plan(plan, cfg)
    target = routed["target"]
    print(f"routed {routed['size']}: {target['cli']} / {target['model']} ({'; '.join(routed['reasons'])})")

    ensure_plans_excluded(repo)
    git(["worktree", "add", str(worktree), "-b", branch, args.base], repo)
    worktree_plan = worktree / ".plans" / plan.name
    worktree_plan.parent.mkdir(exist_ok=True)
    shutil.copyfile(plan, worktree_plan)
    info = plan_info(worktree_plan.read_text(encoding="utf-8-sig"))
    add_recalled_learnings(repo, worktree_plan, info["tags"])
    approach = f"route {routed['size']} ({'; '.join(routed['reasons'])})"

    prompt = cfg["pipeline"]["prompt"].format(plan=f".plans/{plan.name}")
    argv = [part.format(model=target["model"], prompt=prompt) for part in cfg["headless"][target["cli"]]]
    argv[0] = executable(argv[0])
    print(f"worktree: {worktree} (branch {branch})")
    print("implementer: " + " ".join(argv))
    if args.dry_run:
        print("dry run: stopped before starting the model")
        return

    try:
        result = subprocess.run(argv, cwd=worktree, capture_output=True, text=True, encoding="utf-8",
                                timeout=cfg["pipeline"]["timeoutSeconds"])
    except subprocess.TimeoutExpired:
        print(record_score(worktree_plan, "fail", 0, 0, cfg))
        record_learning(repo, info, "failure", "none", f"{target['model']} timed out after "
                        f"{cfg['pipeline']['timeoutSeconds']}s on this plan", approach)
        sys.exit(f"implementer timed out after {cfg['pipeline']['timeoutSeconds']}s; worktree kept at {worktree}")
    seconds, tokens, response = run_stats(result.stdout)
    set_routing_fields(worktree_plan, {"Duration": round(seconds) if seconds else "-", "Tokens": tokens or "-"})

    commits = int(git(["rev-list", "--count", f"{args.base}..HEAD"], worktree).strip())
    if result.returncode != 0 or commits == 0:
        print(record_score(worktree_plan, "fail", 0, 0, cfg))
        output_lines = (result.stderr.strip() or response.strip() or "no output").splitlines()
        record_learning(repo, info, "failure", "none",
                        f"{target['model']} exited {result.returncode} with {commits} commits: {output_lines[-1]}",
                        approach)
        sys.exit(f"implementer failed (exit {result.returncode}, {commits} commits); worktree kept at {worktree}\n"
                 f"{result.stderr.strip()[-800:]}\n{response[-800:]}")

    review = run_review(worktree_plan, args.base, 0)
    verdict = review["verdict"]
    passed_clean = verdict == "PASS" and review["bugs"] == 0
    record_learning(
        repo, info, "success" if passed_clean else "partial" if verdict == "PASS" else "failure",
        f"{info['model']} passed independent review ({review['reviewer']}); "
        f"{review['files']} files, {review['lines']} lines" if verdict == "PASS" else "none",
        review["first_confirmed"] or "none", approach)
    print(f"\npipeline done: {verdict}. Work is on branch {branch} in {worktree}; merge it when you are happy.")


if __name__ == "__main__":
    main()
