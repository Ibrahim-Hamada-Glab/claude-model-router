"""Independent review of an implemented handoff plan, then automatic scoring of the implementer.

Usage: review.py <plan.md> --base <ref> [--round N]

0. Scope check (free): files changed outside the plan's Files list are flagged.
1. Review: a fresh headless reviewer from the OTHER model family than the implementer (Gemini via
   `agy --mode plan` for Claude-written code, Claude otherwise) checks the diff <base>...HEAD against the plan,
   with read-only access to the repo and its sibling repos. Falls back to Claude when Gemini quota is low or agy fails.
2. Verify: a headless Claude tries to disprove each finding using the real code.
The report is written next to the plan as <task>.review.md. On PASS, or FAIL at the last allowed round, the
routed model's score is recorded with the diff size (see route.py record).
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from route import claude_env, planned_paths, load_config, plan_info, pool_ok, quota_remaining, record_score, repo_name, section  # noqa: E402
import repo_commands  # noqa: E402
import route  # noqa: E402
import tips  # noqa: E402

TIMEOUT_SECONDS = 900
BUILD_TIMEOUT_SECONDS = 1200
BUILD_OUTPUT_CHARS = 3000
BASELINE_FOLDER = "baseline"
BASELINE_CACHE = "baseline.json"
# Ignored folders a fresh base worktree lacks; a base failure next to them may only mean "not installed there"
DEPENDENCY_DIRS = {"node_modules", ".venv", "venv"}
# Ignored env files a fresh base worktree lacks too: ".env" and ".env.<name>"
ENV_FILE_RE = re.compile(r"^\.env(\..+)?$")
# A base failure counts as BASELINE_FAIL only when both runs end with these same lines (paths and timings aside)
FAILURE_TAIL_LINES = 20
# Timings that differ between two runs of the same failure: "1.2s", "1.23 Seconds", "Time Elapsed 00:00:03.27"
DURATION_RE = re.compile(r"\b\d+:\d{2}:\d{2}(\.\d+)?\b|\d+(\.\d+)?\s*(ms|s|sec|secs|seconds|m|min|minutes)\b",
                         re.IGNORECASE)
# Failing test names, so the test gate blames a change only for tests that pass on the base:
# xUnit "Name [FAIL]", vstest "Failed Name [12 ms]", pytest "FAILED path::name", Jest "✕ name (12 ms)"
FAILED_TEST_RES = (
    re.compile(r"^\s*(?:\[xUnit\.net [^\]]*\]\s*)?(\S.*?)\s+\[FAIL\]\s*$"),
    re.compile(r"^\s*Failed (\S.*?) \[[^\]]*\]\s*$"),
    re.compile(r"^FAILED (\S+)"),
    re.compile(r"^\s*\u2715 (.+?)(?: \(\d+ ms\))?\s*$"),
)
# Failure totals the runners print, to check that every failing test was named: dotnet "Failed:     3,", pytest "3 failed"
FAILED_COUNT_RES = (re.compile(r"\bFailed:\s+(\d+),"), re.compile(r"\b(\d+) failed\b"))
# Tests that errored or never ran are not in the failure names, so their names cannot settle the gate:
# pytest "ERROR tests/x.py" and "1 error", dotnet "1 Error(s)" and an aborted test host
TEST_ERROR_RE = re.compile(r"^ERROR \S|\b[1-9]\d* errors?\b|\b[1-9]\d* Error\(s\)|test run (was )?aborted",
                           re.IGNORECASE | re.MULTILINE)
# How deep to look for DEPENDENCY_DIRS inside another ignored folder; deeper or under .git is not searched
DEPENDENCY_SEARCH_DEPTH = 3
MAX_DIFF_CHARS = 200_000
MAX_FIX_ROUNDS = 2
READ_ONLY_TOOLS = "Read,Grep,Glob"
# Only the read tools exist in the session, and no MCP servers or skills are loaded: the default set re-sends about
# 35k tokens of tool and skill definitions on every turn (measured: ~47k -> ~11k per turn)
LEAN_SESSION = ["--tools", READ_ONLY_TOOLS, "--allowedTools", READ_ONLY_TOOLS, "--strict-mcp-config",
                "--disable-slash-commands"]
VERDICT_RE = re.compile(r"VERDICT:\s*(PASS|FAIL)\s*;\s*BUGS:\s*(\d+)", re.I)
SERIOUS_RE = re.compile(r"^\s*[-*]\s*\**\s*(critical|high|medium)\b", re.M | re.I)
FINDING_RE = re.compile(r"^\s*\d+[.)]\s", re.M)
ITEM_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s", re.M)

COMMON_RULES = """Project rules:
- Report real defects only, with severity (high/medium/low), file:line and a concrete failing scenario. No style nits, no praise.
- Do not assume code is correct because it looks plausible; check the logic and the math. Do not invent findings.
- `direction: ltr; unicode-bidi: bidi-override` is an intentional system-wide convention; never report it.
- You have read-only access. The current directory is the repository; sibling repositories (shared libraries,
  services sharing the same tables) are in the parent folder and readable too. You cannot run builds or tests.
