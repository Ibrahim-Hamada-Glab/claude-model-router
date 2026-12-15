"""Per-repo learnings loop: capture one structured record per code-changing task, recall the best ones.

  python learn.py add <repo> --type T --summary S --approach A --outcome O --worked W --failed F
                    --confidence C [--tags a,b] [--supersedes ID]
  python learn.py recall <repo> [--type T] [--tags a,b]
                                               top records (<= ~500 tokens) for the next task; with --tags,
                                               free slots are filled by confirmed sibling-repo records sharing a tag
  python learn.py confirm <repo> <id>          mark a record as confirmed by the user
  python learn.py hit <repo> <id> --note N     a recalled record changed what you did (logged per repo)
  python learn.py stats <repo>                 failure rate per task type (flags > 40%), and per record:
                                               times recalled vs times used, with never-used prune candidates
  python learn.py skip                         nothing worth recording this task
  python learn.py stop-hook                    Stop hook: ask for a record after code-changing or investigation turns

Records live in <main worktree>/.learnings/learnings.jsonl, excluded from git via .git/info/exclude.
Every recall is logged to .learnings/recall-log.jsonl and every hit to .learnings/hits.jsonl (same folder).
"""
import argparse
import datetime
import glob
import json
import os
import subprocess
import sys
import traceback
import uuid

TASK_TYPES = ["bugfix", "feature", "refactor", "migration", "test", "perf", "review", "pr", "investigation", "config"]
OUTCOMES = ["success", "partial", "failure"]
MAX_FIELD_CHARS = 200
RECALL_LIMIT = 5
DECAY_PER_PERIOD = 0.9
DECAY_PERIOD_DAYS = 30
CONFIRMED_BOOST = 1.5
FAILURE_ALERT_RATIO = 0.4
STATS_RECENT = 10
STATS_MIN_SAMPLE = 5
LEARN_DIR = ".learnings"
LEARN_FILE = "learnings.jsonl"
RECALL_LOG_FILE = "recall-log.jsonl"
HIT_LOG_FILE = "hits.jsonl"
PRUNE_MIN_RECALLS = 3
INDEX_LIMIT = 10  # titles of records not shown, listed after a recall
INDEX_SUMMARY_CHARS = 50
MAX_ANCHOR_FILES = 5
STALE_PENALTY = 0.5  # rank factor for a record whose anchored files no longer match the content it was written for
EDIT_TOOLS = {"Edit", "Write", "NotebookEdit"}
SCRATCH_MARKER = "/temp/claude/"  # session scratchpads live under %TEMP%/claude/<id>/
ERROR_LOG = os.path.join(os.path.expanduser("~"), ".claude", "hooks", "state", "learn-errors.log")

# This script's own path (forward slashes), so the stop-hook instructions work wherever it is installed
SELF = os.path.abspath(__file__).replace("\\", "/")

STOP_REASON = (
    "Learnings loop: this turn changed code or investigated a repo. Before finishing, run ONE command:\n"
    f'  python "{SELF}" add "<repo path>" --type <' + "|".join(TASK_TYPES) + "> "
    '--summary "<task, 1 line>" --approach "<what you did>" --outcome <success|partial|failure> '
    '--worked "<concrete thing that worked>" --failed "<concrete mistake/dead end, or none>" '
    "--confidence <0-1> [--tags a,b] [--supersedes <id of a recalled record this replaces>] "
    '[--why "<why it worked or failed, so a later task can tell if it still applies>"] [--files <file> <file> ...]\n'
    "Be concrete (file/pattern/command), each field <= 200 chars. If the task taught nothing reusable, "
    f'run: python "{SELF}" skip\n'
    "After add, ask me to confirm it: Confirm learning <id>? (yes/no)"
)


def git(repo, *args):
    out = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True)
    return out.stdout.strip()


