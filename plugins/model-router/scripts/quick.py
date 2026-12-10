"""Turn a one-line task into a minimal .plans/quick-<slug>.md plan and run pipeline.py on it.

Usage: quick.py "<task>" [--repo PATH] [--base REF] [--size S|M] [--tags a,b] [--build "<cmd>"] [--done "<item>"]... [--target cli:model] [--dry-run]
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pipeline import ensure_plans_excluded  # noqa: E402
from review import git  # noqa: E402
from route import load_config  # noqa: E402

QUICK_PREFIX = "quick-"
SLUG_WORDS = 6
SLUG_MAX = 40
QUICK_SIZES = ("S", "M")
MAX_TAGS = 3
RISK_WORDS = ("auth", "permission", "migration", "delete", "drop", "payment", "password", "token", "security")
BUGFIX_WORDS = ("fix", "bug", "broken", "crash", "error")
REFACTOR_WORDS = ("rename", "refactor", "move", "extract", "clean")


def task_words(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def slugify(text):
    words = task_words(text)
    if not words:
        sys.exit("task text has no usable words")
    return f"{QUICK_PREFIX}{'-'.join(words[:SLUG_WORDS])}"[:SLUG_MAX].rstrip("-")


def branch_exists(repo, branch):
    try:
        git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo)
        return True
    except SystemExit:
        return False


def unique_slug(repo, slug):
    repo = Path(repo)
    prefix = load_config()["pipeline"]["branchPrefix"]
    candidate, number = slug, 2
    while ((repo / ".plans" / f"{candidate}.md").exists()
           or (repo.parent / f"{repo.name}-{candidate}").exists()
           or branch_exists(repo, prefix + candidate)):
        candidate = f"{slug}-{number}"
        number += 1
    return candidate


def guess_risk(text):
    return "high" if set(task_words(text)) & set(RISK_WORDS) else "low"


def guess_work(text):
    found = set(task_words(text))
    if found & set(BUGFIX_WORDS):
        return "bugfix"
    if found & set(REFACTOR_WORDS):
        return "refactor"
    return "feature"


def detect_tags(repo):
    repo = Path(repo)
    dirs = [repo, *(d for d in repo.iterdir() if d.is_dir() and not d.name.startswith("."))]
    tags = []
    if any(p.is_file() for d in dirs for pat in ("*.sln", "*.csproj") for p in d.glob(pat)):
        tags.append("dotnet")
    has_angular = any((d / "angular.json").is_file() for d in dirs)
    if has_angular:
        tags.append("angular")
    elif any((d / "package.json").is_file() for d in dirs):
        tags.append("node")
    if any((d / "pyproject.toml").is_file() for d in dirs) or any(p.is_file() for p in repo.glob("*.py")):
        tags.append("python")
    return sorted(tags)[:MAX_TAGS]


def detect_build(repo):
    repo = Path(repo)
    slns = sorted(p for p in repo.glob("*.sln") if p.is_file())
    if len(slns) == 1:
        return f"dotnet build {slns[0].name}"
    if (repo / "angular.json").is_file() or (repo / "tsconfig.json").is_file():
        return "npx tsc --noEmit"
    if (repo / "pyproject.toml").is_file() and (repo / "tests").is_dir():
        return "python -m unittest discover -s tests"
    return None


def plan_text(task, slug, base, size, risk, work, tags, build, done):
    effort = [
        f"- Size: {size}",
        f"- Risk: {risk}",
        "- Files: 1-2",
        f"- Work: {work}",
    ]
    if tags:
        effort.append(f"- Tags: {', '.join(tags)}")
    if build is not None:
        effort.append(f"- Build: {build}")
    effort.append("- Reason: quick task, size from --size or default S")
    items = list(done) if done else [task]
    if build is not None:
        items.append(f"{build} passes")
    checklist = [f"{index}. {item}" for index, item in enumerate(items, 1)]
    return "\n".join([
        f"# Plan: {slug}",
        "",
        f"**Goal**: {task}",
        "",
        f"**Base**: `{base}`",
        "",
        "## Steps",
        ("Implement the Goal with the smallest change; reuse existing helpers and patterns; "
         "build before committing; commit with a one-line message and no co-author or AI attribution line."),
        "",
        "## Out of scope",
        "Anything the Goal does not ask for; no refactors or new dependencies.",
        "",
        "## Decisions",
        "- none",
        "",
        "## Effort",
        *effort,
        "",
        "## Done checklist",
        *checklist,
        "",
    ])


def quick_size(value):
    size = value.upper()
    if size not in QUICK_SIZES:
        raise argparse.ArgumentTypeError(
            f"invalid size {value!r} (choose from {', '.join(QUICK_SIZES)}); write a handoff plan for L/XL work"
        )
    return size


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("task", help="one-line self-contained task")
    parser.add_argument("--repo", metavar="PATH", help="git repository path (default: current folder)")
    parser.add_argument("--base", metavar="REF", help="base git ref (default: current branch)")
    parser.add_argument("--size", type=quick_size, choices=QUICK_SIZES, default="S", metavar="S|M",
                        help="task size S or M; write a handoff plan for L/XL work")
    parser.add_argument("--tags", help="comma-separated tags (overrides auto-detection)")
    parser.add_argument("--build", help="build command (overrides auto-detection)")
    parser.add_argument("--done", action="append", default=[], metavar="ITEM",
                        help="Done checklist item (may be repeated)")
    parser.add_argument("--target", help="force <cli>:<model> (scored as forced)")
    parser.add_argument("--dry-run", action="store_true", help="stop before starting the implementer model")
    args = parser.parse_args()

    task = args.task.strip()
    slug = slugify(task)
    repo = Path(git(["rev-parse", "--show-toplevel"], Path(args.repo or ".")).strip())
    base = args.base or git(["rev-parse", "--abbrev-ref", "HEAD"], repo).strip()
    if base == "HEAD":
        sys.exit("pass --base: HEAD is detached")
    slug = unique_slug(repo, slug)
    risk = guess_risk(task)
    work = guess_work(task)
    tags = ([t.strip().lower() for t in args.tags.split(",") if t.strip()]
            if args.tags is not None else detect_tags(repo))
    build = (args.build.strip() or None) if args.build is not None else detect_build(repo)

    ensure_plans_excluded(repo)
    plan = repo / ".plans" / f"{slug}.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(plan_text(task, slug, base, args.size, risk, work, tags, build, args.done),
                    encoding="utf-8", newline="")
    print(plan, flush=True)

    cmd = [
        sys.executable,
        str(Path(__file__).with_name("pipeline.py")),
        str(plan),
        "--base",
        base,
        *(["--target", args.target] if args.target else []),
        *(["--dry-run"] if args.dry_run else []),
    ]
    sys.exit(subprocess.run(cmd).returncode)


if __name__ == "__main__":
    main()