"""

REVIEW_PROMPT = """You are an independent reviewer. Another agent implemented the approved plan below. You did not write the plan or
the code and have seen no discussion about it: the plan is the spec, the diff is the work. Read the surrounding code you need.

Check, in this order:
1. Every item of the plan's Done checklist: MET / NOT MET / BUILD (items that only need a build or test run), with file:line.
2. Missing work: files or steps the plan lists that have no change in the diff.
3. Scope drift: changes outside the plan's Files (a free pre-check list is given below), or anything under Out of scope.
4. Ignored reuse: new helpers or logic duplicating existing code the plan named under Reuse, or that already exists (cite it).
5. Defects: correctness, security, data loss, edge cases (null/empty/zero, concurrency), swallowed errors,
   breaking API/DB/migration changes, DB calls in loops, unbounded queries.

""" + COMMON_RULES + """
Output markdown only:
## Checklist
One line per Done checklist item with its status and evidence.
## Findings
Numbered findings from checks 2-5, or exactly "No issues found."
"""

VERIFY_PROMPT = """You are a second, independent verifier. Another reviewer checked the diff below against the plan and produced the report
below. Reviewers often state guesses about code outside the diff as facts. Try to DISPROVE each finding and each NOT MET checklist
item using the real code. Do not trust the reviewer's description of code you can read yourself.

For each finding decide: CONFIRMED (cite file:line evidence), WRONG (cite what disproves it), UNREACHABLE (no realistic input reaches it),
or UNVERIFIABLE (say what is missing). Re-check each checklist status the same way.

""" + COMMON_RULES + """
Output exactly this markdown and nothing else:
## Checklist
Final status per Done checklist item (MET / NOT MET / BUILD) with evidence.
## Confirmed
One bullet per item, starting with its severity: `- **High**`, `- **Medium**` or `- **Low**`, then file:line, the defect, the evidence. "None." if none.
## Rejected
One line per WRONG or UNREACHABLE finding with evidence. Omit if empty.
## Unverifiable
One line each. Omit if empty.