def store_path(repo):
    """Main worktree root, so all worktrees of a repo share one file; ensure it is git-excluded."""
    common = os.path.abspath(os.path.join(repo, git(repo, "rev-parse", "--git-common-dir")))
    root = os.path.dirname(common)
    exclude = os.path.join(common, "info", "exclude")
    os.makedirs(os.path.dirname(exclude), exist_ok=True)
    existing = open(exclude, encoding="utf-8").read() if os.path.exists(exclude) else ""
    if LEARN_DIR + "/" not in existing.splitlines():
        with open(exclude, "a", encoding="utf-8") as f:
            f.write(("" if existing.endswith("\n") or not existing else "\n") + LEARN_DIR + "/\n")
    os.makedirs(os.path.join(root, LEARN_DIR), exist_ok=True)
    return os.path.join(root, LEARN_DIR, LEARN_FILE)


def load(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def sibling_file(path, name):
    return os.path.join(os.path.dirname(path), name)


def append(path, entry):
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def save_all(path, records):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def clip(text):
    text = " ".join((text or "").split())
    if len(text) > MAX_FIELD_CHARS:
        sys.exit(f"Field too long ({len(text)} > {MAX_FIELD_CHARS} chars): {text[:60]}...")
    return text


def effective_confidence(r, now):
    age_days = (now - datetime.datetime.fromisoformat(r["ts"])).days
    score = r["confidence"] * DECAY_PER_PERIOD ** (age_days / DECAY_PERIOD_DAYS)
    return score * (CONFIRMED_BOOST if r.get("human_confirmed") else 1)


def live(records):
    superseded = {r["supersedes_id"] for r in records if r.get("supersedes_id")}
    return [r for r in records if r["id"] not in superseded]


def git_text(repo, *args):
    """git stdout decoded as UTF-8 (paths can be non-ASCII); raises CalledProcessError on failure."""
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", check=True).stdout


def on_disk_case(root, relative):
    """The path as spelled on disk, so a miscased name typed on a case-insensitive file system
    still matches git's listing; each part keeps its typed spelling when the folder lists no match."""
    parts, folder = [], root
    for part in relative.split("/"):
        names = os.listdir(folder) if os.path.isdir(folder) else []
        part = part if part in names else next((n for n in names if n.lower() == part.lower()), part)
        parts.append(part)
        folder = os.path.join(folder, part)
    return "/".join(parts)


def anchors_for(repo, files):
    """Content hash of each named repo file as it is now, keyed by its repo-relative path. Hashing the content
    (not the commit time) keeps a record fresh through its own later commit and squash or rebase merges.
    Paths outside the repo or not on disk are skipped with a warning."""
    root = os.path.abspath(git(repo, "rev-parse", "--show-toplevel"))
    kept = []
    for name in files:
        full = os.path.abspath(os.path.join(root, name))
        inside = os.path.normcase(full).startswith(os.path.normcase(root) + os.sep)
        relative = on_disk_case(root, os.path.relpath(full, root).replace(os.sep, "/")) if inside else None
        if not inside or not os.path.isfile(full):
            print(f"warning: --files {name} is not a file in the repo; not anchored", file=sys.stderr)
        elif relative not in kept:
            kept.append(relative)
    kept = kept[:MAX_ANCHOR_FILES]
    if not kept:
        return {}
    return dict(zip(kept, git_text(root, "hash-object", "--", *kept).split()))


LEGACY_COMMIT_MARK = "@@"


def stale_ids(repo, records):
    """Ids of records whose anchored files differ from (or are gone in) HEAD, from one git call.
    A git failure skips the check instead of breaking recall."""
    anchored = [r for r in records if r.get("anchors")]
    try:
        stale = legacy_stale_ids(repo, records)
        if not anchored:
            return stale
        tree = git_text(repo, "ls-tree", "-r", "-z", "--full-tree", "HEAD")
    except (subprocess.CalledProcessError, OSError) as e:
        print(f"warning: stale check skipped: {e}", file=sys.stderr)
        return set()
    current = {}
    for entry in filter(None, tree.split("\0")):
        meta, path = entry.split("\t", 1)
        current[path] = meta.split()[2]
    return stale | {r["id"] for r in anchored if any(current.get(p) != h for p, h in r["anchors"].items())}


def legacy_stale_ids(repo, records):
    """Records from 0.27.0 name files without content hashes: stale when one of them has a commit after the record,
    read from one git log call. Kept only for those records; new ones use anchors."""
    legacy = [r for r in records if r.get("files") and not r.get("anchors")]
    if not legacy:
        return set()
    since = min(r["ts"] for r in legacy)
    log = git_text(repo, "log", f"--since={since}", f"--format={LEGACY_COMMIT_MARK}%ct", "--name-only", "HEAD")
    last_change, when = {}, 0
    for line in log.splitlines():
        if line.startswith(LEGACY_COMMIT_MARK):
            when = int(line[len(LEGACY_COMMIT_MARK):])
        elif line:
            last_change[line] = max(last_change.get(line, 0), when)
    return {r["id"] for r in legacy
            if any(last_change.get(f, 0) > datetime.datetime.fromisoformat(r["ts"]).timestamp() for f in r["files"])}


def cmd_add(a):
    if not 0 <= a.confidence <= 1:
        sys.exit("--confidence must be between 0 and 1")
    path = store_path(a.repo)
    records = load(path)
    if a.supersedes and a.supersedes not in {r["id"] for r in records}:
        sys.exit(f"--supersedes id not found: {a.supersedes}")
    record = {
        "id": uuid.uuid4().hex[:8],
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "task_type": a.type,
        "summary": clip(a.summary),
        "approach": clip(a.approach),
        "outcome": a.outcome,
        "what_worked": clip(a.worked),
        "what_failed": clip(a.failed),
        "confidence": a.confidence,
        "tags": [t.strip() for t in (a.tags or "").split(",") if t.strip()],
        "supersedes_id": a.supersedes,
        "human_confirmed": False,
        "why": clip(a.why) or None,
        "anchors": anchors_for(a.repo, a.files or []),
    }
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(f"Recorded {record['id']} in {path}")


def sibling_matches(own_path, tags, task_type, now, limit):
    """Confirmed records from other repos next to this one that share at least one tag."""
    repos_dir = os.path.dirname(os.path.dirname(os.path.dirname(own_path)))
    pattern = os.path.join(repos_dir, "*", LEARN_DIR, LEARN_FILE)
    found = []
    for path in glob.glob(pattern):
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(own_path)):
            continue
        repo_name = os.path.basename(os.path.dirname(os.path.dirname(path)))
        for r in live(load(path)):
            overlap = len(tags & set(r.get("tags") or []))
            if r.get("human_confirmed") and overlap and (not task_type or r["task_type"] == task_type):
                found.append((overlap, effective_confidence(r, now), repo_name, r))
    found.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [(repo_name, r) for _, _, repo_name, r in found[:limit]]


