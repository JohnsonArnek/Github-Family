from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from . import __version__

CONFIG_FILE = ".repo-family.toml"
LOCK_FILE = ".repo-family.lock.toml"
GITIGNORE_FILE = ".gitignore"
GITIGNORE_BEGIN = "# >>> repo-family child repos >>>"
GITIGNORE_END = "# <<< repo-family child repos <<<"
ROLE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
DOMAIN_RE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")
BUNDLE_STATUSES = {"complete", "incomplete", "repaired", "reverted"}
INIT_TEMPLATES = ("public-private", "open-core", "public-private-security")

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - guarded by requires-python.
    tomllib = None  # type: ignore[assignment]


class RfError(Exception):
    """User-facing CLI error."""


@dataclass(frozen=True)
class DomainConfig:
    name: str
    description: str = ""


@dataclass(frozen=True)
class RepoConfig:
    name: str
    url: str
    path: Path
    visibility: str
    domain: str
    optional: bool = False


@dataclass(frozen=True)
class FamilyConfig:
    root: Path
    name: str
    domains: tuple[DomainConfig, ...]
    repos: tuple[RepoConfig, ...]


@dataclass(frozen=True)
class RepoState:
    repo: RepoConfig
    abs_path: Path
    exists: bool
    is_git_repo: bool
    branch: str | None = None
    head: str | None = None
    dirty: bool | None = None
    upstream: str | None = None
    ahead: int | None = None
    behind: int | None = None

    @property
    def missing(self) -> bool:
        return not self.exists

    @property
    def unavailable(self) -> bool:
        return self.missing or not self.is_git_repo


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: str
    stderr: str


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        return args.func(args)
    except RfError as exc:
        print(f"rf: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("rf: interrupted", file=sys.stderr)
        return 130


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rf",
        description="Coordinate multiple Git repositories as one logical project.",
    )
    parser.add_argument("--version", action="version", version=f"repo-family {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    new_parser = subparsers.add_parser("new", help="create a new repo-family control repo")
    new_parser.add_argument("name", help="family name")
    new_parser.add_argument("--path", help="target directory; defaults to the family name")
    new_parser.add_argument(
        "--template",
        choices=INIT_TEMPLATES,
        default="public-private",
        help="starter manifest shape",
    )
    new_parser.add_argument("--github", help="GitHub repo as owner/name or a Git URL")
    new_parser.add_argument(
        "--create-github",
        action="store_true",
        help="create the GitHub repo with gh repo create before adding the remote",
    )
    new_parser.add_argument(
        "--repo-visibility",
        choices=("private", "public"),
        default="private",
        help="visibility for --create-github",
    )
    new_parser.add_argument("--push", action="store_true", help="push main to origin after setup")
    new_parser.add_argument("--no-commit", action="store_true", help="skip the initial Git commit")
    new_parser.add_argument("--force", action="store_true", help="allow an existing empty target directory")
    new_parser.set_defaults(func=cmd_new)

    init_parser = subparsers.add_parser("init", help="create a repo-family manifest")
    init_parser.add_argument("name", nargs="?", help="family name; defaults to current directory name")
    init_parser.add_argument("--force", action="store_true", help="overwrite an existing manifest")
    init_parser.add_argument(
        "--template",
        choices=INIT_TEMPLATES,
        default="public-private",
        help="starter manifest shape",
    )
    init_parser.add_argument(
        "--no-gitignore",
        action="store_true",
        help="do not add child repo paths to .gitignore",
    )
    init_parser.set_defaults(func=cmd_init)

    add_parser = subparsers.add_parser("add", help="add a repo to the manifest")
    add_parser.add_argument("role", help="repo role name, such as public or core")
    add_parser.add_argument("url", help="Git clone URL")
    add_parser.add_argument("--path", help="local path; defaults to the role name")
    add_parser.add_argument("--domain", default="private", help="domain path, such as public or private.security")
    add_parser.add_argument("--visibility", help="visibility label; defaults to the domain root")
    add_parser.add_argument("--optional", action="store_true", help="allow this repo to be unavailable")
    add_parser.add_argument("--domain-description", default="", help="description when creating a new domain")
    add_parser.add_argument("--no-gitignore", action="store_true", help="do not update .gitignore")
    add_parser.set_defaults(func=cmd_add)

    clone_parser = subparsers.add_parser("clone", help="clone configured repos")
    clone_parser.add_argument("selectors", nargs="*", help="repo roles or domains to clone; defaults to all")
    clone_parser.add_argument(
        "--degraded",
        action="store_true",
        help="continue when a required repo cannot be cloned",
    )
    clone_parser.set_defaults(func=cmd_clone)

    bootstrap_parser = subparsers.add_parser("bootstrap", help="recreate a portable family workspace")
    bootstrap_parser.add_argument("selectors", nargs="*", help="repo roles or domains to bootstrap; defaults to all")
    bootstrap_parser.add_argument("--degraded", action="store_true", help="continue when required repos are unavailable")
    bootstrap_parser.add_argument("--skip-fetch", action="store_true", help="do not fetch after cloning")
    bootstrap_parser.add_argument("--no-gitignore", action="store_true", help="do not update .gitignore")
    bootstrap_parser.add_argument("--json", action="store_true", help="write machine-readable JSON")
    bootstrap_parser.set_defaults(func=cmd_bootstrap)

    ignore_parser = subparsers.add_parser("ignore", help="add child repo paths to .gitignore")
    ignore_parser.add_argument("selectors", nargs="*", help="repo roles or domains to ignore; defaults to all")
    ignore_parser.add_argument("--json", action="store_true", help="write machine-readable JSON")
    ignore_parser.set_defaults(func=cmd_ignore)

    status_parser = subparsers.add_parser("status", help="show family workspace status")
    status_parser.add_argument("selectors", nargs="*", help="repo roles or domains to inspect; defaults to all")
    status_parser.add_argument("--json", action="store_true", help="write machine-readable JSON")
    status_parser.set_defaults(func=cmd_status)

    tree_parser = subparsers.add_parser("tree", help="show the family domain topology")
    tree_parser.add_argument("selectors", nargs="*", help="repo roles or domains to show; defaults to all")
    tree_parser.set_defaults(func=cmd_tree)

    snapshot_parser = subparsers.add_parser("snapshot", help="write a lockfile for current repo SHAs")
    snapshot_parser.add_argument("selectors", nargs="*", help="repo roles or domains to snapshot; defaults to all")
    snapshot_parser.add_argument("--id", help="snapshot id; defaults to bundle timestamp")
    snapshot_parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="record dirty repos instead of failing",
    )
    snapshot_parser.add_argument(
        "--include-missing",
        action="store_true",
        help="record missing required repos as unavailable",
    )
    snapshot_parser.set_defaults(func=cmd_snapshot)

    check_parser = subparsers.add_parser("check", help="check manifest, workspace, and lockfile state")
    check_parser.add_argument("selectors", nargs="*", help="repo roles or domains to check; defaults to all")
    check_parser.add_argument("--json", action="store_true", help="write machine-readable JSON")
    check_parser.add_argument(
        "--strict",
        action="store_true",
        help="treat warnings as failures",
    )
    check_parser.set_defaults(func=cmd_check)

    doctor_parser = subparsers.add_parser("doctor", help="check local tools and workspace setup")
    doctor_parser.add_argument("--json", action="store_true", help="write machine-readable JSON")
    doctor_parser.add_argument("--strict", action="store_true", help="treat warnings as failures")
    doctor_parser.set_defaults(func=cmd_doctor)

    diff_parser = subparsers.add_parser("diff", help="show current repo heads vs the lockfile")
    diff_parser.add_argument("selectors", nargs="*", help="repo roles or domains to diff; defaults to all")
    diff_parser.add_argument("--json", action="store_true", help="write machine-readable JSON")
    diff_parser.set_defaults(func=cmd_diff)

    paths_parser = subparsers.add_parser("paths", help="list selected repo paths")
    paths_parser.add_argument("selectors", nargs="*", help="repo roles or domains to list; defaults to all")
    paths_parser.add_argument("--json", action="store_true", help="write machine-readable JSON")
    paths_parser.set_defaults(func=cmd_paths)

    branch_parser = subparsers.add_parser("branch", help="create and switch to a branch in selected repos")
    branch_parser.add_argument(
        "items",
        nargs="+",
        help="optional selectors followed by the branch name",
    )
    branch_parser.set_defaults(func=cmd_branch)

    switch_parser = subparsers.add_parser("switch", help="switch selected repos to an existing branch")
    switch_parser.add_argument(
        "items",
        nargs="+",
        help="optional selectors followed by the branch name",
    )
    switch_parser.set_defaults(func=cmd_switch)

    fetch_parser = subparsers.add_parser("fetch", help="fetch selected repos")
    fetch_parser.add_argument("selectors", nargs="*", help="repo roles or domains to fetch; defaults to all")
    fetch_parser.add_argument("--prune", action="store_true", help="pass --prune to git fetch")
    fetch_parser.set_defaults(func=cmd_fetch)

    pull_parser = subparsers.add_parser("pull", help="pull selected repos")
    pull_parser.add_argument("selectors", nargs="*", help="repo roles or domains to pull; defaults to all")
    pull_parser.add_argument("--ff-only", action="store_true", help="pass --ff-only to git pull")
    pull_parser.add_argument("--rebase", action="store_true", help="pass --rebase to git pull")
    pull_parser.set_defaults(func=cmd_pull)

    commit_parser = subparsers.add_parser("commit", help="commit changes across selected repos")
    commit_parser.add_argument("selectors", nargs="*", help="repo roles or domains to commit; defaults to all")
    commit_parser.add_argument("-m", "--message", required=True, help="commit message")
    commit_parser.add_argument(
        "--all",
        action="store_true",
        help="stage all changes with git add -A before committing",
    )
    commit_parser.add_argument("--allow-empty", action="store_true", help="create empty commits in clean repos")
    commit_parser.set_defaults(func=cmd_commit)

    push_parser = subparsers.add_parser("push", help="push selected repos")
    push_parser.add_argument("selectors", nargs="*", help="repo roles or domains to push; defaults to all")
    push_parser.add_argument("-u", "--set-upstream", action="store_true", help="push with -u <remote> <branch>")
    push_parser.add_argument("--remote", default="origin", help="remote used with --set-upstream")
    push_parser.set_defaults(func=cmd_push)

    repair_parser = subparsers.add_parser("repair", help="record the current fixed state and mark bundle repaired")
    repair_parser.add_argument("selectors", nargs="*", help="repo roles or domains to repair; defaults to all")
    repair_parser.add_argument("--id", help="bundle id; defaults to the existing lockfile id")
    repair_parser.add_argument("--allow-dirty", action="store_true", help="record dirty repos")
    repair_parser.add_argument(
        "--include-missing",
        action="store_true",
        help="record missing required repos as unavailable",
    )
    repair_parser.set_defaults(func=cmd_repair)

    revert_parser = subparsers.add_parser("revert", help="revert locked bundle commits across selected repos")
    revert_parser.add_argument("selectors", nargs="*", help="repo roles or domains to revert; defaults to all")
    revert_parser.add_argument(
        "--no-mark",
        action="store_true",
        help="do not mark the bundle reverted after successful Git reverts",
    )
    revert_parser.set_defaults(func=cmd_revert)

    pr_parser = subparsers.add_parser("pr", help="create GitHub pull requests for selected repos with gh")
    pr_parser.add_argument("selectors", nargs="*", help="repo roles or domains to open PRs for; defaults to all")
    pr_parser.add_argument("--title", help='PR title; defaults to "Family bundle"')
    pr_parser.add_argument("--body", help="PR body; defaults to a short repo-family note")
    pr_parser.add_argument("--base", help="base branch passed to gh pr create")
    pr_parser.add_argument("--draft", action="store_true", help="create draft pull requests")
    pr_parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="try remaining repos when a PR create command fails",
    )
    pr_parser.set_defaults(func=cmd_pr)

    exec_parser = subparsers.add_parser("exec", help="run a command in each selected repo")
    exec_parser.add_argument(
        "items",
        nargs=argparse.REMAINDER,
        help="optional selectors followed by -- and the command to run",
    )
    exec_parser.set_defaults(func=cmd_exec)

    bundle_parser = subparsers.add_parser("bundle", help="work with coordinated bundle state")
    bundle_subparsers = bundle_parser.add_subparsers(dest="bundle_command", required=True)

    bundle_start_parser = bundle_subparsers.add_parser("start", help="start a named bundle snapshot")
    bundle_start_parser.add_argument("id", help="bundle id, such as auth-refactor")
    bundle_start_parser.add_argument("selectors", nargs="*", help="repo roles or domains to include; defaults to all")
    bundle_start_parser.add_argument("--allow-dirty", action="store_true", help="record dirty repos")
    bundle_start_parser.add_argument(
        "--include-missing",
        action="store_true",
        help="record missing required repos as unavailable",
    )
    bundle_start_parser.set_defaults(func=cmd_bundle_start)

    bundle_status_parser = bundle_subparsers.add_parser("status", help="show recorded and computed bundle status")
    bundle_status_parser.add_argument("selectors", nargs="*", help="repo roles or domains to inspect; defaults to all")
    bundle_status_parser.add_argument("--json", action="store_true", help="write machine-readable JSON")
    bundle_status_parser.set_defaults(func=cmd_bundle_status)

    bundle_mark_parser = bundle_subparsers.add_parser("mark", help="mark the current bundle status")
    bundle_mark_parser.add_argument("status", choices=sorted(BUNDLE_STATUSES))
    bundle_mark_parser.set_defaults(func=cmd_bundle_mark)

    return parser