Last line, exactly: VERDICT: PASS; BUGS: <number of confirmed findings>
or:                 VERDICT: FAIL; BUGS: <number of confirmed findings>
PASS only when no checklist item is NOT MET and there is no confirmed high-severity finding.
"""


def git(args, cwd):
    result = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd)
    if result.returncode != 0:
        sys.exit(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def executable(name):
    found = shutil.which(os.environ.get(f"{name.upper()}_BIN", name))
    if not found:
        sys.exit(f"{name} executable not found on PATH")
    return found


# ---------- free pre-checks ----------

def serious_count(confirmed):
    return len(SERIOUS_RE.findall(confirmed or ""))


def clean_first_pass(review_text):
    """True only when Pass 1 has a Checklist with no NOT MET items and Findings is explicitly 'No issues found.'."""
    checklist = (section(review_text, "## Checklist") or "").strip()
    findings = (section(review_text, "## Findings") or "").strip()
    if not checklist or "NOT MET" in checklist.upper():
        return False
    return (bool(findings) and "no issues found" in findings.lower()
            and not FINDING_RE.search(findings) and not ITEM_RE.search(findings))


def out_of_plan(changed, planned):
    def matches(path):
        path = path.lower()
        return any(path.endswith(p) or p.endswith(path) or path.rsplit("/", 1)[-1] == p.rsplit("/", 1)[-1]
                   for p in planned)
    return [c for c in changed if not c.startswith(".plans/") and not matches(c)]


def review_diff(base, repo, cfg):
    """Diff for the reviewer without lock/generated files, and the files left out.
    Falls back to the full diff when the excludes would leave nothing."""
    scope = [f"{base}...HEAD", "--", ".", ":(exclude).plans"]
    excludes = [f":(exclude,glob){pattern}" for pattern in cfg.get("reviewDiffExclude", [])]
    diff = git(["diff", "--stat", "--patch", *scope, *excludes], repo)
    if not excludes:
        return diff, []
    if not diff.strip():
        return git(["diff", "--stat", "--patch", *scope], repo), []
    shown = set(git(["diff", "--name-only", *scope, *excludes], repo).split())
    return diff, [name for name in git(["diff", "--name-only", *scope], repo).split() if name not in shown]


def diff_size(base, repo):
    files = lines = 0
    for row in git(["diff", "--numstat", f"{base}...HEAD"], repo).splitlines():
        added, deleted, path = row.split("\t", 2)
        if path.startswith(".plans/"):
            continue
        files += 1
        if added != "-":
            lines += int(added) + int(deleted)
    return files, lines


# ---------- reviewers ----------

def claude_usage_tokens(usage):
    """Total tokens from a claude -p JSON usage block (same formula as pipeline.run_implementer); None if absent."""
    if not usage:
        return None
    keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return sum(usage.get(key) or 0 for key in keys) or None


def sum_tokens(*counts):
    known = [c for c in counts if c is not None]
    return sum(known) if known else None


def reviewer_model(cfg, role, size):
    """Claude model for a review role ("firstPass" or "verifier") at a routed size; falls back to the default model."""
    claude = cfg["reviewers"]["claude"]
    return claude.get(role + "BySize", {}).get(size) or claude["model"]


def run_claude(prompt, repo, model):
    """Headless read-only Claude; returns (text, tokens)."""
    args = ["-p", "--model", model, "--output-format", "json", *LEAN_SESSION,
            "--add-dir", str(repo.parent)]
    env = claude_env(CLAUDE_CODE_REVIEW_ACTIVE="1")
    result = subprocess.run([executable("claude"), *args], input=prompt, capture_output=True, text=True,
                            encoding="utf-8", timeout=TIMEOUT_SECONDS, env=env, cwd=repo)
    failure = f"claude review failed (exit {result.returncode}): {result.stderr.strip()[:500]}"
    if result.returncode != 0:
        sys.exit(failure)
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        sys.exit(failure)
    text = str(data.get("result") or "").strip()
    if data.get("is_error") or not text:
        sys.exit(f"claude review failed (exit {result.returncode}): {text[:500] or result.stderr.strip()[:500]}")
    return text, claude_usage_tokens(data.get("usage"))


def run_agy(prompt, repo, model, plan):
    """Gemini review in agy's read-only plan mode. The prompt goes through a file (too long for argv).
    Returns None on any failure so the caller can fall back to Claude."""
    prompt_file = plan.with_name(plan.stem + ".review-prompt.md")
    prompt_file.write_text(prompt, encoding="utf-8")
    argv = [executable("agy"), "--mode", "plan", "--model", model, "--add-dir", str(repo.parent),
            "--output-format", "json", "--print-timeout", f"{TIMEOUT_SECONDS}s",
            "-p", f"Read the file {prompt_file} and follow its instructions exactly. Output only what it asks for."]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                                timeout=TIMEOUT_SECONDS + 60, cwd=repo)
        response = json.loads(result.stdout).get("response", "").strip()
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        print(f"warning: agy review failed ({e}); falling back to Claude", file=sys.stderr)
        return None
    finally:
        prompt_file.unlink(missing_ok=True)
    if result.returncode != 0 or "## Checklist" not in response:
        print(f"warning: agy review unusable (exit {result.returncode}); falling back to Claude", file=sys.stderr)
        return None
    return response


def first_pass(prompt, repo, plan, info, cfg):
    """Reviewer from the other model family than the implementer; returns (review, reviewer label, claude tokens)."""
    claude_model = reviewer_model(cfg, "firstPass", info["routed_size"])
    agy = cfg["reviewers"]["agy"]
    if (info["model"] or "").lower().startswith("claude") and pool_ok(agy, quota_remaining(cfg), cfg):
        review = run_agy(prompt, repo, agy["model"], plan)
        if review:
            return review, f"agy / {agy['model']}", None
    review, tokens = run_claude(prompt, repo, claude_model)
    return review, f"claude / {claude_model}", tokens


def run_build(command, repo, timeout=BUILD_TIMEOUT_SECONDS, full=False):
    """(passed, output tail), or the whole output with full=True. Runs a build or test command in the repo/worktree."""
    try:
        result = subprocess.run(command, shell=True, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=timeout, cwd=repo)
    except subprocess.TimeoutExpired:
        return False, f"`{command}` timed out after {timeout}s"
    output = result.stdout + result.stderr
    return result.returncode == 0, output if full else output[-BUILD_OUTPUT_CHARS:]


def git_quiet(args, cwd):
    """Stripped stdout of a git command, or None when it fails (unlike git(), never exits)."""
    result = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", cwd=cwd)
    return result.stdout.strip() if result.returncode == 0 else None


def read_baseline_cache():
    try:
        return json.loads((route.DATA / BASELINE_CACHE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def local_setup(repo):
    """Ignored setup a fresh base worktree lacks: dependency folders (DEPENDENCY_DIRS) and env files (.env, .env.*),
    at any depth, in the checkout under review. git lists only the topmost ignored folder (an ignored build/ hides
    build/node_modules), so other ignored folders are searched too."""
    # -z: paths come unquoted (no "caf\303\251/" for non-ASCII names), NUL separated
    out = git_quiet(["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"], repo) or ""
    paths = [path for path in out.split("\0") if path]
    found = [path for path in paths if not path.endswith("/") and ENV_FILE_RE.match(path.rsplit("/", 1)[-1])]
    for entry in (path.strip("/") for path in paths if path.endswith("/")):
        if DEPENDENCY_DIRS & set(entry.split("/")):
            found.append(entry + "/")
            continue
        top = Path(repo) / entry
        for folder, subfolders, names in os.walk(top):
            hits = DEPENDENCY_DIRS.intersection(subfolders)
            envs = sorted(name for name in names if ENV_FILE_RE.match(name))
            if hits or envs:
                hit = sorted(hits)[0] + "/" if hits else envs[0]
                found.append(Path(folder).relative_to(repo).as_posix() + "/" + hit)
                break
            depth = len(Path(folder).relative_to(top).parts)
            subfolders[:] = [] if depth >= DEPENDENCY_SEARCH_DEPTH else [d for d in subfolders if d != ".git"]
    # git can list both a folder holding only ignored files and the ignored folder inside it: one entry each
    return list(dict.fromkeys(found))


def save_baseline(key, passed):
    """Add one answer to the cache under its lock: re-read inside the lock so a parallel run's entries survive, and
    replace the file in one step so a reader never sees it half written."""
    path = route.DATA / BASELINE_CACHE
    with repo_commands.locked(path, "baseline answer not cached") as held:
        if not held:
            return
        cache = read_baseline_cache()
        cache[key] = {"passed": passed, "at": datetime.now().isoformat(timespec="seconds")}
        try:
            fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".baseline-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                    f.write(json.dumps(cache, indent=2))
                repo_commands.with_sharing_retries(lambda: os.replace(temp, path))
            except BaseException:
                os.unlink(temp)
                raise
        except OSError as error:
            print(f"warning: cannot write {path}: {error}; baseline answer not cached", file=sys.stderr)


def baseline_passes(command, repo, base, timeout, full=False):
    """(passed, output): does `command` pass on the merge-base of base and HEAD? passed is None when that could not
    be told (no merge-base, worktree error, timeout, or a base failure where the checkout has dependency folders the
    fresh base worktree lacks). Only passes are cached, per repo, commit and command: a failure is never trusted later."""
    top = git_quiet(["rev-parse", "--show-toplevel"], repo)
    sha = git_quiet(["merge-base", base, "HEAD"], repo)
    if not top or not sha:
        print(f"warning: no merge-base of {base} and HEAD; baseline check skipped", file=sys.stderr)
        return None, ""
    key = f"{top}|{sha}|{command}"
    cache = read_baseline_cache()
    if key in cache:
        entry = cache[key]
        return entry["passed"], f"(cached result from {entry['at']}; the base output was not kept)"
    parent = route.DATA / BASELINE_FOLDER
    parent.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=parent))
    try:
        if git_quiet(["worktree", "add", "--detach", str(folder), sha], repo) is None:
            print("warning: could not create the baseline worktree; baseline check skipped", file=sys.stderr)
            return None, ""
        passed, output = run_build(command, folder, timeout, full=full)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        git_quiet(["worktree", "prune"], repo)
    if output.endswith(f"timed out after {timeout}s") and not passed:
        print("warning: the command timed out on the base commit; baseline unknown", file=sys.stderr)
        return None, output
    # The base ran in a temp folder: mask it as <root> so its output compares with the change's (masked the same way)
    output = comparable(output, folder)
    if not passed:
        installed = local_setup(repo)
        if installed:
            print(f"warning: the command fails on the base commit, but the base worktree lacks {', '.join(installed)}; "
                  "baseline unknown", file=sys.stderr)
            return None, output
        return False, output
    save_baseline(key, True)
    return True, output


def comparable(output, root):
    """Output made comparable across checkouts: a line cut short by the BUILD_OUTPUT_CHARS tail is dropped, slashes
    are forward, and the checkout folder (any case, either slash, as given or through a junction/symlink) reads <root>."""
    if len(output) >= BUILD_OUTPUT_CHARS:
        output = output.split("\n", 1)[1] if "\n" in output else ""
    output = output.replace("\\", "/")
    # Longest spelling first, so a resolved path never half-masks one that extends it
    for spelling in sorted({Path(root).absolute().as_posix(), Path(root).resolve().as_posix()}, key=len, reverse=True):
        output = re.sub(re.escape(spelling), "<root>", output, flags=re.IGNORECASE)
    return output


def failure_tail(output):
    """The last FAILURE_TAIL_LINES non-empty lines, durations masked, for comparing a change's and the base's failure."""
    lines = [DURATION_RE.sub("<time>", line.strip()) for line in output.splitlines() if line.strip()]
    return lines[-FAILURE_TAIL_LINES:]


def same_failure(output, base_output, kind):
    """True when the change fails exactly as the base does; otherwise the change may add a failure of its own, so the
    gate keeps its normal fix round."""
    if failure_tail(output) == failure_tail(base_output):
        return True
    print(f"the base commit also fails {kind}, but differently; counted as this change's failure", file=sys.stderr)
    return False


def failing_tests(output):
    """Names of the failing tests in a test run's output, or None when they cannot all be told (no name found, or the
    runner's own failure total differs from the names found, or some tests errored or did not run)."""
    if TEST_ERROR_RE.search(output):
        return None
    names = set()
    for line in output.splitlines():
        for pattern in FAILED_TEST_RES:
            match = pattern.match(line)
            if match:
                names.add(match.group(1).strip())
                break
    totals = [sum(int(n) for n in pattern.findall(output)) for pattern in FAILED_COUNT_RES if pattern.search(output)]
    if not names or (totals and totals[0] != len(names)):
        return None
    return names