def cmd_recall(a):
    path = store_path(a.repo)
    now = datetime.datetime.now()
    records = live(load(path))
    if a.type:
        records = [r for r in records if r["task_type"] == a.type]
    tags = {t.strip() for t in (a.tags or "").split(",") if t.strip()}
    stale = stale_ids(a.repo, records)

    def rank(r):
        """Tag overlap first, so a task gets the records about it; then confidence, halved when stale."""
        score = effective_confidence(r, now) * (STALE_PENALTY if r["id"] in stale else 1)
        return len(tags & set(r.get("tags") or [])), score

    ranked = sorted(records, key=rank, reverse=True)
    top = ranked[:RECALL_LIMIT]
    if not any(r["outcome"] == "failure" for r in top):
        failure = next((r for r in ranked if r["outcome"] == "failure"), None)
        if failure:
            top = top[: RECALL_LIMIT - 1] + [failure]
    borrowed = sibling_matches(path, tags, a.type, now, RECALL_LIMIT - len(top)) if tags and len(top) < RECALL_LIMIT else []
    if not top and not borrowed:
        print("No learnings yet for this repo" + (f" ({a.type})." if a.type else "."))
        return
    print("## Past learnings (guidance, not rules)")
    entries = [(None, r) for r in top] + borrowed
    append(sibling_file(path, RECALL_LOG_FILE), {
        "ts": now.isoformat(timespec="seconds"), "type": a.type, "tags": sorted(tags),
        "ids": [{"id": r["id"], "from": repo_name} for repo_name, r in entries]})
    for repo_name, r in entries:
        mark = " [confirmed]" if r.get("human_confirmed") else ""
        origin = f" [from {repo_name}]" if repo_name else ""
        stale_mark = " [possibly stale: its files changed since]" if not repo_name and r["id"] in stale else ""
        print(f"- {r['id']} {r['task_type']}/{r['outcome']}{mark}{stale_mark}{origin}: {r['summary']}")
        print(f"  worked: {r['what_worked']} | failed: {r['what_failed']}")
        if r.get("why"):
            print(f"  why: {r['why']}")
    others = [r for r in ranked if r not in top][:INDEX_LIMIT]
    if others:
        print(f"Other records, not shown (full text in {path}): "
              + "; ".join(f"{r['id']} {r['summary'][:INDEX_SUMMARY_CHARS]}" for r in others))


