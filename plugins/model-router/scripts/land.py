"""Land a reviewed pipeline branch onto its target branch.

Usage: route.py land TASK [--target master] [--patch] [--no-install] [--keep-worktree]

Commits the branch's leftover tests, merges the target in, runs the repo's tests, bumps the plugin version,
fast-forwards the target, removes the worktree and branch, and updates the installed plugin. Nothing is pushed.
"""
import argparse
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review import git, run_build  # noqa: E402

TEST_DIRS = {"tests", "test", "__tests__"}
TEST_FILE_PATTERNS = ("test_*.py", "*_test.py", "*.spec.ts", "*.test.ts", "*Tests.cs")
PLUGIN_JSON = ".claude-plugin/plugin.json"
VERSION_RE = re.compile(rb'("version"\s*:\s*")(\d+)\.(\d+)\.(\d+)(")')
CONFLICT_EXIT = 2
SHA_LENGTH = 7


def stage(message):
    print(f"land: {message}")


def check_free(path):
    git_dir = Path(git(["rev-parse", "--absolute-git-dir"], path).strip())
    if (git_dir / "agent-session.lock").exists():
        sys.exit(f"another agent is working in {path} (lock: {git_dir / 'agent-session.lock'})")


def is_test_path(path):
    parts = Path(path).parts
    return any(part in TEST_DIRS for part in parts[:-1]) or any(
        fnmatch.fnmatch(parts[-1], pattern) for pattern in TEST_FILE_PATTERNS)


def leftover_changes(worktree):
    """(test paths, other paths) with uncommitted changes in the worktree."""
    tests, others = [], []
    for line in git(["status", "--porcelain", "-uall"], worktree).splitlines():
        path = line[3:].split(" -> ")[-1].strip('"')
        (tests if is_test_path(path) else others).append(path)
    return tests, others


def commit_tests(worktree, paths, task):
    git(["add", "--", *paths], worktree)
    git(["commit", "-m", f"tests: {task}"], worktree)


def save_test_patch(main_repo, worktree, paths, task):
    """Save the leftover test changes as a patch and discard them (repos.json commitTests: false).
    The patch is read as bytes with --binary so binary files and CRLF line endings survive `git apply`."""
    git(["add", "--", *paths], worktree)
    patch = subprocess.run(["git", "diff", "--cached", "--binary", "--no-color", "--no-ext-diff", "--no-textconv", "--", *paths], cwd=worktree,
                           capture_output=True, check=True).stdout
    target = main_repo / ".plans" / "test-patches" / f"{task}.patch"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(patch)
    discard(worktree, paths)
    return target


def discard(worktree, paths):
    """Undo the staged test changes only: tracked files go back to HEAD, new files are removed."""
    in_head = set(git(["ls-tree", "-r", "--name-only", "HEAD", "--", *paths], worktree).splitlines())
    tracked = [p for p in paths if p in in_head]
    new = [p for p in paths if p not in tracked]
    if tracked:
        git(["restore", "--source=HEAD", "--staged", "--worktree", "--", *tracked], worktree)
    if new:
        git(["rm", "-q", "--cached", "--", *new], worktree)
        for path in new:
            (worktree / path).unlink(missing_ok=True)


def merge_target(worktree, target):
    """Merge target into the branch. Only plugin.json conflicts are resolved (target's copy); exit 2 otherwise."""
    result = subprocess.run(["git", "merge", "--no-edit", target], cwd=worktree, capture_output=True, text=True,
                            encoding="utf-8")
    if result.returncode == 0:
        return
    conflicts = git(["diff", "--name-only", "--diff-filter=U"], worktree).split()
    if conflicts and all(c.endswith(PLUGIN_JSON) for c in conflicts):
        for name in conflicts:
            git(["checkout", "--theirs", "--", name], worktree)
            git(["add", "--", name], worktree)
        git(["commit", "--no-edit"], worktree)
        return
    subprocess.run(["git", "merge", "--abort"], cwd=worktree, capture_output=True)
    if not conflicts:
        sys.exit(f"git merge {target} failed: {result.stderr.strip() or result.stdout.strip()}")
    print("merge conflicts:\n" + "\n".join(conflicts))
    sys.exit(CONFLICT_EXIT)