def new_failures(output, base_output):
    """Failing tests of the change that pass on the base (sorted), or None when either run's names cannot be told."""
    names, base_names = failing_tests(output), failing_tests(base_output)
    if names is None or base_names is None:
        return None
    return sorted(names - base_names)


def baseline_failure(plan, info, repo, base, round_number, kind, command, output, base_output):
    """BASELINE_FAIL result: the command fails on the base commit too, so the change is not to blame. Not scored."""
    files, lines = diff_size(base, repo)
    short = git_quiet(["merge-base", base, "HEAD"], repo) or base
    plan.with_name(plan.stem + ".review.md").write_text(
        f"# Review of {plan.name} (round {round_number})\n\n"
        f"## Already failing on the base commit {short[:8]}\n\n`{command}` fails on the base commit too.\n\n"
        f"Base output:\n```\n{base_output}\n```\n\nOutput with the change:\n```\n{output}\n```\n",
        encoding="utf-8", newline="")
    print(output)
    print(f"BASELINE_FAIL: the base commit already fails {kind}: fix the base, then re-run the review")
    return {"verdict": "BASELINE_FAIL", "bugs": 0, "files": files, "lines": lines, "reviewer": kind,
            "first_confirmed": f"{kind} already fails on base: {command}"}


def original_plan_info(plan, repo):
    """plan_info of the main-repo original when the plan is a pipeline worktree copy, so an implementer editing its
    own (git-ignored) plan copy, or text the pipeline appended to it, cannot change what the build and test gates
    run or what gets remembered. None when the plan is itself the original."""
    common = Path(git(["rev-parse", "--path-format=absolute", "--git-common-dir"], repo).strip())
    original = common.parent / ".plans" / plan.name
    if original.resolve() == plan.resolve() or not original.is_file():
        return None
    return plan_info(original.read_text(encoding="utf-8-sig"))