def cmd_new(args: argparse.Namespace) -> int:
    target = Path(args.path or args.name)
    if not target.is_absolute():
        target = Path.cwd() / target
    target = target.resolve()

    if target.exists() and any(target.iterdir()) and not args.force:
        raise RfError(f"{target} already exists and is not empty; use --force for an existing empty directory")

    target.mkdir(parents=True, exist_ok=True)
    manifest_path = target / CONFIG_FILE
    if manifest_path.exists() and not args.force:
        raise RfError(f"{manifest_path} already exists; use --force to overwrite it")

    manifest_path.write_text(default_manifest(args.name, args.template), encoding="utf-8")
    family = load_family_at(target)
    ignore_entries = update_gitignore(family, family.repos)

    git_initialized = ensure_git_repo(target)
    committed = False
    if not args.no_commit:
        committed = create_initial_commit(target)

    github_remote = None
    if args.create_github:
        if not args.github:
            raise RfError("--create-github requires --github owner/name")
        github_remote = create_github_repo_with_gh(target, args.github, args.repo_visibility, args.push)
    elif args.github:
        github_remote = normalize_github_remote(args.github)
        ensure_git_remote(target, "origin", github_remote)
        if args.push:
            push_result = run(["git", "-C", str(target), "push", "-u", "origin", "main"])
            if push_result.returncode != 0:
                raise RfError(push_result.stderr.strip() or push_result.stdout.strip() or "git push failed")

    print(f"created repo family at {target}")
    print(f"template: {args.template}")
    print(f"git: {'initialized' if git_initialized else 'already present'}")
    print(f"commit: {'created' if committed else 'skipped'}")
    if github_remote:
        print(f"origin: {github_remote}")
    if ignore_entries:
        print(f"ignored child repos: {', '.join(ignore_entries)}")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    root = Path.cwd()
    manifest_path = root / CONFIG_FILE
    if manifest_path.exists() and not args.force:
        raise RfError(f"{CONFIG_FILE} already exists; use --force to overwrite it")

    name = args.name or root.name
    manifest_path.write_text(default_manifest(name, args.template), encoding="utf-8")
    family = load_family()
    ignore_entries = []
    if not args.no_gitignore:
        ignore_entries = update_gitignore(family, family.repos)
    print(f"created {manifest_path}")
    print(f"template: {args.template}")
    if ignore_entries:
        print(f"updated {family.root / GITIGNORE_FILE}")
    print("edit repo URLs, then run: rf clone")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    family = load_family()
    role = args.role
    if not ROLE_RE.match(role):
        raise RfError("role must use letters, numbers, hyphen, or underscore")
    if role in {repo.name for repo in family.repos}:
        raise RfError(f"repo role already exists: {role}")

    domain = args.domain
    if not DOMAIN_RE.match(domain):
        raise RfError("domain must look like public or private.security")

    visibility = args.visibility or domain.split(".", 1)[0]
    if not ROLE_RE.match(visibility):
        raise RfError("visibility must use letters, numbers, hyphen, or underscore")

    repo_path = args.path or role
    if not repo_path.strip():
        raise RfError("path must be a non-empty string")

    manifest_path = family.root / CONFIG_FILE
    existing_domains = {domain.name for domain in family.domains}
    lines = ["", ""]

    if domain not in existing_domains:
        lines.extend(
            [
                f"[domains.{domain}]",
                f"description = {toml_string(args.domain_description)}",
                "",
            ]
        )

    lines.extend(
        [
            f"[repos.{role}]",
            f"url = {toml_string(args.url)}",
            f"path = {toml_string(repo_path)}",
            f"domain = {toml_string(domain)}",
            f"visibility = {toml_string(visibility)}",
        ]
    )
    if args.optional:
        lines.append("optional = true")
    lines.append("")

    with manifest_path.open("a", encoding="utf-8") as manifest:
        manifest.write("\n".join(lines))

    if not args.no_gitignore:
        updated_family = load_family()
        update_gitignore(updated_family, updated_family.repos)

    print(f"added {role} to {manifest_path}")
    return 0


