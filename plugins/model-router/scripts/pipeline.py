"""Hands-off run of an approved plan: doctor, route, worktree, headless implementer, build, review, score.

Usage: pipeline.py <plan.md> --base <ref> [--dry-run]

Runs pre-flight checks (route.py doctor), creates ../<repo>-<task> on branch <branchPrefix><task> from <base>,
copies the plan (plus confirmed past learnings and matching memory decisions) into its .plans/, and runs the routed model headless there
(it must commit its work). Setup failures (sign-in, quota, permission denials, missing CLI) are not scored:
the run is reset and retried once on the size's fallback target. Then review.py round 0 builds and reviews.
--dry-run stops after creating the worktree and printing the implementer command.
Merging the branch back is left to the user.
"""
import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from datetime import datetime
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import container  # noqa: E402
import tips  # noqa: E402
from notify import notify  # noqa: E402
from review import MAX_FIX_ROUNDS, git, run_review  # noqa: E402
from learn import MAX_ANCHOR_FILES  # noqa: E402
# The user's post-commit review hook and the plugin's learn.py stop hook must do nothing inside implementer runs
HEADLESS_ENV = {"CLAUDE_CODE_REVIEW_ACTIVE": "1", "MODEL_ROUTER_HEADLESS": "1"}
from route import RUNNING, run_key_for_plan, write_run_status, LEARNINGS_HEADER, claude_env, doctor, load_config, parse_target, plan_info, record_score, repo_name, route_plan, set_routing_fields  # noqa: E402

PLANS_EXCLUDE = ".plans/"
LEARN = Path(__file__).resolve().with_name("learn.py")
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
MEMORY_HEADER = "## Decisions from memory (auto-matched)"
# Only decisions and user guidance; user profile and reference memories are not instructions for an implementer
MEMORY_TYPES = {"project", "feedback"}
MEMORY_MAX_CHARS = 1500
MEMORY_BODY_CHARS = 400
MEMORY_DESCRIPTION_CHARS = 300
# Frontmatter is the block between a first line of `---` and the next line that is only `---`
FRONTMATTER_RE = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)(.*)\Z", re.S)
MIN_WORD_LEN = 3
WORK_TO_TYPE = {"bugfix": "bugfix", "refactor": "refactor", "feature": "feature", "boilerplate": "feature"}
FIELD_LIMIT = 200
AUTH_MARKERS = ("oauth", "not logged in", "login required", "please log in", "please sign in", "unauthenticated",
                "unauthorized", "invalid api key", "authentication failed", "authentication_error")
QUOTA_MARKERS = ("quota", "rate limit", "rate_limit", "resource_exhausted", "usage limit", "limit reached",
                 "too many requests", "overloaded")
# Tool parameters worth showing in a live progress line, first match wins
STEP_DETAIL_KEYS = ("CommandLine", "command", "TargetFile", "AbsolutePath", "FilePath", "file_path", "path", "Query",
                    "pattern")
STEP_DETAIL_LIMIT = 120
# Once the output is an event stream, only this many last lines are kept (tool results make the stream large)
STREAM_TAIL_LINES = 200
# agy exits 0 and reports a blocked tool only in the model's reply; the phrase is agy's own error text
HOOK_DENIAL_MARKERS = ("denied by pre-tool hook",)


def learn(*args):
    """Run the bundled learn.py; return its stdout, or "" when it fails (learnings never block the pipeline)."""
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


def words(text):
    return {w for w in re.split(r"[^a-z0-9]+", text.lower()) if len(w) >= MIN_WORD_LEN}