def build_gate(plan, info, repo, base, round_number, cfg, name, score=True):
    """None when the build passes (or the plan names no build); otherwise a BUILD_FAIL result.
    A failed build counts as a fix round; it is scored only when no rounds are left."""
    if not info["build"]:
        print("warning: plan names no build command; build gate skipped", file=sys.stderr)
        return None
    passed, output = run_build(info["build"], repo)
    print(f"build ({info['build']}): {'passed' if passed else 'FAILED'}")
    if passed:
        repo_commands.remember(name, "build", info["build"])
        return None
    base_passed, base_output = baseline_passes(info["build"], repo, base, BUILD_TIMEOUT_SECONDS)
    if base_passed is False and same_failure(comparable(output, repo), base_output, "build"):
        return baseline_failure(plan, info, repo, base, round_number, "build", info["build"], output, base_output)
    files, lines = diff_size(base, repo)
    plan.with_name(plan.stem + ".review.md").write_text(
        f"# Review of {plan.name} (round {round_number})\n\nBuild failed: `{info['build']}`\n\n"
        f"```\n{output}\n```\n", encoding="utf-8", newline="")
    print(output)
    if not score:
        print("re-review after bug-fix round; not scored")
    elif round_number >= MAX_FIX_ROUNDS and info["model"]:
        print(record_score(plan, "fail", round_number, 0, cfg, files, lines,
                           {"reviewer": "build", "checklist_not_met": 1}))
    else:
        print(f"BUILD_FAIL on round {round_number}: fix the build, then review again with --round {round_number + 1}")
    return {"verdict": "BUILD_FAIL", "bugs": 0, "files": files, "lines": lines, "reviewer": "build",
            "first_confirmed": f"build failed: {info['build']}"}