def cmd_clone(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    failures = 0

    for repo in repos:
        path = resolve_repo_path(family, repo)
        if path.exists():
            print(f"{repo.name}: exists at {path}")
            continue

        path.parent.mkdir(parents=True, exist_ok=True)
        print(f"{repo.name}: cloning {repo.url} -> {path}")
        result = run(["git", "clone", repo.url, str(path)])
        if result.returncode == 0:
            continue

        failures += 1
        detail = result.stderr.strip() or result.stdout.strip() or "git clone failed"
        print(f"{repo.name}: clone failed: {detail}", file=sys.stderr)
        if not repo.optional and not args.degraded:
            return result.returncode or 1

    if failures:
        print(f"clone completed in degraded mode with {failures} unavailable repo(s)")
    return 0


def cmd_bootstrap(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    actions: list[dict] = []
    errors: list[str] = []
    warnings: list[str] = []

    if not args.no_gitignore:
        entries = update_gitignore(family, repos)
        actions.append({"action": "gitignore", "status": "ok", "entries": entries})

    for repo in repos:
        state = inspect_repo(family, repo)
        if state.missing:
            clone_repo_for_bootstrap(family, repo, args.degraded, actions, errors, warnings)
            continue

        if not state.is_git_repo:
            errors.append(f"{repo.name}: path exists but is not a Git repo: {state.abs_path}")
            actions.append({"repo": repo.name, "action": "clone", "status": "error", "detail": "path is not a Git repo"})
        else:
            actions.append({"repo": repo.name, "action": "clone", "status": "skipped", "detail": "already present"})

    if not args.skip_fetch:
        for repo in repos:
            state = inspect_repo(family, repo)
            if state.unavailable:
                if state.repo.optional:
                    warnings.append(f"{repo.name}: unavailable; skipped fetch")
                else:
                    errors.append(f"{repo.name}: unavailable; skipped fetch")
                continue

            result = git_output(state.abs_path, "fetch", "--all", "--prune")
            if result.returncode == 0:
                actions.append({"repo": repo.name, "action": "fetch", "status": "ok"})
            else:
                detail = result.stderr.strip() or result.stdout.strip() or "git fetch failed"
                target = warnings if repo.optional else errors
                target.append(f"{repo.name}: fetch failed: {detail}")
                actions.append({"repo": repo.name, "action": "fetch", "status": "warning" if repo.optional else "error", "detail": detail})

    lock = load_lockfile(family.root)
    if lock is None:
        warnings.append(f"no {LOCK_FILE} found; bootstrap cannot verify pinned SHAs")
    else:
        verify_lockfile_commits(family, repos, lock, actions, errors, warnings)

    states = [inspect_repo(family, repo) for repo in repos]
    exit_code = 1 if errors else 0

    if args.json:
        print_json(
            {
                "ok": exit_code == 0,
                "family": family.name,
                "root": str(family.root),
                "errors": errors,
                "warnings": warnings,
                "actions": actions,
                "repos": [repo_state_to_dict(state) for state in states],
            }
        )
        return exit_code

    print("Bootstrap:")
    for action in actions:
        label = action.get("repo", "workspace")
        detail = action.get("detail")
        suffix = f": {detail}" if detail else ""
        print(f"  - {label}: {action['action']} {action['status']}{suffix}")

    if errors:
        print()
        print("Errors:")
        for error in errors:
            print(f"  - {error}")

    if warnings:
        print()
        print("Warnings:")
        for warning in warnings:
            print(f"  - {warning}")

    return exit_code


def cmd_ignore(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    entries = update_gitignore(family, repos)
    payload = {
        "family": family.name,
        "root": str(family.root),
        "gitignore": str(family.root / GITIGNORE_FILE),
        "entries": entries,
    }

    if args.json:
        print_json(payload)
    else:
        print(f"updated {family.root / GITIGNORE_FILE}")
        for entry in entries:
            print(f"  - {entry}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    states = [inspect_repo(family, repo) for repo in repos]

    if args.json:
        print_json(
            {
                "family": family.name,
                "root": str(family.root),
                "repos": [repo_state_to_dict(state) for state in states],
            }
        )
        return 0

    print(f"Family: {family.name}")
    print(f"Root:   {family.root}")
    print()
    print_status(states)
    return 0


def cmd_tree(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    states = [inspect_repo(family, repo) for repo in repos]
    print_tree(family, states)
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    snapshot_id = args.id or "bundle-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return write_snapshot(family, repos, snapshot_id, args.allow_dirty, args.include_missing)


def cmd_check(args: argparse.Namespace) -> int:
    family = load_family()
    lock = load_lockfile(family.root)
    repos = select_repos(family, args.selectors)
    states = [inspect_repo(family, repo) for repo in repos]
    errors, warnings = collect_findings(family, states, lock)
    exit_code = 1 if errors or (args.strict and warnings) else 0

    if args.json:
        print_json(
            {
                "ok": exit_code == 0,
                "family": family.name,
                "root": str(family.root),
                "errors": errors,
                "warnings": warnings,
                "repos": [repo_state_to_dict(state) for state in states],
            }
        )
        return exit_code

    if errors:
        print("Errors:")
        for error in errors:
            print(f"  - {error}")

    if warnings:
        print("Warnings:")
        for warning in warnings:
            print(f"  - {warning}")

    if not errors and not warnings:
        print("OK: family workspace matches manifest and lockfile")
        return 0

    if exit_code:
        return exit_code

    print("OK with warnings")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    checks, errors, warnings = run_doctor()
    exit_code = 1 if errors or (args.strict and warnings) else 0

    if args.json:
        print_json(
            {
                "ok": exit_code == 0,
                "errors": errors,
                "warnings": warnings,
                "checks": checks,
            }
        )
        return exit_code

    print_table(
        ["check", "status", "detail"],
        [[check["name"], check["status"], check["detail"]] for check in checks],
    )

    if errors:
        print()
        print("Errors:")
        for error in errors:
            print(f"  - {error}")

    if warnings:
        print()
        print("Warnings:")
        for warning in warnings:
            print(f"  - {warning}")

    return exit_code


def cmd_diff(args: argparse.Namespace) -> int:
    family = load_family()
    lock = load_lockfile(family.root)
    repos = select_repos(family, args.selectors)
    states = [inspect_repo(family, repo) for repo in repos]
    entries = collect_diff_entries(lock, states)
    errors = [entry["detail"] for entry in entries if entry["severity"] == "error"]
    warnings = [entry["detail"] for entry in entries if entry["severity"] == "warning"]
    changed = [entry for entry in entries if entry["state"] == "changed"]
    exit_code = 1 if errors or changed else 0

    if args.json:
        print_json(
            {
                "ok": exit_code == 0,
                "family": family.name,
                "root": str(family.root),
                "errors": errors,
                "warnings": warnings,
                "repos": entries,
            }
        )
        return exit_code

    print_table(
        ["role", "domain", "locked", "current", "state"],
        [
            [
                entry["role"],
                entry["domain"],
                shorten_sha(entry["locked"]),
                shorten_sha(entry["current"]),
                entry["state"],
            ]
            for entry in entries
        ],
    )

    return exit_code


def cmd_paths(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    states = [inspect_repo(family, repo) for repo in repos]

    if args.json:
        print_json(
            {
                "family": family.name,
                "root": str(family.root),
                "repos": [repo_path_to_dict(state) for state in states],
            }
        )
        return 0

    print_table(
        ["role", "domain", "path", "abs_path", "state"],
        [
            [
                state.repo.name,
                state.repo.domain,
                str(state.repo.path),
                str(state.abs_path),
                repo_state_label(state),
            ]
            for state in states
        ],
    )
    return 0


def cmd_branch(args: argparse.Namespace) -> int:
    selectors, branch_name = split_selector_name_args(args.items)
    family = load_family()
    repos = select_repos(family, selectors)
    return run_repo_git_command(family, repos, f"creating branch {branch_name}", ["switch", "-c", branch_name])


def cmd_switch(args: argparse.Namespace) -> int:
    selectors, branch_name = split_selector_name_args(args.items)
    family = load_family()
    repos = select_repos(family, selectors)
    return run_repo_git_command(family, repos, f"switching to {branch_name}", ["switch", branch_name])


def cmd_fetch(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    git_args = ["fetch"]
    if args.prune:
        git_args.append("--prune")
    return run_repo_git_command(family, repos, "fetching", git_args)


def cmd_pull(args: argparse.Namespace) -> int:
    if args.ff_only and args.rebase:
        raise RfError("--ff-only and --rebase cannot be used together")

    family = load_family()
    repos = select_repos(family, args.selectors)
    git_args = ["pull"]
    if args.ff_only:
        git_args.append("--ff-only")
    if args.rebase:
        git_args.append("--rebase")
    return run_repo_git_command(family, repos, "pulling", git_args)


def cmd_commit(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    failures = 0
    commits = 0

    for repo in repos:
        state = inspect_repo(family, repo)
        if state.unavailable:
            failures += handle_unavailable_repo(state, "commit")
            continue

        if not state.dirty and not args.allow_empty:
            print(f"{repo.name}: clean; skipped")
            continue

        if args.all:
            add_result = git_output(state.abs_path, "add", "-A")
            if add_result.returncode != 0:
                failures += 1
                print_git_failure(repo.name, "git add -A failed", add_result)
                continue

        command = ["git", "-C", str(state.abs_path), "commit", "-m", args.message]
        if args.allow_empty:
            command.append("--allow-empty")

        print(f"{repo.name}: committing")
        result = run(command)
        if result.returncode != 0:
            failures += 1
            print_git_failure(repo.name, "commit failed", result)
            continue

        commits += 1
        print_indented(result.stdout.strip())

    print(f"committed {commits} repo(s)")
    return 1 if failures else 0


def cmd_push(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    failures = 0
    pushes = 0

    for repo in repos:
        state = inspect_repo(family, repo)
        if state.unavailable:
            failures += handle_unavailable_repo(state, "push")
            continue

        command = ["git", "-C", str(state.abs_path), "push"]
        if args.set_upstream:
            if not state.branch:
                failures += 1
                print(f"{repo.name}: cannot set upstream from detached HEAD", file=sys.stderr)
                continue
            command.extend(["-u", args.remote, state.branch])

        print(f"{repo.name}: pushing")
        result = run(command)
        if result.returncode != 0:
            failures += 1
            print_git_failure(repo.name, "push failed", result)
            continue

        pushes += 1
        print_indented(result.stdout.strip())
        print_indented(result.stderr.strip())

    print(f"pushed {pushes} repo(s)")
    return 1 if failures else 0


def cmd_repair(args: argparse.Namespace) -> int:
    family = load_family()
    lock = load_lockfile(family.root)
    repos = select_repos(family, args.selectors)
    snapshot_id = args.id or read_snapshot_id(lock)
    if not snapshot_id:
        snapshot_id = "repair-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

    return write_snapshot(
        family,
        repos,
        snapshot_id,
        args.allow_dirty,
        args.include_missing,
        status="repaired",
    )


def cmd_revert(args: argparse.Namespace) -> int:
    family = load_family()
    lock = load_lockfile(family.root)
    if lock is None:
        raise RfError(f"no {LOCK_FILE} found; run rf snapshot or rf bundle start first")

    locked_repos = read_locked_repos(lock)
    repos = select_repos(family, args.selectors)
    failures = 0
    reverts = 0

    for repo in repos:
        state = inspect_repo(family, repo)
        if state.unavailable:
            failures += handle_unavailable_repo(state, "revert")
            continue

        if state.dirty:
            failures += 1
            print(f"{repo.name}: dirty worktree; commit/stash changes before revert", file=sys.stderr)
            continue

        locked = locked_repos.get(repo.name)
        if not isinstance(locked, dict):
            failures += 1
            print(f"{repo.name}: no lockfile entry to revert", file=sys.stderr)
            continue

        locked_head = locked.get("head")
        if not isinstance(locked_head, str) or not locked_head:
            failures += 1
            print(f"{repo.name}: lockfile entry has no head to revert", file=sys.stderr)
            continue

        print(f"{repo.name}: reverting {locked_head[:10]}")
        result = git_output(state.abs_path, "revert", "--no-edit", locked_head)
        if result.returncode != 0:
            failures += 1
            print_git_failure(repo.name, "revert failed", result)
            continue

        reverts += 1
        print_indented(result.stdout.strip())

    if failures:
        print(f"reverted {reverts} repo(s), {failures} failed", file=sys.stderr)
        return 1

    if args.no_mark:
        print(f"reverted {reverts} repo(s)")
        return 0

    snapshot_id = read_snapshot_id(lock) or "revert-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return write_snapshot(family, repos, snapshot_id, allow_dirty=False, include_missing=False, status="reverted")


def cmd_pr(args: argparse.Namespace) -> int:
    family = load_family()
    lock = load_lockfile(family.root)
    repos = select_repos(family, args.selectors)
    snapshot_id = read_snapshot_id(lock)
    title = args.title or "Family bundle"
    body = args.body or default_pr_body(snapshot_id)
    failures = 0
    created = 0

    for repo in repos:
        state = inspect_repo(family, repo)
        if state.unavailable:
            failures += handle_unavailable_repo(state, "pr")
            if failures and not args.continue_on_error:
                return 1
            continue

        command = ["gh", "pr", "create", "--title", title, "--body", body]
        if args.base:
            command.extend(["--base", args.base])
        if args.draft:
            command.append("--draft")

        print(f"{repo.name}: creating PR")
        result = run_in_cwd(command, state.abs_path)
        if result.returncode != 0:
            failures += 1
            print_git_failure(repo.name, "PR create failed", result)
            if not args.continue_on_error:
                return result.returncode or 1
            continue

        created += 1
        print_indented(result.stdout.strip())

    print(f"created {created} pull request(s)")
    return 1 if failures else 0


def cmd_exec(args: argparse.Namespace) -> int:
    selectors, command = split_exec_args(args.items)
    if not command:
        raise RfError("usage: rf exec [selector...] -- <command>")

    family = load_family()
    repos = select_repos(family, selectors)
    exit_code = 0

    for repo in repos:
        state = inspect_repo(family, repo)
        if state.unavailable:
            label = "missing" if state.missing else "not a Git repo"
            print(f"{repo.name}: skipped ({label})", file=sys.stderr)
            if not repo.optional:
                exit_code = 1
            continue

        print(f"==> {repo.name} ({repo.domain})")
        process = subprocess.run(command, cwd=state.abs_path)
        if process.returncode != 0 and exit_code == 0:
            exit_code = process.returncode

    return exit_code


def cmd_bundle_start(args: argparse.Namespace) -> int:
    family = load_family()
    repos = select_repos(family, args.selectors)
    return write_snapshot(family, repos, args.id, args.allow_dirty, args.include_missing)


def cmd_bundle_status(args: argparse.Namespace) -> int:
    family = load_family()
    lock = load_lockfile(family.root)
    repos = select_repos(family, args.selectors)
    states = [inspect_repo(family, repo) for repo in repos]
    errors, warnings = collect_findings(family, states, lock)
    recorded_status = read_recorded_bundle_status(lock)
    computed_status = compute_bundle_status(lock, errors, warnings)
    snapshot_id = read_snapshot_id(lock)

    if args.json:
        print_json(
            {
                "ok": computed_status in {"complete", "repaired", "reverted"},
                "family": family.name,
                "root": str(family.root),
                "snapshot_id": snapshot_id,
                "recorded_status": recorded_status,
                "computed_status": computed_status,
                "errors": errors,
                "warnings": warnings,
                "repos": [repo_state_to_dict(state) for state in states],
            }
        )
        return 0 if computed_status in {"complete", "repaired", "reverted"} else 1

    print(f"Bundle:          {snapshot_id or '(none)'}")
    print(f"Recorded status: {recorded_status or '(none)'}")
    print(f"Computed status: {computed_status}")

    if errors:
        print()
        print("Errors:")
        for error in errors:
            print(f"  - {error}")

    if warnings:
        print()
        print("Warnings:")
        for warning in warnings:
            print(f"  - {warning}")

    return 0 if computed_status in {"complete", "repaired", "reverted"} else 1


def cmd_bundle_mark(args: argparse.Namespace) -> int:
    family = load_family()
    update_recorded_bundle_status(family.root, args.status)
    print(f"marked bundle {args.status}")
    return 0


def load_family() -> FamilyConfig:
    return load_family_at(find_family_root(Path.cwd()))


def load_family_at(root: Path) -> FamilyConfig:
    root = root.resolve()
    manifest_path = root / CONFIG_FILE
    data = read_toml(manifest_path)

    family_table = data.get("family")
    if not isinstance(family_table, dict):
        raise RfError(f"{CONFIG_FILE}: missing [family] table")

    family_name = family_table.get("name")
    if not isinstance(family_name, str) or not family_name.strip():
        raise RfError(f"{CONFIG_FILE}: family.name must be a non-empty string")

    repos_table = data.get("repos")
    if not isinstance(repos_table, dict) or not repos_table:
        raise RfError(f"{CONFIG_FILE}: missing [repos.<role>] tables")

    explicit_domains = parse_domains(data.get("domains"))
    repos = []
    for name, raw_repo in repos_table.items():
        if not ROLE_RE.match(name):
            raise RfError(f"{CONFIG_FILE}: repo role {name!r} must use letters, numbers, hyphen, or underscore")
        if not isinstance(raw_repo, dict):
            raise RfError(f"{CONFIG_FILE}: [repos.{name}] must be a table")

        url = raw_repo.get("url")
        if not isinstance(url, str) or not url.strip():
            raise RfError(f"{CONFIG_FILE}: repos.{name}.url must be a non-empty string")

        raw_path = raw_repo.get("path", name)
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise RfError(f"{CONFIG_FILE}: repos.{name}.path must be a non-empty string")

        raw_domain = raw_repo.get("domain")
        visibility = raw_repo.get("visibility")
        if raw_domain is None:
            raw_domain = visibility or "private"
        if not isinstance(raw_domain, str) or not raw_domain.strip():
            raise RfError(f"{CONFIG_FILE}: repos.{name}.domain must be a non-empty string")
        domain = raw_domain.strip()
        if not DOMAIN_RE.match(domain):
            raise RfError(f"{CONFIG_FILE}: repos.{name}.domain must look like public or private.security")

        if visibility is None:
            visibility = domain.split(".", 1)[0]
        if not isinstance(visibility, str) or not visibility.strip():
            raise RfError(f"{CONFIG_FILE}: repos.{name}.visibility must be a non-empty string")

        optional = raw_repo.get("optional", False)
        if not isinstance(optional, bool):
            raise RfError(f"{CONFIG_FILE}: repos.{name}.optional must be true or false")

        repos.append(
            RepoConfig(
                name=name,
                url=url,
                path=Path(raw_path),
                visibility=visibility,
                domain=domain,
                optional=optional,
            )
        )

    domains = merge_domains(explicit_domains, (repo.domain for repo in repos))
    return FamilyConfig(root=root, name=family_name, domains=tuple(domains), repos=tuple(repos))


def parse_domains(raw_domains: object) -> list[DomainConfig]:
    if raw_domains is None:
        return []
    if not isinstance(raw_domains, dict):
        raise RfError(f"{CONFIG_FILE}: [domains] must be a table")

    domains: list[DomainConfig] = []

    def walk(segment: str, raw_domain: object, prefix: str = "") -> None:
        if not ROLE_RE.match(segment):
            raise RfError(f"{CONFIG_FILE}: domain segment {segment!r} must use letters, numbers, hyphen, or underscore")
        if not isinstance(raw_domain, dict):
            raise RfError(f"{CONFIG_FILE}: domains.{segment} must be a table")

        full_name = f"{prefix}.{segment}" if prefix else segment
        description = raw_domain.get("description", "")
        if not isinstance(description, str):
            raise RfError(f"{CONFIG_FILE}: domains.{full_name}.description must be a string")
        domains.append(DomainConfig(name=full_name, description=description))

        for child_segment, child_raw in raw_domain.items():
            if child_segment == "description":
                continue
            if not isinstance(child_raw, dict):
                raise RfError(f"{CONFIG_FILE}: domains.{full_name}.{child_segment} must be a table")
            walk(child_segment, child_raw, full_name)

    for segment, raw_domain in raw_domains.items():
        walk(segment, raw_domain)

    return domains


def merge_domains(explicit_domains: list[DomainConfig], repo_domains: Iterable[str]) -> list[DomainConfig]:
    merged: dict[str, DomainConfig] = {}

    def add(name: str, description: str = "") -> None:
        for ancestor in expand_domain_names(name):
            merged.setdefault(ancestor, DomainConfig(name=ancestor))
        if description or name not in merged:
            merged[name] = DomainConfig(name=name, description=description)

    for domain in explicit_domains:
        add(domain.name, domain.description)

    for domain in repo_domains:
        add(domain)

    return sorted(merged.values(), key=lambda domain: domain.name)


def expand_domain_names(name: str) -> list[str]:
    parts = name.split(".")
    return [".".join(parts[:index]) for index in range(1, len(parts) + 1)]


def read_toml(path: Path) -> dict:
    if tomllib is None:
        raise RfError("Python 3.11+ is required for TOML support")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RfError(f"no {CONFIG_FILE} found; run rf init first") from exc
    except tomllib.TOMLDecodeError as exc:
        raise RfError(f"{path}: invalid TOML: {exc}") from exc


def find_family_root(start: Path) -> Path:
    current = start.resolve()
    if current.is_file():
        current = current.parent

    for candidate in (current, *current.parents):
        if (candidate / CONFIG_FILE).is_file():
            return candidate

    raise RfError(f"no {CONFIG_FILE} found; run rf init first")


def load_lockfile(root: Path) -> dict | None:
    path = root / LOCK_FILE
    if not path.exists():
        return None
    try:
        return read_toml(path)
    except RfError as exc:
        raise RfError(f"{LOCK_FILE}: {exc}") from exc


def read_locked_repos(lock: dict) -> dict:
    raw_repos = lock.get("repos")
    if not isinstance(raw_repos, dict):
        raise RfError(f"{LOCK_FILE}: missing [repos] table")
    return raw_repos


def select_repos(family: FamilyConfig, selectors: Iterable[str]) -> tuple[RepoConfig, ...]:
    selector_list = list(selectors)
    if not selector_list:
        return family.repos

    repos_by_name = {repo.name: repo for repo in family.repos}
    selected_names: set[str] = set()
    unknown: list[str] = []

    for selector in selector_list:
        matched = False
        if selector in repos_by_name:
            selected_names.add(selector)
            matched = True

        for repo in family.repos:
            if domain_matches(repo.domain, selector) or repo.visibility == selector:
                selected_names.add(repo.name)
                matched = True

        if not matched:
            unknown.append(selector)

    if unknown:
        valid = sorted({repo.name for repo in family.repos} | {domain.name for domain in family.domains})
        raise RfError(f"unknown selector(s): {', '.join(unknown)}; valid roles/domains: {', '.join(valid)}")

    return tuple(repo for repo in family.repos if repo.name in selected_names)


def domain_matches(domain: str, selector: str) -> bool:
    return domain == selector or domain.startswith(selector + ".")


def resolve_repo_path(family: FamilyConfig, repo: RepoConfig) -> Path:
    if repo.path.is_absolute():
        return repo.path
    return family.root / repo.path


def inspect_repo(family: FamilyConfig, repo: RepoConfig) -> RepoState:
    path = resolve_repo_path(family, repo)
    if not path.exists():
        return RepoState(repo=repo, abs_path=path, exists=False, is_git_repo=False)

    is_git = git_output(path, "rev-parse", "--is-inside-work-tree").stdout.strip() == "true"
    if not is_git:
        return RepoState(repo=repo, abs_path=path, exists=True, is_git_repo=False)

    branch = git_output(path, "branch", "--show-current").stdout.strip() or None
    head_result = git_output(path, "rev-parse", "HEAD")
    head = head_result.stdout.strip() if head_result.returncode == 0 else None
    dirty = bool(git_output(path, "status", "--porcelain=v1").stdout.strip())

    upstream_result = git_output(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    upstream = upstream_result.stdout.strip() if upstream_result.returncode == 0 else None
    ahead = behind = None
    if upstream:
        counts = git_output(path, "rev-list", "--left-right", "--count", f"{upstream}...HEAD")
        if counts.returncode == 0:
            parts = counts.stdout.split()
            if len(parts) == 2 and all(part.isdigit() for part in parts):
                behind = int(parts[0])
                ahead = int(parts[1])

    return RepoState(
        repo=repo,
        abs_path=path,
        exists=True,
        is_git_repo=True,
        branch=branch,
        head=head,
        dirty=dirty,
        upstream=upstream,
        ahead=ahead,
        behind=behind,
    )


def git_output(cwd: Path, *args: str) -> GitResult:
    return run(["git", "-C", str(cwd), *args])


def run(command: list[str]) -> GitResult:
    try:
        process = subprocess.run(command, text=True, capture_output=True)
    except FileNotFoundError as exc:
        return GitResult(returncode=127, stdout="", stderr=str(exc))
    return GitResult(
        returncode=process.returncode,
        stdout=process.stdout,
        stderr=process.stderr,
    )


def run_in_cwd(command: list[str], cwd: Path) -> GitResult:
    try:
        process = subprocess.run(command, cwd=cwd, text=True, capture_output=True)
    except FileNotFoundError as exc:
        return GitResult(returncode=127, stdout="", stderr=str(exc))
    return GitResult(
        returncode=process.returncode,
        stdout=process.stdout,
        stderr=process.stderr,
    )


def ensure_git_repo(path: Path) -> bool:
    if (path / ".git").exists():
        return False

    init_result = run(["git", "-C", str(path), "init"])
    if init_result.returncode != 0:
        raise RfError(init_result.stderr.strip() or init_result.stdout.strip() or "git init failed")

    branch_result = run(["git", "-C", str(path), "branch", "-M", "main"])
    if branch_result.returncode != 0:
        raise RfError(branch_result.stderr.strip() or branch_result.stdout.strip() or "git branch -M main failed")

    return True


def create_initial_commit(path: Path) -> bool:
    add_result = run(["git", "-C", str(path), "add", "."])
    if add_result.returncode != 0:
        raise RfError(add_result.stderr.strip() or add_result.stdout.strip() or "git add failed")

    staged = run(["git", "-C", str(path), "diff", "--cached", "--quiet"])
    if staged.returncode == 0:
        return False
    if staged.returncode not in {0, 1}:
        raise RfError(staged.stderr.strip() or staged.stdout.strip() or "git diff --cached failed")

    commit_result = run(["git", "-C", str(path), "commit", "-m", "Initial repo family control repo"])
    if commit_result.returncode != 0:
        raise RfError(commit_result.stderr.strip() or commit_result.stdout.strip() or "git commit failed")
    return True


def normalize_github_remote(value: str) -> str:
    if value.startswith("git@") or value.startswith("https://") or value.startswith("ssh://"):
        return value
    if "/" not in value:
        raise RfError("--github must be owner/name or a Git URL")
    return f"git@github.com:{value}.git"


def ensure_git_remote(path: Path, name: str, url: str) -> None:
    existing = run(["git", "-C", str(path), "remote", "get-url", name])
    if existing.returncode == 0:
        set_result = run(["git", "-C", str(path), "remote", "set-url", name, url])
        if set_result.returncode != 0:
            raise RfError(set_result.stderr.strip() or set_result.stdout.strip() or f"git remote set-url {name} failed")
        return

    add_result = run(["git", "-C", str(path), "remote", "add", name, url])
    if add_result.returncode != 0:
        raise RfError(add_result.stderr.strip() or add_result.stdout.strip() or f"git remote add {name} failed")


def create_github_repo_with_gh(path: Path, repo: str, visibility: str, push: bool) -> str:
    if shutil.which("gh") is None:
        raise RfError("gh is not installed; install GitHub CLI or omit --create-github")
    if "/" not in repo or repo.startswith(("git@", "https://", "ssh://")):
        raise RfError("--create-github requires --github owner/name")

    command = ["gh", "repo", "create", repo, f"--{visibility}", "--source", str(path), "--remote", "origin"]
    if push:
        command.append("--push")

    result = run_in_cwd(command, path)
    if result.returncode != 0:
        raise RfError(result.stderr.strip() or result.stdout.strip() or "gh repo create failed")

    return normalize_github_remote(repo)


def handle_unavailable_repo(state: RepoState, action: str) -> int:
    label = "missing" if state.missing else "not a Git repo"
    print(f"{state.repo.name}: skipped {action} ({label})", file=sys.stderr)
    return 0 if state.repo.optional else 1


def print_git_failure(repo_name: str, summary: str, result: GitResult) -> None:
    detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
    print(f"{repo_name}: {summary}: {detail}", file=sys.stderr)


def print_indented(text: str) -> None:
    if not text:
        return
    for line in text.splitlines():
        print(f"  {line}")


def print_json(payload: dict) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def clone_repo_for_bootstrap(
    family: FamilyConfig,
    repo: RepoConfig,
    degraded: bool,
    actions: list[dict],
    errors: list[str],
    warnings: list[str],
) -> None:
    path = resolve_repo_path(family, repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    result = run(["git", "clone", repo.url, str(path)])
    if result.returncode == 0:
        actions.append({"repo": repo.name, "action": "clone", "status": "ok", "path": str(path)})
        return

    detail = result.stderr.strip() or result.stdout.strip() or "git clone failed"
    status = "warning" if repo.optional or degraded else "error"
    target = warnings if status == "warning" else errors
    target.append(f"{repo.name}: clone failed: {detail}")
    actions.append({"repo": repo.name, "action": "clone", "status": status, "detail": detail})


def verify_lockfile_commits(
    family: FamilyConfig,
    repos: tuple[RepoConfig, ...],
    lock: dict,
    actions: list[dict],
    errors: list[str],
    warnings: list[str],
) -> None:
    locked_repos = read_locked_repos(lock)
    for repo in repos:
        locked = locked_repos.get(repo.name)
        if not isinstance(locked, dict):
            warnings.append(f"{repo.name}: no lockfile entry")
            actions.append({"repo": repo.name, "action": "verify-lock", "status": "warning", "detail": "no lockfile entry"})
            continue

        if locked.get("unavailable"):
            warnings.append(f"{repo.name}: lockfile marks repo unavailable")
            actions.append({"repo": repo.name, "action": "verify-lock", "status": "warning", "detail": "marked unavailable"})
            continue

        locked_head = locked.get("head")
        if not isinstance(locked_head, str) or not locked_head:
            warnings.append(f"{repo.name}: lockfile entry has no head")
            actions.append({"repo": repo.name, "action": "verify-lock", "status": "warning", "detail": "no locked head"})
            continue

        state = inspect_repo(family, repo)
        if state.unavailable:
            target = warnings if repo.optional else errors
            target.append(f"{repo.name}: unavailable; cannot verify locked SHA")
            actions.append({"repo": repo.name, "action": "verify-lock", "status": "warning" if repo.optional else "error"})
            continue

        result = git_output(state.abs_path, "cat-file", "-e", f"{locked_head}^{{commit}}")
        if result.returncode == 0:
            actions.append({"repo": repo.name, "action": "verify-lock", "status": "ok", "head": locked_head})
            continue

        target = warnings if repo.optional else errors
        target.append(f"{repo.name}: locked SHA is not available locally: {locked_head}")
        actions.append(
            {
                "repo": repo.name,
                "action": "verify-lock",
                "status": "warning" if repo.optional else "error",
                "head": locked_head,
            }
        )


def repo_state_to_dict(state: RepoState) -> dict:
    repo = state.repo
    return {
        "role": repo.name,
        "domain": repo.domain,
        "visibility": repo.visibility,
        "path": str(repo.path),
        "abs_path": str(state.abs_path),
        "optional": repo.optional,
        "exists": state.exists,
        "is_git_repo": state.is_git_repo,
        "branch": state.branch,
        "head": state.head,
        "dirty": state.dirty,
        "upstream": state.upstream,
        "ahead": state.ahead,
        "behind": state.behind,
        "state": repo_state_label(state),
    }


def repo_path_to_dict(state: RepoState) -> dict:
    repo = state.repo
    return {
        "role": repo.name,
        "domain": repo.domain,
        "visibility": repo.visibility,
        "path": str(repo.path),
        "abs_path": str(state.abs_path),
        "optional": repo.optional,
        "exists": state.exists,
        "is_git_repo": state.is_git_repo,
        "state": repo_state_label(state),
    }


def repo_state_label(state: RepoState) -> str:
    if state.missing:
        return "missing optional" if state.repo.optional else "missing"
    if not state.is_git_repo:
        return "not git"
    return "dirty" if state.dirty else "clean"


def collect_diff_entries(lock: dict | None, states: list[RepoState]) -> list[dict]:
    locked_repos = lock.get("repos", {}) if isinstance(lock, dict) else {}
    if not isinstance(locked_repos, dict):
        locked_repos = {}

    entries = []
    for state in states:
        repo = state.repo
        locked = locked_repos.get(repo.name)
        locked_head = locked.get("head") if isinstance(locked, dict) else None
        locked_unavailable = bool(locked.get("unavailable")) if isinstance(locked, dict) else False
        current_head = state.head if state.is_git_repo else None
        diff_state = "unchanged"
        severity = "ok"
        detail = f"{repo.name}: unchanged"

        if lock is None:
            diff_state = "no lock"
            severity = "error"
            detail = f"{repo.name}: no {LOCK_FILE} found"
        elif not isinstance(locked, dict):
            diff_state = "no lock entry"
            severity = "warning"
            detail = f"{repo.name}: no lockfile entry"
        elif state.missing:
            diff_state = "missing optional" if repo.optional else "missing"
            severity = "warning" if repo.optional else "error"
            detail = f"{repo.name}: missing at {state.abs_path}"
        elif not state.is_git_repo:
            diff_state = "not git"
            severity = "error"
            detail = f"{repo.name}: path exists but is not a Git repo"
        elif locked_unavailable:
            diff_state = "was unavailable"
            severity = "warning"
            detail = f"{repo.name}: lockfile marked unavailable but repo is present"
        elif not isinstance(locked_head, str) or not locked_head:
            diff_state = "no locked head"
            severity = "warning"
            detail = f"{repo.name}: lockfile entry has no head"
        elif current_head != locked_head:
            diff_state = "changed"
            severity = "warning"
            detail = f"{repo.name}: HEAD changed since snapshot"

        entries.append(
            {
                "role": repo.name,
                "domain": repo.domain,
                "visibility": repo.visibility,
                "path": str(repo.path),
                "locked": locked_head,
                "current": current_head,
                "state": diff_state,
                "severity": severity,
                "detail": detail,
                "dirty": state.dirty,
            }
        )

    return entries


def run_doctor() -> tuple[list[dict], list[str], list[str]]:
    checks: list[dict] = []
    errors: list[str] = []
    warnings: list[str] = []

    def add_check(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})
        if status == "error":
            errors.append(detail)
        elif status == "warning":
            warnings.append(detail)

    git_result = run(["git", "--version"])
    if git_result.returncode == 0:
        add_check("git", "ok", git_result.stdout.strip())
    else:
        add_check("git", "error", git_result.stderr.strip() or "git is not available")

    if shutil.which("gh"):
        gh_result = run(["gh", "--version"])
        detail = gh_result.stdout.splitlines()[0] if gh_result.stdout else "gh available"
        add_check("gh", "ok" if gh_result.returncode == 0 else "warning", detail)
        auth_result = run(["gh", "auth", "status"])
        if auth_result.returncode == 0:
            add_check("gh auth", "ok", "authenticated")
        else:
            add_check("gh auth", "warning", "gh is installed but not authenticated")
    else:
        add_check("gh", "warning", "gh is not installed; rf pr will not work")

    try:
        family = load_family()
    except RfError as exc:
        add_check("manifest", "error", str(exc))
        return checks, errors, warnings

    add_check("manifest", "ok", f"{family.name} at {family.root}")

    duplicate_paths = find_duplicate_repo_paths(family)
    if duplicate_paths:
        add_check("paths", "error", "duplicate repo paths: " + ", ".join(duplicate_paths))
    else:
        add_check("paths", "ok", "repo paths are unique")

    try:
        lock = load_lockfile(family.root)
    except RfError as exc:
        add_check("lockfile", "error", str(exc))
        lock = None

    if lock is None:
        add_check("lockfile", "warning", f"no {LOCK_FILE} found")
    else:
        add_check("lockfile", "ok", f"{LOCK_FILE} is parseable")

    states = [inspect_repo(family, repo) for repo in family.repos]
    check_errors, check_warnings = collect_findings(family, states, lock)
    if check_errors:
        add_check("workspace", "error", "; ".join(check_errors))
    elif check_warnings:
        add_check("workspace", "warning", "; ".join(check_warnings))
    else:
        add_check("workspace", "ok", "workspace matches manifest and lockfile")

    return checks, errors, warnings


def find_duplicate_repo_paths(family: FamilyConfig) -> list[str]:
    seen: dict[str, str] = {}
    duplicates: list[str] = []
    for repo in family.repos:
        path_key = str(resolve_repo_path(family, repo).resolve()).casefold()
        if path_key in seen:
            duplicates.append(f"{seen[path_key]} and {repo.name} -> {repo.path}")
        else:
            seen[path_key] = repo.name
    return duplicates


def update_gitignore(family: FamilyConfig, repos: Iterable[RepoConfig]) -> list[str]:
    entries = gitignore_entries_for_repos(family, repos)
    path = family.root / GITIGNORE_FILE
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    cleaned = remove_managed_gitignore_block(existing)
    lines = cleaned.splitlines()

    while lines and not lines[-1].strip():
        lines.pop()

    if entries:
        if lines:
            lines.append("")
        lines.append(GITIGNORE_BEGIN)
        lines.extend(entries)
        lines.append(GITIGNORE_END)

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return entries


def gitignore_entries_for_repos(family: FamilyConfig, repos: Iterable[RepoConfig]) -> list[str]:
    root = family.root.resolve()
    entries: set[str] = set()
    for repo in repos:
        target = resolve_repo_path(family, repo).resolve()
        try:
            relative = target.relative_to(root)
        except ValueError:
            continue

        if not relative.parts:
            continue
        entries.add("/" + relative.as_posix().rstrip("/") + "/")

    return sorted(entries)


def remove_managed_gitignore_block(content: str) -> str:
    lines = content.splitlines()
    kept: list[str] = []
    skipping = False

    for line in lines:
        if line.strip() == GITIGNORE_BEGIN:
            skipping = True
            continue
        if line.strip() == GITIGNORE_END:
            skipping = False
            continue
        if not skipping:
            kept.append(line)

    return "\n".join(kept)


def shorten_sha(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "-"
    return value[:10]


def write_snapshot(
    family: FamilyConfig,
    repos: tuple[RepoConfig, ...],
    snapshot_id: str,
    allow_dirty: bool,
    include_missing: bool,
    status: str = "complete",
) -> int:
    states = [inspect_repo(family, repo) for repo in repos]
    errors: list[str] = []

    for state in states:
        repo = state.repo
        if state.unavailable:
            if repo.optional or include_missing:
                continue
            errors.append(f"{repo.name}: unavailable at {state.abs_path}")
            continue
        if state.dirty and not allow_dirty:
            errors.append(f"{repo.name}: dirty; commit/stash changes or use --allow-dirty")

    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 1

    lock_text = render_lockfile(family, states, snapshot_id, status)
    lock_path = family.root / LOCK_FILE
    lock_path.write_text(lock_text, encoding="utf-8")
    print(f"wrote {lock_path}")
    return 0


def collect_findings(
    family: FamilyConfig,
    states: list[RepoState],
    lock: dict | None,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    selected_names = {state.repo.name for state in states}

    locked_repos = {}
    if lock is not None:
        raw_locked = lock.get("repos", {})
        if isinstance(raw_locked, dict):
            locked_repos = raw_locked
        else:
            warnings.append(f"{LOCK_FILE}: [repos] is not a table")

    for state in states:
        repo = state.repo
        if state.missing:
            target = warnings if repo.optional else errors
            target.append(f"{repo.name}: missing at {state.abs_path}")
            continue

        if not state.is_git_repo:
            errors.append(f"{repo.name}: path exists but is not a Git repo: {state.abs_path}")
            continue

        if state.dirty:
            warnings.append(f"{repo.name}: dirty worktree")

        locked = locked_repos.get(repo.name)
        if lock is not None and not isinstance(locked, dict):
            warnings.append(f"{repo.name}: no lockfile entry")
            continue

        if isinstance(locked, dict):
            locked_head = locked.get("head")
            locked_unavailable = locked.get("unavailable", False)
            if locked_unavailable:
                warnings.append(f"{repo.name}: lockfile marked unavailable but repo is present")
            elif locked_head and state.head and locked_head != state.head:
                warnings.append(f"{repo.name}: HEAD changed since snapshot")

    manifest_repo_names = {repo.name for repo in family.repos}
    states_by_name = {state.repo.name: state for state in states}
    repos_by_name = {repo.name: repo for repo in family.repos}
    for name, locked in locked_repos.items():
        if name not in manifest_repo_names:
            warnings.append(f"{name}: lockfile entry has no manifest repo")
        elif name in selected_names and isinstance(locked, dict) and locked.get("unavailable"):
            repo = repos_by_name[name]
            state = states_by_name[name]
            if not state.unavailable and not repo.optional:
                warnings.append(f"{name}: required repo was unavailable in snapshot")

    return errors, warnings


def split_exec_args(items: list[str]) -> tuple[list[str], list[str]]:
    if "--" not in items:
        return [], items
    separator = items.index("--")
    return items[:separator], items[separator + 1 :]


def split_selector_name_args(items: list[str]) -> tuple[list[str], str]:
    if not items:
        raise RfError("expected a branch name")
    branch_name = items[-1]
    selectors = items[:-1]
    if not branch_name.strip():
        raise RfError("branch name must be non-empty")
    return selectors, branch_name


def run_repo_git_command(
    family: FamilyConfig,
    repos: tuple[RepoConfig, ...],
    action: str,
    git_args: list[str],
) -> int:
    failures = 0
    successes = 0

    for repo in repos:
        state = inspect_repo(family, repo)
        if state.unavailable:
            failures += handle_unavailable_repo(state, action)
            continue

        print(f"{repo.name}: {action}")
        result = git_output(state.abs_path, *git_args)
        if result.returncode != 0:
            failures += 1
            print_git_failure(repo.name, f"{action} failed", result)
            continue

        successes += 1
        print_indented(result.stdout.strip())
        print_indented(result.stderr.strip())

    print(f"{action} completed for {successes} repo(s)")
    return 1 if failures else 0


def read_snapshot_id(lock: dict | None) -> str | None:
    if lock is None:
        return None
    snapshot = lock.get("snapshot")
    if not isinstance(snapshot, dict):
        return None
    snapshot_id = snapshot.get("id")
    return snapshot_id if isinstance(snapshot_id, str) else None


def read_recorded_bundle_status(lock: dict | None) -> str | None:
    if lock is None:
        return None
    snapshot = lock.get("snapshot")
    if not isinstance(snapshot, dict):
        return None
    status = snapshot.get("status")
    if isinstance(status, str) and status in BUNDLE_STATUSES:
        return status
    return None


def compute_bundle_status(lock: dict | None, errors: list[str], warnings: list[str]) -> str:
    if lock is None or errors or warnings:
        return "incomplete"
    recorded_status = read_recorded_bundle_status(lock)
    if recorded_status in {"repaired", "reverted"}:
        return recorded_status
    return "complete"


def default_pr_body(snapshot_id: str | None) -> str:
    if snapshot_id:
        return f"Part of a repo-family bundle.\n\nBundle: {snapshot_id}"
    return "Part of a repo-family bundle."


def update_recorded_bundle_status(root: Path, status: str) -> None:
    if status not in BUNDLE_STATUSES:
        raise RfError(f"status must be one of: {', '.join(sorted(BUNDLE_STATUSES))}")

    lock_path = root / LOCK_FILE
    if not lock_path.exists():
        raise RfError(f"no {LOCK_FILE} found; run rf snapshot or rf bundle start first")

    lines = lock_path.read_text(encoding="utf-8").splitlines()
    snapshot_index = None
    status_index = None
    insert_index = None

    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "[snapshot]":
            snapshot_index = index
            insert_index = index + 1
            continue

        if snapshot_index is None:
            continue

        if stripped.startswith("[") and stripped.endswith("]"):
            break

        if stripped.startswith("status"):
            status_index = index
            break

        if stripped:
            insert_index = index + 1

    if snapshot_index is None:
        raise RfError(f"{LOCK_FILE}: missing [snapshot] table")

    status_line = f"status = {toml_string(status)}"
    if status_index is not None:
        lines[status_index] = status_line
    else:
        lines.insert(insert_index or snapshot_index + 1, status_line)

    lock_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def print_tree(family: FamilyConfig, states: list[RepoState]) -> None:
    descriptions = {domain.name: domain.description for domain in family.domains}
    root = new_tree_node()

    for state in states:
        node = root
        for domain_name in expand_domain_names(state.repo.domain):
            segment = domain_name.split(".")[-1]
            node = node["children"].setdefault(segment, new_tree_node(domain_name))
        node["states"].append(state)

    print(family.name)
    entries = tree_entries(root)
    if not entries:
        print("`-- (no repos)")
        return

    for index, entry in enumerate(entries):
        print_tree_entry(entry, descriptions, "", index == len(entries) - 1)


def new_tree_node(full_name: str = "") -> dict:
    return {"name": full_name, "children": {}, "states": []}


def tree_entries(node: dict) -> list[tuple[str, object]]:
    domains = [("domain", child) for _, child in sorted(node["children"].items())]
    repos = [("repo", state) for state in sorted(node["states"], key=lambda state: state.repo.name)]
    return domains + repos


def print_tree_entry(entry: tuple[str, object], descriptions: dict[str, str], prefix: str, is_last: bool) -> None:
    connector = "`-- " if is_last else "|-- "
    next_prefix = prefix + ("    " if is_last else "|   ")
    kind, value = entry

    if kind == "repo":
        state = value
        if not isinstance(state, RepoState):
            return
        print(prefix + connector + format_tree_repo(state))
        return

    node = value
    if not isinstance(node, dict):
        return
    full_name = node["name"]
    label = full_name.split(".")[-1] if full_name else "(root)"
    description = descriptions.get(full_name, "")
    if description:
        label += f" - {description}"
    print(prefix + connector + label)

    entries = tree_entries(node)
    for index, child in enumerate(entries):
        print_tree_entry(child, descriptions, next_prefix, index == len(entries) - 1)


def format_tree_repo(state: RepoState) -> str:
    repo = state.repo
    if state.missing:
        state_label = "missing optional" if repo.optional else "missing"
        return f"{repo.name} [{repo.visibility}] {state_label} path={repo.path}"
    if not state.is_git_repo:
        return f"{repo.name} [{repo.visibility}] not git path={repo.path}"

    branch = state.branch or "detached"
    head = state.head[:10] if state.head else "(none)"
    dirty = "dirty" if state.dirty else "clean"
    return f"{repo.name} [{repo.visibility}] {dirty} {branch} {head} path={repo.path}"


def print_status(states: Iterable[RepoState]) -> None:
    rows = []
    for state in states:
        repo = state.repo
        if state.missing:
            state_label = "missing optional" if repo.optional else "missing"
            rows.append([repo.name, repo.domain, repo.visibility, str(repo.path), "-", "-", state_label, "-"])
            continue

        if not state.is_git_repo:
            rows.append([repo.name, repo.domain, repo.visibility, str(repo.path), "-", "-", "not git", "-"])
            continue

        branch = state.branch or "detached"
        head = state.head[:10] if state.head else "(none)"
        dirty = "dirty" if state.dirty else "clean"
        sync = "-"
        if state.ahead is not None and state.behind is not None:
            sync = f"+{state.ahead}/-{state.behind}"
        rows.append([repo.name, repo.domain, repo.visibility, str(repo.path), branch, head, dirty, sync])

    print_table(["role", "domain", "visibility", "path", "branch", "head", "state", "sync"], rows)


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    if not rows:
        print("(no repos)")
        return

    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)))


def render_lockfile(family: FamilyConfig, states: list[RepoState], snapshot_id: str, status: str) -> str:
    created_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    lines = [
        "# Generated by rf snapshot.",
        "# This records one coordinated repo-family state; it does not make Git atomic.",
        "",
        "[snapshot]",
        f"id = {toml_string(snapshot_id)}",
        f"status = {toml_string(status)}",
        f"family = {toml_string(family.name)}",
        f"created_at = {toml_string(created_at)}",
        "",
    ]

    for state in states:
        repo = state.repo
        lines.extend(
            [
                f"[repos.{repo.name}]",
                f"path = {toml_string(str(repo.path))}",
                f"domain = {toml_string(repo.domain)}",
                f"visibility = {toml_string(repo.visibility)}",
                f"optional = {toml_bool(repo.optional)}",
            ]
        )
        if state.unavailable:
            lines.append("unavailable = true")
        else:
            lines.extend(
                [
                    f"branch = {toml_string(state.branch or 'detached')}",
                    f"head = {toml_string(state.head or '')}",
                    f"dirty = {toml_bool(bool(state.dirty))}",
                ]
            )
            if state.upstream:
                lines.append(f"upstream = {toml_string(state.upstream)}")
            if state.ahead is not None and state.behind is not None:
                lines.append(f"ahead = {state.ahead}")
                lines.append(f"behind = {state.behind}")
        lines.append("")

    return "\n".join(lines)


def default_manifest(name: str, template: str) -> str:
    if template == "public-private":
        return public_private_manifest(name)
    if template == "open-core":
        return open_core_manifest(name)
    if template == "public-private-security":
        return public_private_security_manifest(name)
    raise RfError(f"unknown template: {template}")


def public_private_manifest(name: str) -> str:
    return f"""# Repo Family manifest.
# Edit repo URLs and paths, then run: rf clone

[family]
name = {toml_string(name)}

[domains.public]
description = "Open source surface"

[domains.private]
description = "Closed source work"

[repos.public]
url = "git@github.com:OWNER/PROJECT.git"
path = "public"
domain = "public"
visibility = "public"

[repos.private]
url = "git@github.com:OWNER/PROJECT-private.git"
path = "private"
domain = "private"
visibility = "private"
optional = true
"""


def open_core_manifest(name: str) -> str:
    return f"""# Repo Family manifest.
# Edit repo URLs and paths, then run: rf clone

[family]
name = {toml_string(name)}

[domains.public]
description = "Open source SDK, docs, and integration surface"

[domains.private]
description = "Closed source implementation"

[domains.private.experiments]
description = "Private experiments and prototypes"

[repos.public]
url = "git@github.com:OWNER/PROJECT.git"
path = "public"
domain = "public"
visibility = "public"

[repos.core]
url = "git@github.com:OWNER/PROJECT-core.git"
path = "core"
domain = "private"
visibility = "private"
optional = true

[repos.experiments]
url = "git@github.com:OWNER/PROJECT-experiments.git"
path = "experiments"
domain = "private.experiments"
visibility = "private"
optional = true
"""


def public_private_security_manifest(name: str) -> str:
    return f"""# Repo Family manifest.
# Edit repo URLs and paths, then run: rf clone

[family]
name = {toml_string(name)}

[domains.public]
description = "Open source surface"

[domains.private]
description = "Closed source work"

[domains.private.security]
description = "Embargoed security work"

[repos.public]
url = "git@github.com:OWNER/PROJECT.git"
path = "public"
domain = "public"
visibility = "public"

[repos.private]
url = "git@github.com:OWNER/PROJECT-private.git"
path = "private"
domain = "private"
visibility = "private"
optional = true

[repos.security]
url = "git@github.com:OWNER/PROJECT-security.git"
path = "security"
domain = "private.security"
visibility = "security"
optional = true
"""


def toml_string(value: str) -> str:
    return json.dumps(value)


def toml_bool(value: bool) -> str:
    return "true" if value else "false"
