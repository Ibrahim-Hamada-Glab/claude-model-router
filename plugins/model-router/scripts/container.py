"""Run headless agy inside an isolated Docker container when host --mode auto is denied."""
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review import git  # noqa: E402
from route import DATA  # noqa: E402

CHECK_TIMEOUT_SECONDS = 30
VERSION_TIMEOUT_SECONDS = 10
CONTAINER_WORK = "/work"
CONTAINER_AUTH = "/home/agent/.gemini"
HOST_AUTO_STATE = DATA / "agy-host-auto.json"
# Only agy's own permission denial moves a run into the container; a denial by the user's pre-tool hook is a
# safety rule and must never be bypassed by retrying with --dangerously-skip-permissions
AUTO_DENIAL_REASONS = ("permission denied",)
AGY_LOGS = Path.home() / ".gemini" / "antigravity-cli" / "log"
# agy logs this when the model behind its auto-mode safety check cannot answer (e.g. HTTP 503); headless mode then
# denies the command, although nothing on this machine forbids it
SAFETY_CHECK_OUTAGE = "safety gate run failed"
RECENT_LOGS = 20


def host_auto_key():
    """Environment key for caching host --mode auto denial: OS build/release + agy CLI version."""
    if sys.platform == "win32":
        os_id = f"win32-{sys.getwindowsversion().build}"
    else:
        os_id = f"{sys.platform}-{platform.release()}"
    agy = shutil.which(os.environ.get("AGY_BIN", "agy"))
    if not agy:
        return f"{os_id}|missing"
    try:
        out = subprocess.run([agy, "--version"], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=VERSION_TIMEOUT_SECONDS).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = "unknown"
    return f"{os_id}|{out or 'unknown'}"


def host_auto_denied():
    """True when host agy --mode auto was already auto-denied on this OS build + agy version."""
    if not HOST_AUTO_STATE.is_file():
        return False
    try:
        saved = json.loads(HOST_AUTO_STATE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(saved, dict) and saved.get("deniedKey") == host_auto_key()


def remember_host_auto_denied():
    """Record that host agy --mode auto was auto-denied on this OS build + agy version."""
    try:
        HOST_AUTO_STATE.parent.mkdir(parents=True, exist_ok=True)
        HOST_AUTO_STATE.write_text(json.dumps({"deniedKey": host_auto_key()}, indent=2) + "\n",
                                   encoding="utf-8", newline="")
    except OSError as error:
        print(f"warning: cannot write {HOST_AUTO_STATE}: {error}", file=sys.stderr)


def safety_check_outage(run):
    """True when agy's log of this run shows its safety check failing, so the denial is temporary."""
    conversation = run["data"].get("conversation_id")
    if not conversation:
        return False
    # Log names carry the start time, so the newest sort last
    for log in sorted(AGY_LOGS.glob("cli-*.log"), reverse=True)[:RECENT_LOGS]:
        try:
            text = log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if conversation in text and SAFETY_CHECK_OUTAGE in text:
            return True
    return False


def note_host_auto_denial(run):
    """Remember a real denial for this machine, never a temporary outage; returns what was done, for the progress line."""
    if safety_check_outage(run):
        return "agy's safety check was unavailable, so not remembering; retrying in container"
    remember_host_auto_denied()
    return "remembering and retrying in container"


def _docker_check(args, failure_reason):
    try:
        result = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=CHECK_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return f"{failure_reason} (timed out after {CHECK_TIMEOUT_SECONDS}s)"
    except OSError as error:
        return f"{failure_reason} ({error})"
    return None if result.returncode == 0 else failure_reason


def docker_status(cfg):
    """Reason the agy container cannot run, or None when ready."""
    if not shutil.which("docker"):
        return "docker CLI not found on PATH"
    settings = cfg["container"]
    checks = (
        (["info"], "Docker Desktop is not running"),
        (["image", "inspect", settings["image"]],
         f"image {settings['image']} not found (run 'route.py container build')"),
        (["volume", "inspect", settings["authVolume"]],
         f"auth volume {settings['authVolume']} not found (run 'route.py agy-login')"),
    )
    for args, reason in checks:
        problem = _docker_check(args, reason)
        if problem:
            return problem
    return None


def container_name(task, round_number):
    """Docker container name mr-agy-<task>-<round>, sanitized to [a-z0-9-]."""
    slug = re.sub(r"[^a-z0-9-]+", "-", str(task).lower()).strip("-") or "task"
    return re.sub(r"-+", "-", f"mr-agy-{slug}-{int(round_number)}")


def wrap_argv(cfg, argv, worktree, name):
    """Wrap an agy headless command in `docker run --rm -i` with only the worktree and auth volume mounted."""
    settings = cfg["container"]
    inner = ["agy"]
    index = 1
    while index < len(argv):
        if argv[index] == "--mode" and index + 1 < len(argv) and argv[index + 1] == "auto":
            index += 2
            continue
        if argv[index] == "--mode=auto":
            index += 1
            continue
        inner.append(argv[index])
        index += 1
    if "--dangerously-skip-permissions" not in inner:
        inner[1:1] = ["--dangerously-skip-permissions"]
    return [
        "docker", "run", "--rm", "-i",
        "--name", name,
        "--cpus", str(settings["cpus"]),
        "--memory", str(settings["memory"]),
        "--security-opt", "no-new-privileges",
        "--cap-drop", "ALL",
        "-v", f"{Path(worktree).resolve()}:{CONTAINER_WORK}",
        "-v", f"{settings['authVolume']}:{CONTAINER_AUTH}",
        "-w", CONTAINER_WORK,
        settings["image"],
        *inner,
    ]


def stop(name):
    """Force-remove the container; errors are ignored because it may have already exited with --rm."""
    try:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True,
                       timeout=CHECK_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        pass


def commit_all(worktree, message):
    """Stage and commit container edits on the host. Returns 1 when committed, 0 when clean."""
    git(["add", "-A"], worktree)
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=worktree)
    if staged.returncode == 0:
        return 0
    git(["commit", "-m", message], worktree)
    return 1


def login_command(cfg):
    """Interactive one-time login command mounting only the dedicated auth volume."""
    settings = cfg["container"]
    return ["docker", "run", "--rm", "-it", "-v", f"{settings['authVolume']}:{CONTAINER_AUTH}",
            settings["image"], "agy", "login"]