def test_gate(plan, info, repo, base, round_number, cfg, name, score=True):
    """None when the tests pass (or no test command is known); otherwise a TEST_FAIL result.
    Runs after a passing build; a failure is a fix round, scored only when no rounds are left."""
    command = info["test"] or repo_commands.get(name, repo)["test"]
    if not command:
        print("warning: no test command; test gate skipped", file=sys.stderr)
        return None
    passed, full_output = run_build(command, repo, cfg["gates"]["testTimeoutSeconds"], full=True)
    output = full_output[-BUILD_OUTPUT_CHARS:]
    print(f"tests ({command}): {'passed' if passed else 'FAILED'}")
    if passed:
        repo_commands.remember(name, "test", command)
        return None
    base_passed, base_full = baseline_passes(command, repo, base, cfg["gates"]["testTimeoutSeconds"], full=True)
    base_output = base_full[-BUILD_OUTPUT_CHARS:]
    if base_passed is False:
        added = new_failures(comparable(full_output, repo), base_full)
        if added == []:
            print(f"tests: every failing test also fails on the base commit ({len(failing_tests(base_full))}); "
                  "none is new, so the test gate passes")
            return None
        if added:
            print(f"tests failing only with the change: {', '.join(added[:10])}", file=sys.stderr)
        elif same_failure(comparable(output, repo), base_output, "tests"):
            return baseline_failure(plan, info, repo, base, round_number, "test", command, output, base_output)
    files, lines = diff_size(base, repo)
    plan.with_name(plan.stem + ".review.md").write_text(
        f"# Review of {plan.name} (round {round_number})\n\nTests failed: `{command}`\n\n"
        f"```\n{output}\n```\n", encoding="utf-8", newline="")
    print(output)
    if not score:
        print("re-review after bug-fix round; not scored")
    elif round_number >= MAX_FIX_ROUNDS and info["model"]:
        print(record_score(plan, "fail", round_number, 0, cfg, files, lines,
                           {"reviewer": "test", "checklist_not_met": 1}))
    else:
        print(f"TEST_FAIL on round {round_number}: fix the failing tests, then review again with --round {round_number + 1}")
    return {"verdict": "TEST_FAIL", "bugs": 0, "files": files, "lines": lines, "reviewer": "test",
            "first_confirmed": f"tests failed: {command}"}