def memory_dirs(repo):
    """Claude's memory folders for the repo and every parent folder Claude was opened in (shared decisions
    usually live in the parent, e.g. D:/Softec Projects)."""
    candidates = (CLAUDE_PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", str(folder)) / "memory" for folder in [repo, *repo.parents])
    return [candidate for candidate in candidates if candidate.is_dir()]


def read_memory(path):
    """name, description, type and body of a memory file; None when it is unreadable or has no frontmatter."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        # The worktree already exists: a bad memory file must not abort the run and strand it
        print(f"warning: skipping memory {path.name}: {e}", file=sys.stderr)
        return None
    match = FRONTMATTER_RE.match(text.replace("\r\n", "\n"))
    if not match:
        return None
    fields = dict(re.findall(r"^\s*(name|description|type):\s*(.+?)\s*$", match.group(1), re.M))
    if "name" not in fields:
        return None
    return {"name": fields["name"].strip("\"'"), "description": fields.get("description", "").strip("\"'"),
            "type": fields.get("type", ""), "body": match.group(2).strip()}


def matching_memories(folders, keywords, plan_text):
    """Decision memories sharing a keyword with the task, best match first, skipping ones the plan already cites
    (as `name` in backticks). The same name in several folders counts once; the closest folder wins."""
    scored, seen = [], set()
    for path in (p for folder in folders for p in sorted(folder.glob("*.md"))):
        memory = read_memory(path)
        if not memory or memory["name"] in seen:
            continue
        seen.add(memory["name"])
        if memory["type"] not in MEMORY_TYPES or f"`{memory['name']}`" in plan_text:
            continue
        hits = len(keywords & words(f"{memory['name']} {memory['description']}"))
        if hits:
            scored.append((-hits, memory["name"], memory))
    return [memory for _, _, memory in sorted(scored, key=lambda item: item[:2])]


def add_memory_decisions(repo, plan, tags):
    """Backup for the plan's own Decisions section: append matching memory decisions, capped in size."""
    folders = memory_dirs(repo)
    if not folders:
        return
    plan_text = plan.read_text(encoding="utf-8-sig")
    lines, used = [], 0
    for memory in matching_memories(folders, words(" ".join([repo.name, *tags])), plan_text):
        entry = (f"- `{memory['name']}`: {memory['description'][:MEMORY_DESCRIPTION_CHARS]}\n"
                 f"  {memory['body'][:MEMORY_BODY_CHARS]}\n")
        if used + len(entry) > MEMORY_MAX_CHARS:
            continue  # a smaller, lower-ranked match may still fit
        lines.append(entry)
        used += len(entry)
    if lines:
        with plan.open("a", encoding="utf-8", newline="") as f:
            f.write(f"\n\n{MEMORY_HEADER}\nDecisions already taken with the user that may apply; follow them "
                    f"unless the plan says otherwise:\n\n{''.join(lines)}")


# Every implementer prompt ends with this, so what the model worked out mid-run reaches the run's learning record
LEARNED_ASK = (" End your final message with one line starting 'Learned:' and one concrete thing a later task in this"
               " repo should know (a command, a trap, a pattern), or 'Learned: none'.")
# Same-line spaces only ([ \t]), so a bare 'Learned:' never takes the next line as its lesson
LEARNED_RE = re.compile(r"^[ \t>#*-]*learned[ \t*]*:[ \t*]*(.*?)[ \t]*$", re.I | re.M)
# No lesson: none / N/A / nothing followed by a comma, semicolon, period, opening bracket, dash, "new" or the end
# ("None - trivial", "nothing new", "N/A, small task"). Any other follower keeps it as a lesson:
# "Nothing in CI runs lint", "`None` and '' are falsy", "Nothing's cached", "None/null", "N/A: config not read".
NO_LESSON_RE = re.compile(r"^(none|n/?a|nothing)(\s*[,;.(\-\u2013\u2014]|\s+new\b|$)", re.I)
NO_LESSON_WRAP = "`'\"_* "


def pipeline_prompt(cfg, key, **values):
    return cfg["pipeline"][key].format(**values) + LEARNED_ASK


def learned_line(response):
    """The last 'Learned:' line of an implementer's final message, or None (missing or 'none')."""
    found = LEARNED_RE.findall(response or "")
    # Only bold markers and one final period go; backticks and underscores stay (inline code, __init__)
    note = found[-1].strip(" *") if found else ""
    note = note[:-1] if note.endswith(".") and not note.endswith("..") else note
    return None if not note or NO_LESSON_RE.match(note.strip(NO_LESSON_WRAP)) else note


def record_learning(repo, info, outcome, worked, failed, approach, learned=None, files=None):
    summary = f"{info['planned_size']} {info['work'] or 'task'} plan implemented by {info['model']} via pipeline"
    if learned:  # the implementer's own lesson is the reusable part; the run facts move to the approach
        summary, approach = learned, f"{summary}; {approach}"
    tags = ",".join([*info["tags"], "model-router"])
    print(learn("add", str(repo), "--type", WORK_TO_TYPE.get(info["work"], "feature"),
                "--summary", summary[:FIELD_LIMIT], "--approach", approach[:FIELD_LIMIT], "--outcome", outcome,
                "--worked", worked[:FIELD_LIMIT], "--failed", failed[:FIELD_LIMIT], "--confidence", "0.6",
                "--tags", tags, *(["--files", *files[:MAX_ANCHOR_FILES]] if files else [])))


def most_changed_files(base, cwd):
    """Files changed since base, most changed lines first (binary files count 0). NUL-separated output keeps
    paths with spaces or commas whole; a rename counts under its new path."""
    tokens = git(["diff", "-z", "--numstat", f"{base}...HEAD"], cwd).split("\0")
    changed, i = [], 0
    while i < len(tokens):
        parts = tokens[i].split("\t")
        if len(parts) != 3:
            i += 1
            continue
        added, deleted, path = parts
        if path:
            i += 1
        else:  # rename: the old and new paths follow as their own tokens
            path = tokens[i + 2] if i + 2 < len(tokens) else ""
            i += 3
        if path:
            changed.append(((int(added) if added.isdigit() else 0) + (int(deleted) if deleted.isdigit() else 0), path))
    return [path for _, path in sorted(changed, key=lambda item: -item[0])]


def ensure_plans_excluded(repo):
    common = Path(git(["rev-parse", "--git-common-dir"], repo).strip())
    exclude = (common if common.is_absolute() else repo / common) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if PLANS_EXCLUDE not in current.split():
        with exclude.open("a", encoding="utf-8") as f:
            f.write(("" if current.endswith("\n") or not current else "\n") + PLANS_EXCLUDE + "\n")


# Lean implementer flags from routing.json (no MCP servers, no skills); a plan with '- Needs: mcp' runs without them
LEAN_IMPLEMENTER_FLAGS = ("--strict-mcp-config", "--disable-slash-commands")
KNOWN_NEEDS = ("mcp",)


def with_mcp(cfg):
    """Config whose headless claude command keeps MCP servers and skills."""
    headless = {**cfg["headless"], "claude": [p for p in cfg["headless"]["claude"] if p not in LEAN_IMPLEMENTER_FLAGS]}
    return {**cfg, "headless": headless}


def implementer_argv(cfg, target, prompt):
    """Headless command for a target, or None when its CLI is not installed."""
    argv = [part.format(model=target["model"], prompt=prompt) for part in cfg["headless"][target["cli"]]]
    found = shutil.which(os.environ.get(f"{argv[0].upper()}_BIN", argv[0]))
    return [found, *argv[1:]] if found else None


def container_enabled(cfg):
    return bool((cfg.get("container") or {}).get("enabled"))


def agy_container_argv(cfg, target, prompt, worktree, name):
    raw = [part.format(model=target["model"], prompt=prompt) for part in cfg["headless"]["agy"]]
    return container.wrap_argv(cfg, raw, worktree, name)


def run_agy_container(cfg, target, worktree, task, round_number, prompt, label, commit_message):
    """Run agy inside the Docker container, always stopping the container and committing edits on the host.
    Returns (run_dict, None), or (None, unavailable_reason) when Docker/image/auth volume is not ready."""
    reason = container.docker_status(cfg)
    if reason:
        return None, reason
    name = container.container_name(task, round_number)
    argv = agy_container_argv(cfg, target, prompt, worktree, name)
    print(f"{label}: " + " ".join(argv))
    try:
        run = run_implementer(cfg, argv, worktree)
    finally:
        container.stop(name)
    if not run["timeout"]:
        container.commit_all(worktree, commit_message)
    return run, None


def step_line(step):
    """One progress line for a finished agy tool step, or None for other steps."""
    if step.get("state") != "DONE" or step.get("step_type") != "tool":
        return None
    seconds = step.get("duration_seconds")
    took = f" ({seconds:.0f}s)" if isinstance(seconds, (int, float)) else ""
    return progress_line(step.get("tool_name"), (step.get("tool_info") or {}).get("parameters"), took)


def progress_line(tool, params, suffix=""):
    """One '[implementer]' line naming the tool and its most telling parameter."""
    params = params if isinstance(params, dict) else {}
    detail = next((str(params[key]) for key in STEP_DETAIL_KEYS if params.get(key)), "")
    return f"  [implementer] {tool or 'tool'} {detail[:STEP_DETAIL_LIMIT]}{suffix}".rstrip()


def claude_tool_lines(event):
    """Progress lines for the tool calls in one Claude stream-json assistant message."""
    content = (event.get("message") or {}).get("content") or []
    return [progress_line(item.get("name"), item.get("input"))
            for item in content if isinstance(item, dict) and item.get("type") == "tool_use"]


STARTUP_USAGE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def startup_tokens(event):
    """Context size of the first model call (system prompt, tools, CLAUDE.md, plan) from a Claude assistant event."""
    usage = (event.get("message") or {}).get("usage") or {}
    return sum(usage.get(key) or 0 for key in STARTUP_USAGE_KEYS) or None


def read_output(stdout_lines):
    """Parse the CLI output: agy or Claude stream-json (one event per line, prints tool steps live) or one JSON object."""
    # Kept whole until a line parses as an event: a pretty-printed single JSON object needs every line for the fallback
    lines, data, startup = [], {}, None
    for line in stdout_lines:
        lines.append(line)
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if not isinstance(lines, deque):
            lines = deque(lines, maxlen=STREAM_TAIL_LINES)
        if event.get("event") == "step_update":
            progress = step_line(event.get("step_update") or {})
            if progress:
                print(progress, flush=True)
        elif event.get("event") == "result":
            data = event.get("result") or {}
        elif event.get("type") == "assistant":
            startup = startup or startup_tokens(event)
            for progress in claude_tool_lines(event):
                print(progress, flush=True)
        elif event.get("type") == "result":
            data = event
    stdout = "".join(lines)
    if not data:
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            data = {}
    data = data if isinstance(data, dict) else {}
    if startup:
        data["startup_tokens"] = startup
    return stdout, data


# Windows process rights needed to put the model in a job object
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
# After the tree is stopped the pipe closes at once; this only guards against a process that escaped the kill
READER_JOIN_SECONDS = 30


def open_job(process):
    """Windows: a job object holding the model, so its whole tree can be stopped even after the model exits.
    Processes started in the instant before the assignment are not in the job; taskkill /T covers those."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    handle = kernel32.OpenProcess(PROCESS_TERMINATE | PROCESS_SET_QUOTA, False, process.pid)
    assigned = bool(handle) and kernel32.AssignProcessToJobObject(job, handle)
    if handle:
        kernel32.CloseHandle(handle)
    if not assigned:
        kernel32.CloseHandle(job)
        return None
    return job


def close_job(job):
    if job:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle(job)


def kill_tree(process, job=None):
    """Stop the model and every process it started (builds, shells), even when the model already exited."""
    if job:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject(job, 1)
    if sys.platform == "win32":
        if process.poll() is None:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
    else:
        # The process group outlives its leader, so this reaches children left behind after the model exits
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()
    process.wait()


def run_implementer(cfg, argv, worktree, env=None):
    """Run the model, printing its tool steps as they finish; returns returncode, output, timing and parsed result."""
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stderr_file:
        # start_new_session gives the model its own process group on POSIX, so kill_tree reaches its children
        process = subprocess.Popen(argv, cwd=worktree, stdout=subprocess.PIPE, stderr=stderr_file, text=True,
                                   encoding="utf-8", errors="replace", env=env, start_new_session=True)
        job = open_job(process)
        timed_out = threading.Event()
        output = {}

        def read():
            try:
                output["stdout"], output["data"] = read_output(process.stdout)
            except Exception as e:  # re-raised on the main thread after cleanup
                output["error"] = e
                # Nothing reads the pipe any more: stop the model now instead of at the timeout
                kill_tree(process, job)

        def kill_on_timeout():
            # A run that already ended is a result, not a timeout
            if process.poll() is None:
                timed_out.set()
                kill_tree(process, job)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        watchdog = threading.Timer(cfg["pipeline"]["timeoutSeconds"], kill_on_timeout)
        watchdog.start()
        try:
            returncode = process.wait()
        finally:
            watchdog.cancel()
            watchdog.join()  # a timeout callback already running must finish before the job is closed
            # Leftover processes would keep editing the worktree and hold the output pipe open
            kill_tree(process, job)
            reader.join(READER_JOIN_SECONDS)
            close_job(job)
        if "error" in output:
            raise output["error"]
        if timed_out.is_set():
            return {"timeout": True}
        if reader.is_alive():
            print(f"warning: implementer output still open after {READER_JOIN_SECONDS}s; "
                  "a process outside its tree holds the pipe", file=sys.stderr)
        stdout, data = output.get("stdout", ""), output.get("data", {})
        stderr_file.seek(0)
        stderr = stderr_file.read().strip()
    usage = data.get("usage") or {}
    return {
        "timeout": False,
        "returncode": returncode,
        "stderr": stderr,
        "response": str(data.get("response") or data.get("result") or stdout[-2000:]),
        "data": data,
        "seconds": data.get("duration_seconds") or (data.get("duration_ms") or 0) / 1000 or None,
        "tokens": usage.get("total_tokens") or (usage.get("input_tokens", 0) + usage.get("output_tokens", 0)) or None,
        "startup_tokens": data.get("startup_tokens"),
    }


def setup_failure(run, commits):
    """Why a failed run is the environment's fault (not scored), or None for a genuine model failure."""
    if run["returncode"] == 0 and commits > 0:
        return None
    text = error_text(run).lower()
    if any(marker in text for marker in AUTH_MARKERS):
        return "sign-in"
    if any(marker in text for marker in QUOTA_MARKERS):
        return "quota"
    if commits == 0 and (run["data"].get("denied_actions") or run["data"].get("permission_denials")):
        return "permission denied"
    if commits == 0 and any(marker in (run["response"] or "").lower() for marker in HOOK_DENIAL_MARKERS):
        return "tool call denied by hook"
    return None


def error_text(run):
    """CLI error output only (stderr and structured error fields), never the model's own reply,
    so task wording such as "rate limit" or "unauthorized" cannot look like a setup failure."""
    data = run["data"]
    parts = [run["stderr"], str(data.get("error") or "")]
    if data.get("is_error") or (data.get("status") and data.get("status") != "SUCCESS"):
        parts.append(str(data.get("subtype") or data.get("status") or ""))
    return "\n".join(p for p in parts if p)


def reset_worktree(worktree, base):
    """Discard a failed attempt in the pipeline's own worktree (ignored .plans/ is kept)."""
    git(["reset", "--hard", base], worktree)
    git(["clean", "-fd"], worktree)


def last_line(run):
    return (run["stderr"] or run["response"].strip() or "no output").splitlines()[-1][:FIELD_LIMIT]


def escalated_target(cfg, worktree_plan, current, forced, dial=None):
    """Target for the last fix round: one size up, unless the model was forced or the size is already the top."""
    sizes = cfg["sizes"]
    if forced:
        print("escalation skipped: a forced model is never swapped")
        return current
    if plan_info(worktree_plan.read_text(encoding="utf-8-sig"))["routed_size"] == sizes[-1]:
        print(f"escalation skipped: already size {sizes[-1]}")
        return current
    return route_plan(worktree_plan, cfg, escalate=True, dial=dial)["target"]


def fix_round(cfg, worktree, worktree_plan, target, round_number, base, kind="fail", gate_failure=False):
    """One headless fix run by target, then a new review; None (after saying why) when the round cannot continue."""
    label = "bug-fix round" if kind == "bugs" else "fix round"
    prompt_key, container_key = ("bugFixPrompt", "containerBugFixPrompt") if kind == "bugs" else ("fixPrompt", "containerFixPrompt")
    task = worktree_plan.stem
    plan_rel = f".plans/{worktree_plan.name}"
    report = f".plans/{task}.review.md"
    head = git(["rev-parse", "HEAD"], worktree).strip()
    use_container = target["cli"] == "agy" and container_enabled(cfg)
    run = None
    if use_container:
        try_host_first = not container.host_auto_denied()
        if try_host_first:
            prompt = pipeline_prompt(cfg, prompt_key, plan=plan_rel, report=report)
            argv = implementer_argv(cfg, target, prompt)
            if argv:
                print(f"{label} {round_number}: " + " ".join(argv))
                run = run_implementer(cfg, argv, worktree)
                if not run["timeout"]:
                    commits = int(git(["rev-list", "--count", f"{head}..HEAD"], worktree).strip())
                    if setup_failure(run, commits) in container.AUTO_DENIAL_REASONS:
                        print(f"{label} {round_number}: agy host --mode auto denied ({last_line(run)}); "
                              + container.note_host_auto_denial(run))
                        reset_worktree(worktree, head)
                        run = None
        if run is None:
            c_prompt = pipeline_prompt(cfg, container_key, plan=plan_rel, report=report)
            commit_msg = f"{task}: {label} {round_number} by agy/{target['model']} (container)"
            run, unavailable = run_agy_container(cfg, target, worktree, task, round_number,
                                                 c_prompt, f"{label} {round_number}", commit_msg)
            if unavailable:
                print(f"{label} {round_number} stopped: agy container unavailable ({unavailable})")
                return None
    else:
        prompt = pipeline_prompt(cfg, prompt_key, plan=plan_rel, report=report)
        argv = implementer_argv(cfg, target, prompt)
        if not argv:
            print(f"{label} {round_number} stopped: {target['cli']} CLI not installed")
            return None
        print(f"{label} {round_number}: " + " ".join(argv))
        run = run_implementer(cfg, argv, worktree, claude_env(**HEADLESS_ENV) if target["cli"] == "claude" else None)
    if run["timeout"]:
        print(f"{label} {round_number} timed out after {cfg['pipeline']['timeoutSeconds']}s")
        return None
    commits = int(git(["rev-list", "--count", f"{head}..HEAD"], worktree).strip())
    problem = setup_failure(run, commits)
    if problem:
        print(f"{label} {round_number} stopped, setup failure: {problem} ({last_line(run)})")
        return None
    # Uncommitted edits would be what the gates test, while HEAD (what gets reviewed and merged) still fails
    if run["returncode"] == 0 and commits == 0 and gate_failure and not git(["status", "--porcelain"], worktree).strip():
        # After a build/test gate failure the model may rightly find nothing to fix (the failures were already on the
        # base): check the gates again instead of stopping, so the review still runs
        print(f"{label} {round_number}: no new commits after a gate failure; checking the gates again")
    elif run["returncode"] != 0 or commits == 0:
        print(f"{label} {round_number} stopped: exit {run['returncode']}, {commits} new commits ({last_line(run)})")
        return None
    review = run_review(worktree_plan, base, round_number, **({"score": False} if kind == "bugs" else {}))
    return {**review, "learned": learned_line(run["response"])}


def main():
    # Progress lines carry paths and commands from the model; a piped Windows console must not fail on them
    # line_buffering: progress reaches a redirected output file (background runs) as it happens
    sys.stdout.reconfigure(errors="replace", line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("plan")
    parser.add_argument("--base", required=True, help="branch/commit the work starts from (the plan's Base)")
    parser.add_argument("--dry-run", action="store_true", help="stop before starting the model")
    parser.add_argument("--target", help="force <cli>:<model>, e.g. claude:claude-opus-5-5 (scored as forced, no fallback)")
    parser.add_argument("--dial", help="quality/cost dial: quality, balanced, save, or 0.0-1.0")
    args = parser.parse_args()

    cfg = load_config()
    task = Path(args.plan).stem
    key = run_key_for_plan(args.plan)
    set_status(key, task=task, plan=str(Path(args.plan).resolve()), pid=os.getpid(), status=RUNNING,
               started=datetime.now().isoformat(timespec="seconds"), result=None, ended=None)
    try:
        result = run(args, cfg)
    except SystemExit as stop:
        failed = isinstance(stop.code, str) and stop.code or isinstance(stop.code, int) and stop.code
        if failed:
            notify(f"model-router: {task} STOPPED", str(stop.code).splitlines()[0], cfg)
        set_status(key, status="STOPPED" if failed else "DONE", result=str(stop.code) if failed else None,
                   ended=datetime.now().isoformat(timespec="seconds"))
        raise
    except (Exception, KeyboardInterrupt) as error:
        notify(f"model-router: {task} STOPPED", f"{type(error).__name__}: {error}".splitlines()[0], cfg)
        set_status(key, status="STOPPED", result=f"{type(error).__name__}: {error}",
                   ended=datetime.now().isoformat(timespec="seconds"))
        raise
    verdict, summary = result or ("DRY_RUN", "stopped before starting the model")
    if result:
        notify(f"model-router: {task} {verdict}", summary, cfg)
    set_status(key, status=verdict, result=summary, ended=datetime.now().isoformat(timespec="seconds"))


def set_status(run_name, **fields):
    """Run status for 'route.py wait'; a write failure only warns and never stops the pipeline."""
    try:
        write_run_status(run_name, **fields)
    except (OSError, ValueError) as error:
        print(f"warning: cannot write run status for {run_name}: {error}", file=sys.stderr)


def run(args, cfg):
    """Run the pipeline; returns (verdict, summary), or None for a dry run."""
    plan = Path(args.plan).resolve()
    if not plan.is_file():
        sys.exit(f"plan not found: {plan}")
    repo = Path(git(["rev-parse", "--show-toplevel"], plan.parent).strip())
    task = plan.stem
    worktree = repo.parent / f"{repo.name}-{task}"
    branch = cfg["pipeline"]["branchPrefix"] + task

    errors, warnings = doctor(cfg, repo, args.base, task, live=not args.dry_run)
    for message in warnings:
        print(f"doctor warning: {message}")
    if errors:
        sys.exit("doctor failed, nothing started:\n" + "\n".join(f"  - {e}" for e in errors))

    forced = parse_target(args.target, cfg) if args.target else None
    dial = getattr(args, "dial", None)
    routed = route_plan(plan, cfg, forced=forced, dial=dial)
    print(f"routed {routed['size']}: {routed['target']['cli']} / {routed['target']['model']} "
          f"({'; '.join(routed['reasons'])})")

    ensure_plans_excluded(repo)
    git(["worktree", "add", str(worktree), "-b", branch, args.base], repo)
    worktree_plan = worktree / ".plans" / plan.name
    worktree_plan.parent.mkdir(exist_ok=True)
    shutil.copyfile(plan, worktree_plan)
    info = plan_info(worktree_plan.read_text(encoding="utf-8-sig"))
    needs = info.get("needs", [])
    unknown = [n for n in needs if n not in KNOWN_NEEDS]
    if unknown:
        print(f"warning: unknown '- Needs:' value(s) ignored: {', '.join(unknown)} (supported: {', '.join(KNOWN_NEEDS)})")
    if "mcp" in needs:
        cfg = with_mcp(cfg)
        print("plan needs MCP: a Claude implementer (first run, fallback or fix round) loads MCP servers and skills; "
              "agy runs are unchanged")
    add_recalled_learnings(repo, worktree_plan, info["tags"])
    add_memory_decisions(repo, worktree_plan, info["tags"])
    # Same repo and parsed model keys that review.py saves tips under
    tips_repo = repo_name(plan) or repo.name
    tips.append_to_plan(worktree_plan, tips_repo, info["model"], cfg["tips"]["maxPerRun"])
    approach = f"route {routed['size']} ({'; '.join(routed['reasons'])})"
    prompt = pipeline_prompt(cfg, "prompt", plan=f".plans/{plan.name}")
    print(f"worktree: {worktree} (branch {branch})")

    fallback = cfg["routes"][routed["size"]][-1]
    # A forced model is what the user asked for: never swap it for the fallback
    attempts = [routed["target"]] + ([fallback] if fallback != routed["target"] and not forced else [])
    if args.dry_run:
        if attempts[0]["cli"] == "agy" and container_enabled(cfg) and container.host_auto_denied():
            c_prompt = pipeline_prompt(cfg, "containerPrompt", plan=f".plans/{plan.name}")
            argv = agy_container_argv(cfg, attempts[0], c_prompt, worktree, container.container_name(task, 0))
        else:
            argv = implementer_argv(cfg, attempts[0], prompt)
        print("implementer: " + (" ".join(argv) if argv else f"{attempts[0]['cli']} not installed"))
        print("dry run: stopped before starting the model")
        return None

    setup_problems = []
    for number, target in enumerate(attempts):
        if number:
            reset_worktree(worktree, args.base)
            set_routing_fields(worktree_plan, {"CLI": target["cli"], "Model": target["model"],
                                               "Route kind": f"{info['route_kind'] or 'primary'}+setup-fallback"})
            info = plan_info(worktree_plan.read_text(encoding="utf-8-sig"))
            tips.append_to_plan(worktree_plan, tips_repo, info["model"], cfg["tips"]["maxPerRun"])
            print(f"retrying on fallback: {target['cli']} / {target['model']}")
        use_container = target["cli"] == "agy" and container_enabled(cfg)
        run = None
        if use_container:
            if not container.host_auto_denied():
                argv = implementer_argv(cfg, target, prompt)
                if argv:
                    print("implementer: " + " ".join(argv))
                    run = run_implementer(cfg, argv, worktree)
                    if not run["timeout"]:
                        commits = int(git(["rev-list", "--count", f"{args.base}..HEAD"], worktree).strip())
                        if setup_failure(run, commits) in container.AUTO_DENIAL_REASONS:
                            print(f"agy host --mode auto denied ({last_line(run)}); "
                                  + container.note_host_auto_denial(run))
                            reset_worktree(worktree, args.base)
                            run = None
            if run is None:
                c_prompt = pipeline_prompt(cfg, "containerPrompt", plan=f".plans/{plan.name}")
                commit_msg = f"{task}: implemented by agy/{target['model']} (container)"
                run, unavailable = run_agy_container(cfg, target, worktree, task, 0,
                                                     c_prompt, "implementer", commit_msg)
                if unavailable:
                    setup_problems.append(f"agy / {target['model']}: container unavailable ({unavailable})")
                    print(f"setup failure, not scored: {setup_problems[-1]}")
                    continue
        else:
            argv = implementer_argv(cfg, target, prompt)
            if not argv:
                setup_problems.append(f"{target['cli']}: CLI not installed")
                continue
            print("implementer: " + " ".join(argv))
            # Only claude needs the clean sign-in environment; other CLIs keep their own
            run = run_implementer(cfg, argv, worktree, claude_env(**HEADLESS_ENV) if target["cli"] == "claude" else None)
        if run["timeout"]:
            print(record_score(worktree_plan, "fail", 0, 0, cfg))
            record_learning(repo, info, "failure", "none", f"{target['model']} timed out after "
                            f"{cfg['pipeline']['timeoutSeconds']}s on this plan", approach)
            sys.exit(f"implementer timed out after {cfg['pipeline']['timeoutSeconds']}s; worktree kept at {worktree}")
        set_routing_fields(worktree_plan, {"Duration": round(run["seconds"]) if run["seconds"] else "-",
                                           "Tokens": run["tokens"] or "-",
                                           "Startup tokens": run.get("startup_tokens") or "-"})
        commits = int(git(["rev-list", "--count", f"{args.base}..HEAD"], worktree).strip())
        problem = setup_failure(run, commits)
        if problem:
            setup_problems.append(f"{target['cli']} / {target['model']}: {problem} ({last_line(run)})")
            print(f"setup failure, not scored: {setup_problems[-1]}")
            continue
        if run["returncode"] != 0 or commits == 0:
            print(record_score(worktree_plan, "fail", 0, 0, cfg))
            record_learning(repo, info, "failure", "none",
                            f"{target['model']} exited {run['returncode']} with {commits} commits: {last_line(run)}",
                            approach, learned_line(run["response"]))
            sys.exit(f"implementer failed (exit {run['returncode']}, {commits} commits); worktree kept at {worktree}\n"
                     f"{run['stderr'][-800:]}\n{run['response'][-800:]}")
        break
    else:
        sys.exit("no implementer could run (nothing scored):\n" + "\n".join(f"  - {p}" for p in setup_problems)
                 + f"\nworktree kept at {worktree}")

    learned = learned_line(run["response"])  # a later round's lesson replaces it
    review = run_review(worktree_plan, args.base, 0)
    round_number, escalated = 0, False
    while review["verdict"] in ("FAIL", "BUILD_FAIL", "TEST_FAIL") and round_number < MAX_FIX_ROUNDS:
        round_number += 1
        last_round = round_number == MAX_FIX_ROUNDS
        round_target = escalated_target(cfg, worktree_plan, target, forced, dial=dial) if last_round else target
        escalated = escalated or round_target != target
        result = fix_round(cfg, worktree, worktree_plan, round_target, round_number, args.base,
                           gate_failure=review["verdict"] in ("BUILD_FAIL", "TEST_FAIL"))
        if result is None:
            print(f"fix rounds stopped, nothing more scored; worktree kept at {worktree}, fix it manually")
            break
        review = result
        learned = result.get("learned") or learned
        print(f"fix round {round_number} by {round_target['cli']}/{round_target['model']}: {review['verdict']}")
    bug_fix = False
    if review["verdict"] == "PASS" and review.get("serious_bugs", 0) > 0:
        before = review["serious_bugs"]
        fixed = fix_round(cfg, worktree, worktree_plan, target, round_number + 1, args.base, kind="bugs")
        if fixed is None:
            print("bug-fix round did not run to a review; the first review stands")
        else:
            bug_fix = True
            review = fixed
            learned = fixed.get("learned") or learned
            print(f"bug-fix round: {before} -> {review.get('serious_bugs', 0)} Medium+ bugs")
    verdict = review["verdict"]
    if verdict == "BASELINE_FAIL":
        message = f"the base commit already fails {review['reviewer']}; fix the base, then re-run the review"
        print(f"\npipeline done: BASELINE_FAIL: {message}. Work is on branch {branch} in {worktree}.")
        return verdict, message
    approach += f"; fix rounds: {round_number}" + (f"; escalated to {round_target['model']}" if escalated else "")
    passed_clean = verdict == "PASS" and review["bugs"] == 0
    # Recorded from the worktree, so anchors hash the branch's files; the store is shared with the main repo
    record_learning(
        worktree, info, "success" if passed_clean else "partial" if verdict == "PASS" else "failure",
        f"{info['model']} passed independent review ({review['reviewer']}); "
        f"{review['files']} files, {review['lines']} lines" if verdict == "PASS" else "none",
        review["first_confirmed"] or "none", approach, learned,
        most_changed_files(args.base, worktree))
    print(f"\npipeline done: {verdict} after {round_number} fix rounds{', bug-fix round' if bug_fix else ''}. Work is on branch {branch} in {worktree}; merge it when you are happy.")
    return verdict, f"branch {branch}, {round_number} fix rounds" + (", bug-fix round" if bug_fix else "")


if __name__ == "__main__":
    main()