def bump_version(worktree, target, patch, task):
    """Raise the version of each changed plugin (target's version + 1 minor, or + 1 patch) and commit once.
    Returns {plugin name: new version} (empty when nothing was bumped)."""
    versions = {}
    for manifest in sorted((worktree / "plugins").glob(f"*/{PLUGIN_JSON}")):
        name = manifest.parent.parent.name
        if not git(["diff", "--name-only", target, "HEAD", "--", f"plugins/{name}"], worktree).strip():
            continue
        shown = subprocess.run(["git", "show", f"{target}:plugins/{name}/{PLUGIN_JSON}"], cwd=worktree,
                               capture_output=True)
        found = VERSION_RE.search(shown.stdout) if shown.returncode == 0 else None
        if not found:
            continue
        major, minor, fix = (int(found.group(i)) for i in (2, 3, 4))
        new_version = f"{major}.{minor}.{fix + 1}" if patch else f"{major}.{minor + 1}.0"
        data = manifest.read_bytes()
        manifest.write_bytes(VERSION_RE.sub(lambda m: m.group(1) + new_version.encode() + m.group(5), data, count=1))
        versions[name] = new_version
    if versions:
        git(["add", "--", *(f"plugins/{n}/{PLUGIN_JSON}" for n in versions)], worktree)
        # A re-run after a stop (e.g. target checked out elsewhere) finds the bump already committed
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=worktree).returncode != 0:
            git(["commit", "-m", f"{describe(versions)}: land {task}"], worktree)
    return versions


def describe(versions):
    return ", ".join(f"{name} {version}" for name, version in versions.items())


def checked_out(main_repo, branch):
    """Folder where branch is checked out, or None."""
    folder = None
    for line in git(["worktree", "list", "--porcelain"], main_repo).splitlines():
        if line.startswith("worktree "):
            folder = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}":
            return Path(folder)
    return None


def fast_forward(main_repo, worktree, branch, target):
    """Move target to the branch: in the main repo when it is checked out there (clean), by `push .` when it is
    checked out nowhere. A target checked out in any other folder is left alone: that may be another agent's."""
    where = checked_out(main_repo, target)
    if where is None:
        git(["push", ".", f"HEAD:{target}"], worktree)
        return
    if where.resolve() != main_repo.resolve():
        sys.exit(f"target is checked out in {where}; branch {branch} is ready")
    if git(["status", "--porcelain"], where).strip():
        sys.exit(f"target is checked out with changes in {where}; branch {branch} is ready")
    git(["merge", "--ff-only", branch], where)


def install(main_repo, plugins):
    marketplace = main_repo / ".claude-plugin" / "marketplace.json"
    if not marketplace.is_file() or not plugins:
        return
    name = json.loads(marketplace.read_text(encoding="utf-8-sig")).get("name")
    for argv in (["claude", "plugin", "marketplace", "update", name],
                 *(["claude", "plugin", "update", f"{plugin}@{name}"] for plugin in plugins)):
        try:
            result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace")
        except OSError as error:
            print(f"warning: cannot run {' '.join(argv)}: {error}", file=sys.stderr)
            return
        lines = (result.stdout + result.stderr).strip().splitlines()
        stage(f"{' '.join(argv[1:])}: {lines[-1] if lines else result.returncode}")


def is_worktree(main_repo, folder):
    listed = (line[len("worktree "):] for line in git(["worktree", "list", "--porcelain"], main_repo).splitlines()
              if line.startswith("worktree "))
    return any(Path(path).resolve() == Path(folder).resolve() for path in listed)


