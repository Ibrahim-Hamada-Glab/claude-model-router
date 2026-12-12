"""Push a pipeline branch and open a draft GitHub PR.

Usage: pr.py <plan.md> --base <ref> [--dry-run]

The plan may be the main repo's .plans/<task>.md or the pipeline worktree's copy. The PR body combines the plan
goal, the router's review report and the commit reviewer's saved review. Only the `gh` CLI is used.
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review import VERDICT_RE, git  # noqa: E402
from route import load_config, load_scores, plan_info, repo_name, section  # noqa: E402

TITLE_MAX = 72
BODY_MAX = 60000
SHA_LENGTH = 7
REVIEWS_DIR = Path.home() / ".claude" / "reviews"
GITHUB_REMOTE_RE = re.compile(r"^(https://github\.com/|git@github\.com:|ssh://git@github\.com/)")
NO_REVIEW = "No review report found."
# review.py writes the verified review, then the first-pass review inside <details>...</details>; match the exact
# opening it writes, last occurrence, so a literal "<details>" in the verifier's own text cannot split the report
DETAILS_OPEN = "<details><summary>First-pass review"
DETAILS_CLOSE = "</details>"


def locate(plan, cfg):
    """(worktree, worktree plan, branch) for a plan in the main repo or in the pipeline worktree."""
    plan = Path(plan).resolve()
    if not plan.is_file():
        sys.exit(f"plan not found: {plan}")
    task = plan.stem
    branch = cfg["pipeline"]["branchPrefix"] + task
    top = Path(git(["rev-parse", "--show-toplevel"], plan.parent).strip()).resolve()
    common = Path(git(["rev-parse", "--path-format=absolute", "--git-common-dir"], plan.parent).strip())
    main_repo = common.parent
    worktree = main_repo.parent / f"{main_repo.name}-{task}"
    if top != worktree.resolve():
        if not worktree.is_dir():
            sys.exit(f"worktree not found: {worktree}")
    else:
        worktree = top
    if subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=worktree,
                      capture_output=True).returncode != 0:
        sys.exit(f"branch not found: {branch}")
    return worktree, worktree / ".plans" / plan.name, branch


def ensure_commits(worktree, branch, base):
    if int(git(["rev-list", "--count", f"{base}..{branch}"], worktree).strip()) == 0:
        sys.exit(f"branch {branch} has no commits over {base}")


def check_gh(worktree):
    if subprocess.run(["gh", "auth", "status"], capture_output=True, cwd=worktree).returncode != 0:
        sys.exit("GitHub CLI is not signed in: run 'gh auth login' first")
    url = git(["remote", "get-url", "origin"], worktree).strip()
    if not GITHUB_REMOTE_RE.match(url):
        sys.exit(f"only GitHub remotes are supported (origin is {url})")


def commit_review(worktree):
    """The commit reviewer's saved review of the branch head, or None (naming as in code_review.review_path)."""
    sha = git(["rev-parse", "HEAD"], worktree).strip()
    repo = os.path.basename(git(["rev-parse", "--show-toplevel"], worktree).strip())
    path = REVIEWS_DIR / (re.sub(r"[^A-Za-z0-9]+", "-", repo) + "-" + sha[:SHA_LENGTH] + ".md")
    return path.read_text(encoding="utf-8-sig").strip() if path.is_file() else None


def pr_title(plan_text, task):
    m = re.search(r"^# (.+?)\s*$", plan_text, re.M)
    return (m.group(1) if m else task)[:TITLE_MAX]


def review_summary(report):
    """Verdict line plus the Checklist and Confirmed sections of the router's review report."""
    if not report:
        return NO_REVIEW
    split = report.rfind(DETAILS_OPEN)
    verified, first_pass = (report[:split], report[split:]) if split >= 0 else (report, "")
    first_pass = first_pass.split(DETAILS_CLOSE, 1)[0]
    parts = []
    verdict = VERDICT_RE.search(verified)
    if verdict:
        parts.append(verdict.group(0).strip())
    # Confirmed only from the verified part; the Checklist lives in the first-pass review when the verifier omits it
    for header, sources in (("## Checklist", (verified, first_pass)), ("## Confirmed", (verified,))):
        body = next((b for b in (section(text, header) for text in sources) if b is not None), None)
        if body is not None:
            lines = [line for line in body.strip().splitlines() if not VERDICT_RE.search(line)]
            parts.append(f"{header}\n" + "\n".join(lines).strip())
    return "\n\n".join(parts) if parts else NO_REVIEW


