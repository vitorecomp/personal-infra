#!/usr/bin/env python3
"""Validates whether all Git repositories in a folder are clean and pushed to a remote.

Behavior:
1. Scans a target directory (defaults to `~/workspace`, or a specific subfolder such
   as `~/workspace/personal` via positional `folder` or `--folder`).
2. Recursively discovers Git repositories (deduplicating symlinks).
3. Optionally runs `git fetch --all --prune` (`--fetch`) before checking status.
4. Verifies that each repository:
   - Has at least one Git remote configured.
   - Has a clean working tree (no uncommitted modifications or untracked files,
     unless `--ignore-dirty` or `--ignore-untracked` is passed).
   - Has all local branch and HEAD commits pushed to a remote branch.
5. With `--push`, pushes every local branch whose commits are not on a remote
   (`git push <remote> <branch>` for branches ahead of their upstream,
   `git push -u <remote> <branch>` for branches without one). Diverged branches,
   gone upstreams and detached HEADs are never pushed (no force pushes). Repos with
   uncommitted work are listed under `[uncommitted]`; nothing is ever committed.
   `--push --dry-run` runs the read-only checks and prints the pushes it would run.
6. Exits with code 0 if all repositories are pushed (or in `--dry-run` mode), and
   code 1 if any repository has unpushed or uncommitted work.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
import os
import subprocess
import sys

DEFAULT_WORKSPACE = Path.home() / "workspace"
SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    "target",
}


@dataclass
class RepoValidationResult:
    path: Path
    branch: str = "unknown"
    pushed: bool = True
    error: str | None = None
    reasons: list[str] = field(default_factory=list)
    dirty: list[str] = field(default_factory=list)
    # (remote, branch, set_upstream) pushes that would fix unpushed commits.
    push_targets: list[tuple[str, str, bool]] = field(default_factory=list)
    push_log: list[str] = field(default_factory=list)


def run_git(repo_path: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_path), *args],
        check=False,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        # Output is captured, so a credential prompt would hang invisibly: fail instead.
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")},
    )


def resolve_target_folder(workspace: Path, folder: str | None) -> Path:
    if not folder:
        return workspace.expanduser().resolve()

    candidate = Path(folder).expanduser()
    if candidate.exists():
        return candidate.resolve()

    workspace_candidate = workspace.expanduser() / folder
    if workspace_candidate.exists():
        return workspace_candidate.resolve()

    return candidate.resolve()


def find_git_repos(root: Path) -> list[Path]:
    """Recursively finds git repositories under `root`, deduplicating symlink targets."""
    repos: list[Path] = []
    seen_real_paths: set[Path] = set()

    if not root.exists():
        return repos

    def _walk(current: Path) -> None:
        try:
            is_git = (current / ".git").exists()
        except OSError:
            return

        if is_git:
            real_path = current.resolve()
            if real_path not in seen_real_paths:
                seen_real_paths.add(real_path)
                repos.append(current)
            return

        try:
            children = sorted(current.iterdir())
        except OSError:
            return

        for child in children:
            if child.is_symlink() or not child.is_dir():
                continue
            if child.name.startswith(".") or child.name in SKIP_DIRS:
                continue
            _walk(child)

    _walk(root)
    return repos


def validate_repo(
    repo_path: Path,
    fetch: bool = False,
    ignore_dirty: bool = False,
    ignore_untracked: bool = False,
) -> RepoValidationResult:
    result = RepoValidationResult(path=repo_path)

    if fetch:
        fetch_res = run_git(repo_path, ["fetch", "--all", "--prune", "--quiet"])
        if fetch_res.returncode != 0:
            result.pushed = False
            result.error = f"git fetch failed: {fetch_res.stderr.strip()}"
            return result

    # 1. Determine current branch / HEAD state.
    branch_res = run_git(repo_path, ["symbolic-ref", "--short", "-q", "HEAD"])
    head_exists = (
        run_git(repo_path, ["rev-parse", "--verify", "-q", "HEAD"]).returncode == 0
    )
    if branch_res.returncode == 0:
        result.branch = branch_res.stdout.strip()
    elif head_exists:
        result.branch = "HEAD (detached)"
    else:
        result.branch = "HEAD (unborn)"

    # 2. Check configured remotes.
    remote_res = run_git(repo_path, ["remote"])
    if remote_res.returncode != 0:
        result.pushed = False
        result.error = f"git remote failed: {remote_res.stderr.strip()}"
        return result

    remotes = [line.strip() for line in remote_res.stdout.splitlines() if line.strip()]
    if not remotes:
        result.reasons.append("no remote configured")

    # 3. Check working tree cleanliness (staged, unstaged, untracked).
    if not ignore_dirty:
        status_res = run_git(repo_path, ["status", "--porcelain"])
        if status_res.returncode != 0:
            result.pushed = False
            result.error = f"git status failed: {status_res.stderr.strip()}"
            return result

        modified_count = 0
        untracked_count = 0
        for line in status_res.stdout.splitlines():
            if not line:
                continue
            if line.startswith("??"):
                untracked_count += 1
            else:
                modified_count += 1

        if modified_count > 0:
            result.dirty.append(f"{modified_count} uncommitted change(s)")
        if untracked_count > 0 and not ignore_untracked:
            result.dirty.append(f"{untracked_count} untracked file(s)")
        result.reasons.extend(result.dirty)

    # 4. Check commits and local branches against remotes.
    if head_exists and remotes:
        refs_res = run_git(
            repo_path,
            [
                "for-each-ref",
                "--format=%(refname:short)|%(upstream:short)|%(upstream:remotename)|%(upstream:track)",
                "refs/heads/",
            ],
        )
        for line in refs_res.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("|", 3)
            branch_name = parts[0].strip()
            upstream = parts[1].strip() if len(parts) > 1 else ""
            upstream_remote = parts[2].strip() if len(parts) > 2 else ""
            track = parts[3].strip() if len(parts) > 3 else ""

            if upstream:
                if "ahead" in track:
                    track_info = track.strip("[]")
                    result.reasons.append(
                        f"branch '{branch_name}' is {track_info} of '{upstream}'"
                    )
                    if "behind" not in track and upstream_remote in remotes:
                        result.push_targets.append(
                            (upstream_remote, branch_name, False)
                        )
                elif track == "[gone]":
                    result.reasons.append(
                        f"branch '{branch_name}' upstream '{upstream}' is gone"
                    )
            else:
                unpushed_res = run_git(
                    repo_path,
                    ["rev-list", "--count", branch_name, "--not", "--remotes"],
                )
                unpushed_count = (
                    int(unpushed_res.stdout.strip())
                    if unpushed_res.returncode == 0
                    and unpushed_res.stdout.strip().isdigit()
                    else 0
                )
                if unpushed_count > 0:
                    result.reasons.append(
                        f"branch '{branch_name}' has {unpushed_count} unpushed commit(s) (no upstream)"
                    )
                    default_remote = "origin" if "origin" in remotes else remotes[0]
                    result.push_targets.append((default_remote, branch_name, True))
                else:
                    contains_res = run_git(
                        repo_path, ["branch", "-r", "--contains", branch_name]
                    )
                    if not contains_res.stdout.strip():
                        result.reasons.append(
                            f"branch '{branch_name}' is not pushed to any remote"
                        )

        if result.branch == "HEAD (detached)":
            detached_res = run_git(
                repo_path, ["rev-list", "--count", "HEAD", "--not", "--remotes"]
            )
            detached_unpushed = (
                int(detached_res.stdout.strip())
                if detached_res.returncode == 0
                and detached_res.stdout.strip().isdigit()
                else 0
            )
            if detached_unpushed > 0:
                result.reasons.append(
                    f"detached HEAD has {detached_unpushed} unpushed commit(s)"
                )

    result.pushed = len(result.reasons) == 0 and result.error is None
    return result


def push_repo(
    result: RepoValidationResult,
    dry_run: bool,
    push_timeout: int = 300,
    progress: "Progress | None" = None,
    display: str = "",
) -> None:
    """Pushes the branches collected in `result.push_targets` (never forces)."""
    for remote, branch, set_upstream in result.push_targets:
        args = ["push", *(["-u"] if set_upstream else []), remote, branch]
        cmd = "git " + " ".join(args)
        if progress:
            verb = "would push" if dry_run else "pushing"
            progress.step(f"{display}: {verb} branch '{branch}' -> {remote}")
        if dry_run:
            result.push_log.append(f"[dry-run] would run: {cmd}")
            continue
        # Stream git's own output (progress, hooks, prompts) straight to the
        # terminal so a slow or interactive push is visible instead of silent.
        print(f"\n==> {result.path}: {cmd}", file=sys.stderr, flush=True)
        try:
            rc = subprocess.run(
                ["git", "-C", str(result.path), *args],
                check=False,
                timeout=push_timeout,
            ).returncode
        except subprocess.TimeoutExpired:
            result.push_log.append(
                f"[push-failed] {cmd}: timed out after {push_timeout}s"
            )
            continue
        if rc == 0:
            result.push_log.append(f"[pushed] {cmd}")
        else:
            result.push_log.append(f"[push-failed] {cmd}: exit code {rc}")


class Progress:
    """Prints `[i/N] <label> <item>` to stderr; one updating line on a TTY."""

    def __init__(self, total: int, label: str, enabled: bool = True) -> None:
        self.total = total
        self.label = label
        self.done = 0
        self.enabled = enabled and total > 0
        self.tty = sys.stderr.isatty()

    def step(self, item: str) -> None:
        if not self.enabled:
            return
        self.done += 1
        msg = f"[{self.done}/{self.total}] {self.label} {item}"
        if self.tty:
            sys.stderr.write("\r\033[K" + msg)
            if self.done == self.total:
                sys.stderr.write("\n")
        else:
            sys.stderr.write(msg + "\n")
        sys.stderr.flush()


def format_display_path(repo_path: Path, target_root: Path) -> str:
    try:
        rel = repo_path.relative_to(target_root)
        return str(rel) if str(rel) != "." else repo_path.name
    except ValueError:
        return str(repo_path)


def validate_folder_repos(
    target_root: Path,
    fetch: bool = False,
    ignore_dirty: bool = False,
    ignore_untracked: bool = False,
    jobs: int = 4,
    verbose: bool = False,
    dry_run: bool = False,
    push: bool = False,
    show_progress: bool = True,
) -> int:
    if not target_root.exists():
        if dry_run:
            print(
                f"[dry-run] Target folder {target_root} does not exist; 0 repositories to validate."
            )
            return 0
        print(f"[error] Target folder not found: {target_root}", file=sys.stderr)
        return 1

    repos = find_git_repos(target_root)
    if not repos:
        if dry_run:
            print(f"[dry-run] No git repositories found under {target_root}.")
            return 0
        print(f"[warn] No git repositories found under {target_root}.")
        return 0

    if dry_run and push:
        # Read-only checks are safe to run; skip the network fetch.
        fetch = False
    elif dry_run:
        action = "fetch and validate" if fetch else "validate"
        print(
            f"[dry-run] Would {action} {len(repos)} git repository(ies) in {target_root}"
        )
        if verbose:
            for repo in repos:
                print(
                    f"[dry-run] Would {action} {format_display_path(repo, target_root)}"
                )
        print(
            f"\nSummary: total={len(repos)}, pushed=0, unpushed=0, errors=0, dry_run=True"
        )
        return 0

    results_by_path: dict[Path, RepoValidationResult] = {}
    progress = Progress(
        len(repos), "fetched+checked" if fetch else "checked", show_progress
    )
    if jobs <= 1 or len(repos) == 1:
        for repo in repos:
            results_by_path[repo] = validate_repo(
                repo,
                fetch=fetch,
                ignore_dirty=ignore_dirty,
                ignore_untracked=ignore_untracked,
            )
            progress.step(format_display_path(repo, target_root))
    else:
        with ThreadPoolExecutor(max_workers=jobs) as executor:
            futures = {
                executor.submit(
                    validate_repo,
                    repo,
                    fetch,
                    ignore_dirty,
                    ignore_untracked,
                ): repo
                for repo in repos
            }
            for future in as_completed(futures):
                repo = futures[future]
                results_by_path[repo] = future.result()
                progress.step(format_display_path(repo, target_root))

    if push:
        to_push = [
            r for r in results_by_path.values() if r.push_targets and not r.error
        ]
        push_progress = Progress(
            sum(len(r.push_targets) for r in to_push), "branch", show_progress
        )
        push_progress.tty = False  # git output is interleaved: one line per branch
        for res in to_push:
            display = format_display_path(res.path, target_root)
            push_repo(res, dry_run, progress=push_progress, display=display)
            if not dry_run:
                # Re-check so the summary reflects the state after pushing.
                fresh = validate_repo(
                    res.path,
                    ignore_dirty=ignore_dirty,
                    ignore_untracked=ignore_untracked,
                )
                fresh.push_log = res.push_log
                results_by_path[res.path] = fresh

    pushed_count = 0
    unpushed_count = 0
    error_count = 0
    uncommitted: list[str] = []

    for repo in repos:
        res = results_by_path[repo]
        display = format_display_path(repo, target_root)
        for entry in res.push_log:
            print(f"{entry}  ({display})")
        if res.dirty:
            uncommitted.append(f"{display} ({res.branch}): {'; '.join(res.dirty)}")
        if res.error:
            error_count += 1
            print(f"[error] {display} ({res.branch}): {res.error}", file=sys.stderr)
        elif res.pushed:
            pushed_count += 1
            if verbose:
                print(f"[ok] {display} ({res.branch})")
        else:
            unpushed_count += 1
            reasons_str = "; ".join(res.reasons)
            print(f"[unpushed] {display} ({res.branch}): {reasons_str}")

    if unpushed_count == 0 and error_count == 0 and not verbose:
        print(
            f"[ok] All {len(repos)} repository(ies) in {target_root} are clean and pushed."
        )

    if push and uncommitted:
        print("\nRepositories with uncommitted work (not committed, not pushed):")
        for entry in uncommitted:
            print(f"[uncommitted] {entry}")

    print(
        f"\nSummary: total={len(repos)}, pushed={pushed_count}, "
        f"unpushed={unpushed_count}, uncommitted={len(uncommitted)}, "
        f"errors={error_count}{', dry_run=True' if dry_run else ''}"
    )
    if dry_run:
        return 0
    return 0 if (unpushed_count == 0 and error_count == 0) else 1


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Validate whether all git repositories in a folder are clean and pushed."
    )
    parser.add_argument(
        "folder",
        nargs="?",
        default=None,
        help="Optional target folder path or category name under ~/workspace (e.g., 'personal').",
    )
    parser.add_argument(
        "-f",
        "--folder",
        dest="folder_flag",
        type=str,
        default=None,
        help="Target folder path or category name under ~/workspace (e.g., 'personal').",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        default=DEFAULT_WORKSPACE,
        help=f"Base workspace directory (default: {DEFAULT_WORKSPACE}).",
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Run 'git fetch --all --prune' on each repository before validating.",
    )
    parser.add_argument(
        "--ignore-dirty",
        action="store_true",
        help="Ignore uncommitted working-tree changes and only validate unpushed commits.",
    )
    parser.add_argument(
        "--ignore-untracked",
        action="store_true",
        help="Ignore untracked files when checking working-tree cleanliness.",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=4,
        help="Number of concurrent workers (default: 4).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Also print [ok] lines for clean and pushed repositories.",
    )
    parser.add_argument(
        "--push",
        action="store_true",
        help="Push branches with unpushed commits (no force) and list repos with uncommitted work.",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Hide the progress lines (printed to stderr).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview repositories that would be validated without making network calls or failing.",
    )
    args = parser.parse_args()

    selected_folder = args.folder_flag or args.folder
    target_root = resolve_target_folder(args.workspace, selected_folder)

    sys.exit(
        validate_folder_repos(
            target_root=target_root,
            fetch=args.fetch,
            ignore_dirty=args.ignore_dirty,
            ignore_untracked=args.ignore_untracked,
            jobs=args.jobs,
            verbose=args.verbose,
            dry_run=args.dry_run,
            push=args.push,
            show_progress=not args.quiet,
        )
    )


if __name__ == "__main__":
    main()