def cleanup(main_repo, worktree, branch, target):
    removed = subprocess.run(["git", "worktree", "remove", str(worktree)], cwd=main_repo, capture_output=True,
                             text=True, encoding="utf-8")
    if removed.returncode != 0:
        if is_worktree(main_repo, worktree):
            stage(f"worktree kept at {worktree}: {removed.stderr.strip()}")
            return
        # git let go of the worktree but could not delete the folder (e.g. a process still has it open)
        stage(f"worktree removed; folder left at {worktree}: {removed.stderr.strip()}")
    # `branch -d` checks against the main repo's HEAD, which may not be the target: check against the target
    if subprocess.run(["git", "merge-base", "--is-ancestor", branch, target], cwd=main_repo).returncode != 0:
        stage(f"branch {branch} kept: not merged into {target}")
        return
    deleted = subprocess.run(["git", "branch", "-D", branch], cwd=main_repo, capture_output=True, text=True,
                             encoding="utf-8")
    if deleted.returncode != 0:
        stage(f"branch {branch} kept: {deleted.stderr.strip()}")


def run(args, cfg):
    import repo_commands
    from notify import notify
    from pr import locate
    from route import repo_name

    common = Path(git(["rev-parse", "--path-format=absolute", "--git-common-dir"], Path.cwd()).strip())
    main_repo = common.parent
    plan = main_repo / ".plans" / f"{args.task}.md"
    worktree, _, branch = locate(plan, cfg)
    name = repo_name(plan)
    target = args.target
    check_free(main_repo)
    check_free(worktree)
    stage(f"no other agent in {main_repo} or {worktree}")

    tests, others = leftover_changes(worktree)
    if others:
        sys.exit(f"uncommitted non-test changes in {worktree}: {', '.join(others)}")
    if tests:
        if repo_commands.remembered(name).get("commitTests", True) is False:
            stage(f"leftover tests saved to {save_test_patch(main_repo, worktree, tests, args.task)} and discarded")
        else:
            commit_tests(worktree, tests, args.task)
            stage(f"committed {len(tests)} leftover test file(s)")

    ahead = int(git(["rev-list", "--count", f"{target}..{branch}"], worktree).strip())
    sha = git(["rev-parse", "--short", target], worktree).strip()
    versions = {}
    if ahead == 0:
        if git(["rev-parse", branch], worktree).strip() == git(["rev-parse", target], worktree).strip():
            sys.exit("nothing to land")
        stage(f"{target} already contains {branch}; cleaning up")
    else:
        merge_target(worktree, target)
        stage(f"merged {target}")
        command = repo_commands.get(name, worktree)["test"]
        if command:
            passed, output = run_build(command, worktree)
            stage(f"tests ({command}): {'passed' if passed else 'FAILED'}")
            if not passed:
                sys.exit(f"tests failed after merging {target}; {target} is untouched\n{output}")
        else:
            stage("no test command found; tests skipped")
        versions = bump_version(worktree, target, args.patch, args.task)
        stage(f"version {describe(versions)}" if versions else "no plugin version to bump")
        fast_forward(main_repo, worktree, branch, target)
        sha = git(["rev-parse", "--short", target], worktree).strip()
        stage(f"{target} now at {sha}")

    if not args.keep_worktree:
        cleanup(main_repo, worktree, branch, target)
    if versions and not args.no_install:
        current = git(["branch", "--show-current"], main_repo).strip()
        if current == target:
            install(main_repo, list(versions))
        else:
            # The installed plugin is read from the main checkout's files, which are still on another branch
            stage(f"plugin not updated: {main_repo} is on {current or 'a detached HEAD'}, not {target}; "
                  f"check out {target} there, then run claude plugin update")
    notify(f"model-router: {args.task} LANDED", f"{target} at {sha}" + (f", {describe(versions)}" if versions else ""),
           cfg)
    stage(f"{args.task} landed on {target} at {sha}")


def add_arguments(parser):
    parser.add_argument("task")
    parser.add_argument("--target", default="master")
    parser.add_argument("--patch", action="store_true", help="raise the patch number instead of the minor")
    parser.add_argument("--no-install", action="store_true")
    parser.add_argument("--keep-worktree", action="store_true")


def main():
    from route import load_config
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    run(parser.parse_args(), load_config())


if __name__ == "__main__":
    main()