def cmd_confirm(a):
    path = store_path(a.repo)
    records = load(path)
    match = [r for r in records if r["id"] == a.id]
    if not match:
        sys.exit(f"id not found: {a.id}")
    match[0]["human_confirmed"] = True
    save_all(path, records)
    print(f"Confirmed {a.id}")


def cmd_hit(a):
    path = store_path(a.repo)
    recalled = {e["id"]: e.get("from") for entry in load(sibling_file(path, RECALL_LOG_FILE)) for e in entry["ids"]}
    local = {r["id"] for r in load(path)}
    if a.id not in local and a.id not in recalled:
        sys.exit(f"id not found in this repo's records or recall log: {a.id}")
    append(sibling_file(path, HIT_LOG_FILE), {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"), "id": a.id,
        "from": None if a.id in local else recalled.get(a.id), "note": clip(a.note)})
    print(f"Hit logged for {a.id}")


def usage_report(path):
    recalls, hits = {}, {}
    for entry in load(sibling_file(path, RECALL_LOG_FILE)):
        for e in entry["ids"]:
            recalls[e["id"]] = recalls.get(e["id"], 0) + 1
    for h in load(sibling_file(path, HIT_LOG_FILE)):
        hits[h["id"]] = hits.get(h["id"], 0) + 1
    if not recalls and not hits:
        print("\nNo recalls logged yet.")
        return
    summaries = {r["id"]: r["summary"] for r in load(path)}
    print("\nRecord usage (recalled / used):")
    ids = sorted(set(recalls) | set(hits), key=lambda i: (-hits.get(i, 0), -recalls.get(i, 0)))
    for i in ids:
        print(f"  {i}  {recalls.get(i, 0):3} / {hits.get(i, 0):<3} {summaries.get(i, '[sibling repo record]')[:90]}")
    total_recalls, total_hits = sum(recalls.values()), sum(hits.values())
    print(f"Totals: {total_recalls} records shown, {total_hits} used ({total_hits / total_recalls:.0%} hit rate)" if total_recalls
          else f"Totals: {total_hits} used")
    prune = [i for i in ids if recalls.get(i, 0) >= PRUNE_MIN_RECALLS and not hits.get(i)]
    if prune:
        print(f"Never used after {PRUNE_MIN_RECALLS}+ recalls (prune candidates): " + ", ".join(prune))


def cmd_stats(a):
    path = store_path(a.repo)
    records = live(load(path))
    by_type = {}
    for r in sorted(records, key=lambda r: r["ts"]):
        by_type.setdefault(r["task_type"], []).append(r)
    if not by_type:
        print("No learnings yet.")
        return
    for task_type, items in sorted(by_type.items()):
        recent = items[-STATS_RECENT:]
        ratio = sum(r["outcome"] == "failure" for r in recent) / len(recent)
        if len(recent) < STATS_MIN_SAMPLE:
            flag = f"  (too few to judge, need {STATS_MIN_SAMPLE})"
        elif ratio > FAILURE_ALERT_RATIO:
            flag = "  <-- fix the skill/rule, not more notes"
        else:
            flag = ""
        print(f"{task_type:14} total={len(items):3} recent_failure={ratio:.0%}{flag}")
    usage_report(path)


