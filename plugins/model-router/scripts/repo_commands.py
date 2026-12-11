"""Per-repo memory of build and test commands, kept in the router data folder (repos.json)."""
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from route import DATA  # noqa: E402

REPOS = DATA / "repos.json"
KINDS = ("build", "test")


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


def load():
    if not REPOS.is_file():
        return {}
    try:
        data = json.loads(REPOS.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as error:
        print(f"warning: cannot read {REPOS}: {error}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def save(data):
    try:
        REPOS.parent.mkdir(parents=True, exist_ok=True)
        REPOS.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as error:
        print(f"warning: cannot write {REPOS}: {error}", file=sys.stderr)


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
    data = load()
    entry = data.get(repo_name)
    if not isinstance(entry, dict):
        entry = {}
    if entry.get(kind) == command:
        return
    entry[kind] = command
    entry["updated"] = date.today().isoformat()
    data[repo_name] = entry
    save(data)