def routing_lines(info, score):
    lines = [f"- CLI: {info['cli']}", f"- Model: {info['model']}", f"- Routed size: {info['routed_size']}"]
    if score is not None:
        lines.append(f"- Score: {score}")
    return "\n".join(lines)


def followup_commits(worktree, base, report_file):
    """Commits in base..HEAD made after the review report was written, in chronological order."""
    if not report_file or not report_file.is_file():
        return []
    cutoff = int(report_file.stat().st_mtime)
    out = git(["log", "--reverse", "--format=%ct\t%h\t%s", f"{base}..HEAD"], worktree)
    lines = []
    for row in out.splitlines():
        parts = row.split("\t", 2)
        if len(parts) == 3 and parts[0].isdigit() and int(parts[0]) > cutoff:
            lines.append(f"- `{parts[1]}` {parts[2]}")
    return lines


def pr_body(plan_text, review_report, commit_review_text, info, sha7="", score=None, followups=None):
    parts = []
    goal = section(plan_text, "## Goal")
    if goal and goal.strip():
        parts.append(f"## Goal\n{goal.strip()}")
    parts.append(f"## Router review\n{review_summary(review_report)}")
    if followups:
        parts.append("## Follow-up commits (after review)\n" + "\n".join(followups))
    parts.append("## Commit review\n" + (commit_review_text or f"No commit review saved for {sha7}."))
    parts.append(f"## Routing\n{routing_lines(info, score)}")
    return "\n\n".join(parts)[:BODY_MAX]


def latest_score(task, model, repo):
    """Score of the latest scores.jsonl record for this repo, task and model, or None."""
    records = [r for r in load_scores()
               if r.get("plan") == task and r.get("model") == model and r.get("repo") == repo]
    return records[-1].get("score") if records else None


def existing_pr_url(worktree, branch):
    result = subprocess.run(["gh", "pr", "view", branch, "--json", "url", "--jq", ".url"], capture_output=True,
                            text=True, encoding="utf-8", cwd=worktree)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def main():
    # Review text from models (arrows, quotes) must not crash a cp1252 Windows console
    if hasattr(sys.stdout, "reconfigure"):  # a redirected stdout (tests, wrappers) may not support it
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("plan")
    parser.add_argument("--base", required=True, help="branch the PR targets (the plan's Base)")
    parser.add_argument("--dry-run", action="store_true", help="print the title, body and commands; push nothing")
    args = parser.parse_args()

    cfg = load_config()
    worktree, worktree_plan, branch = locate(args.plan, cfg)
    ensure_commits(worktree, branch, args.base)
    check_gh(worktree)

    plan_file = worktree_plan if worktree_plan.is_file() else Path(args.plan)
    plan_text = plan_file.read_text(encoding="utf-8-sig")
    report_file = plan_file.with_name(plan_file.stem + ".review.md")
    report = report_file.read_text(encoding="utf-8-sig") if report_file.is_file() else None
    sha7 = git(["rev-parse", "HEAD"], worktree).strip()[:SHA_LENGTH]
    info = plan_info(plan_text)
    score = latest_score(plan_file.stem, info["model"], repo_name(plan_file))
    title = pr_title(plan_text, plan_file.stem)
    followups = followup_commits(worktree, args.base, report_file)
    body = pr_body(plan_text, report, commit_review(worktree), info, sha7, score, followups)

    push = ["git", "push", "-u", "origin", branch]
    create = ["gh", "pr", "create", "--draft", "--base", args.base, "--head", branch, "--title", title,
              "--body-file", "<body file>"]
    if args.dry_run:
        print(f"title: {title}\n\n{body}\n\n{' '.join(push)}\n{' '.join(create)}")
        return

    git(push[1:], worktree)
    url = existing_pr_url(worktree, branch)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8", newline="") as handle:
        handle.write(body)
    try:
        if url:
            edit = ["gh", "pr", "edit", branch, "--body-file", handle.name]
            result = subprocess.run(edit, capture_output=True, text=True, encoding="utf-8", cwd=worktree)
            if result.returncode != 0:
                sys.exit(f"gh pr edit failed: {result.stderr.strip()}")
            print(url)
            return
        create[-1] = handle.name
        result = subprocess.run(create, capture_output=True, text=True, encoding="utf-8", cwd=worktree)
    finally:
        os.unlink(handle.name)
    if result.returncode != 0:
        sys.exit(f"gh pr create failed: {result.stderr.strip()}")
    print(result.stdout.strip())


if __name__ == "__main__":
    main()