def current_turn(transcript_path):
    """Entries after the last real user prompt (not a tool result)."""
    with open(transcript_path, encoding="utf-8") as f:
        entries = [json.loads(line) for line in f if line.strip()]
    for i in range(len(entries) - 1, -1, -1):
        e = entries[i]
        if e.get("type") != "user":
            continue
        content = e.get("message", {}).get("content")
        if isinstance(content, str) or (
            isinstance(content, list) and not any(c.get("type") == "tool_result" for c in content)
        ):
            return entries[i + 1:]
    return entries


def tool_uses(entries):
    for e in entries:
        if e.get("type") != "assistant":
            continue
        for c in e.get("message", {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_use":
                yield c.get("name"), c.get("input") or {}


def cmd_stop_hook(_):
    if os.environ.get("MODEL_ROUTER_HEADLESS"):
        return
    try:
        data = json.load(sys.stdin)
        if data.get("stop_hook_active"):
            return
        needs_record = recorded = False
        for name, inp in tool_uses(current_turn(data["transcript_path"])):
            command = inp.get("command", "") if name in ("Bash", "PowerShell") else ""
            if "learn.py add" in command or "learn.py skip" in command:
                recorded = True
            path = (inp.get("file_path") or inp.get("notebook_path") or "").replace("\\", "/").lower()
            repo_edit = name in EDIT_TOOLS and SCRATCH_MARKER not in path
            if repo_edit or command.lstrip().startswith("git commit") or "learn.py recall" in command:
                needs_record = True
        if needs_record and not recorded:
            print(json.dumps({"decision": "block", "reason": STOP_REASON}))
    except Exception:
        os.makedirs(os.path.dirname(ERROR_LOG), exist_ok=True)
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(datetime.datetime.now().isoformat() + "\n" + traceback.format_exc() + "\n")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add")
    add.add_argument("repo")
    add.add_argument("--type", required=True, choices=TASK_TYPES)
    add.add_argument("--summary", required=True)
    add.add_argument("--approach", required=True)
    add.add_argument("--outcome", required=True, choices=OUTCOMES)
    add.add_argument("--worked", required=True)
    add.add_argument("--failed", required=True)
    add.add_argument("--confidence", required=True, type=float)
    add.add_argument("--tags")
    add.add_argument("--supersedes")
    add.add_argument("--why", help="why it worked or failed (<= 200 chars)")
    add.add_argument("--files", nargs="+", help=f"repo files the record is about (first {MAX_ANCHOR_FILES} kept)")
    recall = sub.add_parser("recall")
    recall.add_argument("repo")
    recall.add_argument("--type", choices=TASK_TYPES)
    recall.add_argument("--tags", help="comma list; fills free slots with confirmed sibling-repo records sharing a tag")
    confirm = sub.add_parser("confirm")
    confirm.add_argument("repo")
    confirm.add_argument("id")
    hit = sub.add_parser("hit")
    hit.add_argument("repo")
    hit.add_argument("id")
    hit.add_argument("--note", required=True, help="what the record saved, e.g. skipped re-reading X")
    stats = sub.add_parser("stats")
    stats.add_argument("repo")
    sub.add_parser("skip")
    sub.add_parser("stop-hook")
    a = p.parse_args()
    handlers = {"add": cmd_add, "recall": cmd_recall, "confirm": cmd_confirm, "hit": cmd_hit, "stats": cmd_stats,
                "skip": lambda _: print("Skipped: nothing reusable this task."), "stop-hook": cmd_stop_hook}
    handlers[a.cmd](a)


if __name__ == "__main__":
    main()