# ---------- main flow ----------

def run_review(plan, base, round_number, score=True):
    plan = Path(plan).resolve()
    if not plan.is_file():
        sys.exit(f"plan not found: {plan}")
    cfg = load_config()
    repo = Path(git(["rev-parse", "--show-toplevel"], plan.parent).strip())
    plan_text = plan.read_text(encoding="utf-8-sig")
    info = plan_info(plan_text)
    diff, excluded = review_diff(base, repo, cfg)
    if not diff.strip():
        sys.exit(f"no changes between {base} and HEAD")
    original = original_plan_info(plan, repo)
    if original:
        info["build"], info["test"] = original["build"], original["test"]
    name = repo_name(plan) or repo.name
    if not info["build"]:
        info["build"] = repo_commands.get(name, repo)["build"]
        if info["build"]:
            print(f"build command from repo memory: {info['build']}")
    build_failure = build_gate(plan, info, repo, base, round_number, cfg, name, score=score)
    if build_failure:
        return build_failure
    test_failure = test_gate(plan, info, repo, base, round_number, cfg, name, score=score)
    if test_failure:
        return test_failure
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n(diff truncated; files past the limit were not reviewed)"

    changed = git(["diff", "--name-only", f"{base}...HEAD"], repo).split()
    planned = planned_paths(plan_text)
    scope_violations = None
    if planned is None:
        scope = "Scope pre-check skipped: no Files section found in the plan."
    else:
        extra = out_of_plan(changed, planned)
        scope_violations = len(extra)
        scope = ("Files changed outside the plan's Files list: " + ", ".join(extra)) if extra \
            else "Scope pre-check: every changed file is listed in the plan."
    if excluded:
        scope += "\nNot shown in the diff (lock/generated files): " + ", ".join(excluded)
    files, lines = diff_size(base, repo)

    spec = (f"Approved plan:\n{plan_text}\n\n{scope}\n\nDiff ({base}...HEAD):\n{diff}")
    review, reviewer, review_tokens = first_pass(REVIEW_PROMPT + "\n" + spec, repo, plan, info, cfg)
    verifier_tokens = None
    if clean_first_pass(review) and not scope_violations:
        checklist = (section(review, "## Checklist") or "").strip()
        verifier_label = "skipped (clean first pass)"
        verified = f"## Checklist\n{checklist}\n\n## Confirmed\nNone.\n\nVERDICT: PASS; BUGS: 0"
    else:
        verifier_model = reviewer_model(cfg, "verifier", info["routed_size"])
        verifier_label = f"claude / {verifier_model}"
        verified, verifier_tokens = run_claude(VERIFY_PROMPT + "\n" + spec + "\n\nReviewer report:\n" + review, repo, verifier_model)

    report_path = plan.with_name(plan.stem + ".review.md")
    report_path.write_text(
        f"# Review of {plan.name} (round {round_number})\n\n"
        f"Implementer: {info['cli'] or '?'} / {info['model'] or '?'} | Reviewer: {reviewer} | "
        f"Verifier: {verifier_label} | Diff: {files} files, {lines} lines\n\n{scope}\n\n{verified}\n\n"
        f"<details><summary>First-pass review ({reviewer})</summary>\n\n{review}\n\n</details>\n",
        encoding="utf-8", newline="")
    total_tokens = sum_tokens(review_tokens, verifier_tokens)
    # Running total over every review of this routing (failed and unscored rounds too), kept in the plan's
    # Routing section, so the scored record counts all of them
    run_tokens = sum_tokens(info["review_tokens"], total_tokens)
    if run_tokens is not None and info["model"]:
        route.set_routing_fields(plan, {"Review tokens": run_tokens})
    print(f"{scope}\nReviewer: {reviewer}; verifier: {verifier_label}\n"
          f"review tokens (claude): {total_tokens if total_tokens is not None else 'n/a'}\n\n{verified}\n\nreport: {report_path}")

    match = VERDICT_RE.search(verified)
    if not match:
        sys.exit("no VERDICT line in the verifier output; score not recorded")
    verdict, bugs = match.group(1).upper(), int(match.group(2))
    findings = section(review, "## Findings") or ""
    stats = {"reviewer": reviewer,
             "first_pass_findings": 0 if "No issues found" in findings else len(FINDING_RE.findall(findings)),
             "rejected": len(ITEM_RE.findall(section(verified, "## Rejected") or "")),
             "scope_violations": scope_violations, "review_tokens": run_tokens,
             "checklist_not_met": (section(verified, "## Checklist") or "").upper().count("NOT MET")}
    if not score:
        print("re-review after bug-fix round; not scored")
    elif verdict == "PASS" or round_number >= MAX_FIX_ROUNDS:
        if info["model"]:
            print(record_score(plan, "pass" if verdict == "PASS" else "fail", round_number, bugs, cfg, files, lines, stats))
        else:
            print("plan has no Routing section; score not recorded")
    else:
        print(f"FAIL on round {round_number}: fix the confirmed items, then review again with --round {round_number + 1}")
    confirmed = (section(verified, "## Confirmed") or "").strip()
    if confirmed and not confirmed.startswith("None") and info["model"]:
        learned = tips.distill(confirmed, repo, cfg)
        saved = tips.save(name, info["model"], plan.stem, learned)
        print(f"tips saved: {saved}")
    return {"verdict": verdict, "bugs": bugs, "files": files, "lines": lines, "reviewer": reviewer,
            "serious_bugs": serious_count(confirmed),
            "first_confirmed": "" if confirmed.startswith("None") else confirmed.splitlines()[0] if confirmed else ""}


def main():
    # Model-written review text (arrows, quotes) must not crash a cp1252 Windows console
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("plan")
    parser.add_argument("--base", required=True, help="branch/commit the work started from (the plan's Base)")
    parser.add_argument("--round", type=int, default=0, help="fix rounds done before this review (0 = first review)")
    args = parser.parse_args()
    run_review(args.plan, args.base, args.round)


if __name__ == "__main__":
    main()
