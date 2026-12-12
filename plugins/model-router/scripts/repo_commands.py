"""Per-repo memory of build and test commands, kept in the router data folder (repos.json)."""
import errno
import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from route import DATA  # noqa: E402

REPOS = DATA / "repos.json"
KINDS = ("build", "test")
COMMIT_TESTS = "commitTests"  # false: land saves leftover tests as a patch instead of committing them
if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

# Parallel pipeline runs update repos.json; an OS lock on repos.json.lock serializes read-modify-write.
# The OS drops it when its process dies, so a crashed run never leaves a lock behind.
LOCK_WAIT_SECONDS = 10
LOCK_POLL_SECONDS = 0.1
# Windows refuses to replace or open a file another process is reading or replacing at that moment
SHARING_RETRIES = 20
SHARING_RETRY_SECONDS = 0.05
# Errors a non-blocking lock attempt gives when another process holds the lock; anything else is a real failure
CONTENTION_ERRNOS = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK}


class Unreadable(Exception):
    """repos.json exists but cannot be read; saving would wipe the other repos' commands."""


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


def has_npm_test_script(repo):
    try:
        scripts = json.loads((repo / "package.json").read_text(encoding="utf-8-sig")).get("scripts")
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(scripts, dict) and bool(scripts.get("test"))


def detect_test(repo):
    slns = sorted(p for p in repo.glob("*.sln") if p.is_file())
    if len(slns) == 1:
        return f"dotnet test {slns[0].name}"
    is_python = (repo / "pyproject.toml").is_file() or any(p.is_file() for p in repo.glob("*.py"))
    if is_python and (repo / "tests").is_dir():
        return "python -m unittest discover -s tests"
    if (repo / "package.json").is_file() and not (repo / "angular.json").is_file() and has_npm_test_script(repo):
        return "npm test"
    return None


def detect(repo_path):
    repo = Path(repo_path)
    return {"build": detect_build(repo), "test": detect_test(repo)}


def with_sharing_retries(action):
    """Run action, retrying a Windows sharing violation (PermissionError) for about a second."""
    for attempt in range(SHARING_RETRIES):
        try:
            return action()
        except PermissionError:
            if attempt == SHARING_RETRIES - 1:
                raise
            time.sleep(SHARING_RETRY_SECONDS)


def read(strict=False):
    """The saved commands; {} when there is no file. An unreadable file is {} (with a warning), or raises
    Unreadable when strict, so a caller about to save never replaces it."""
    if not REPOS.is_file():
        return {}
    try:
        data = json.loads(with_sharing_retries(lambda: REPOS.read_text(encoding="utf-8-sig")))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as error:
        if strict:
            raise Unreadable(f"{REPOS}: {error}") from error
        print(f"warning: cannot read {REPOS}: {error}", file=sys.stderr)
        return {}
    return data


def load():
    return read()


def save(data):
    """Write atomically (temp file + replace), so a crash or a reader never sees half a file."""
    try:
        REPOS.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=REPOS.parent, prefix=".repos-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(json.dumps(data, indent=2))
            with_sharing_retries(lambda: os.replace(tmp, REPOS))
        except BaseException:
            os.unlink(tmp)
            raise
    except OSError as error:
        print(f"warning: cannot write {REPOS}: {error}", file=sys.stderr)


def try_lock(fd):
    """Take the OS lock on the open lock file without waiting; False when another process holds it.
    Any other OSError (e.g. ENOLCK on a filesystem without locking) is raised for the caller to report."""
    try:
        if sys.platform == "win32":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as error:
        if error.errno in CONTENTION_ERRNOS:
            return False
        raise


def unlock(fd, lock):
    try:
        if sys.platform == "win32":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError as error:
        print(f"warning: cannot unlock {lock}: {error}", file=sys.stderr)


@contextmanager
def locked(target=None, skipped="command not remembered"):
    """Hold the OS lock on <target>.lock (default repos.json) for a read-modify-write. The lock file itself stays on disk.
    Yields False (and the caller skips its update, warning `skipped`) when the lock cannot be taken in time."""
    target = target or REPOS
    lock = target.with_name(target.name + ".lock")
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock, os.O_CREAT | os.O_RDWR)
    except OSError as error:
        print(f"warning: cannot open {lock}: {error}; {skipped}", file=sys.stderr)
        yield False
        return
    try:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        try:
            while not try_lock(fd):
                if time.monotonic() > deadline:
                    print(f"warning: {lock} is held by another run; {skipped}", file=sys.stderr)
                    yield False
                    return
                time.sleep(LOCK_POLL_SECONDS)
        except OSError as error:
            print(f"warning: cannot lock {lock}: {error}; {skipped}", file=sys.stderr)
            yield False
            return
        try:
            yield True
        finally:
            unlock(fd, lock)
    finally:
        os.close(fd)

def update(repo_name, change):
    """Apply change(entry) to the repo's entry under the lock; never overwrites an unreadable repos.json."""
    with locked() as held:
        if not held:
            return
        try:
            data = read(strict=True)
        except Unreadable as error:
            print(f"warning: {error}; not overwriting it (fix or delete the file)", file=sys.stderr)
            return
        entry = data.get(repo_name)
        entry = dict(entry) if isinstance(entry, dict) else {}
        if not change(entry):
            return
        if any(entry.get(kind) for kind in KINDS) or COMMIT_TESTS in entry:
            entry["updated"] = date.today().isoformat()
            data[repo_name] = entry
        else:
            data.pop(repo_name, None)
        save(data)


def remembered(repo_name):
    entry = load().get(repo_name)
    return entry if isinstance(entry, dict) else {}


def get(repo_name, repo_path):
    stored = remembered(repo_name)
    detected = detect(repo_path)
    return {kind: stored.get(kind) or detected[kind] for kind in KINDS}


def remember(repo_name, kind, command):
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    command = (command or "").strip()
    if not command:
        return

    def change(entry):
        if entry.get(kind) == command:
            return False
        entry[kind] = command
        return True
    update(repo_name, change)


def set_commit_tests(repo_name, value):
    def change(entry):
        if entry.get(COMMIT_TESTS) == value:
            return False
        entry[COMMIT_TESTS] = value
        return True
    update(repo_name, change)


def forget(repo_name, kind):
    """Drop a remembered command, so detection (or the plan's own line) is used again."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    update(repo_name, lambda entry: entry.pop(kind, None) is not None)
