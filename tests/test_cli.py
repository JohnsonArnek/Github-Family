from __future__ import annotations

import os
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


class CliTests(unittest.TestCase):
    def run_rf(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC)
        env.setdefault("GIT_AUTHOR_NAME", "Test User")
        env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
        env.setdefault("GIT_COMMITTER_NAME", "Test User")
        env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
        return subprocess.run(
            [sys.executable, "-m", "repo_family", *args],
            cwd=cwd,
            env=env,
            text=True,
            capture_output=True,
        )

    def run_git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            text=True,
            capture_output=True,
        )

    def create_committed_repo(self, path: Path) -> None:
        path.mkdir()
        self.assertEqual(self.run_git(path, "init").returncode, 0)
        self.assertEqual(self.run_git(path, "config", "user.email", "test@example.com").returncode, 0)
        self.assertEqual(self.run_git(path, "config", "user.name", "Test User").returncode, 0)
        (path / "README.md").write_text("# Demo\n", encoding="utf-8")
        self.assertEqual(self.run_git(path, "add", "README.md").returncode, 0)
        commit = self.run_git(path, "commit", "-m", "initial")
        self.assertEqual(commit.returncode, 0, commit.stderr)

    def write_single_repo_manifest(self, cwd: Path) -> None:
        (cwd / ".repo-family.toml").write_text(
            """
[family]
name = "demo"

[repos.public]
url = "unused"
path = "public"
domain = "public"
visibility = "public"
""".lstrip(),
            encoding="utf-8",
        )

    def read_json(self, result: subprocess.CompletedProcess[str]) -> dict:
        return json.loads(result.stdout)

    def test_init_creates_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            result = self.run_rf(cwd, "init", "demo")

            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = cwd / ".repo-family.toml"
            self.assertTrue(manifest.exists())
            manifest_text = manifest.read_text(encoding="utf-8")
            self.assertIn('name = "demo"', manifest_text)
            self.assertIn("[domains.public]", manifest_text)
            gitignore_text = (cwd / ".gitignore").read_text(encoding="utf-8")
            self.assertIn("/public/", gitignore_text)
            self.assertIn("/private/", gitignore_text)

    def test_init_template_public_private_security(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            result = self.run_rf(cwd, "init", "demo", "--template", "public-private-security")

            self.assertEqual(result.returncode, 0, result.stderr)
            manifest_text = (cwd / ".repo-family.toml").read_text(encoding="utf-8")
            self.assertIn("[domains.private.security]", manifest_text)
            self.assertIn("[repos.security]", manifest_text)
            self.assertIn('visibility = "security"', manifest_text)

    def test_new_creates_control_repo_with_initial_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)

            result = self.run_rf(cwd, "new", "demo", "--template", "open-core")

            self.assertEqual(result.returncode, 0, result.stderr)
            target = cwd / "demo"
            self.assertTrue((target / ".git").exists())
            self.assertTrue((target / ".repo-family.toml").exists())
            self.assertIn("/public/", (target / ".gitignore").read_text(encoding="utf-8"))
            log = self.run_git(target, "log", "-1", "--pretty=%s")
            self.assertEqual(log.stdout.strip(), "Initial repo family control repo")
            branch = self.run_git(target, "branch", "--show-current")
            self.assertEqual(branch.stdout.strip(), "main")

    def test_new_configures_github_remote_without_push(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)

            result = self.run_rf(cwd, "new", "demo", "--github", "JohnsonArnek/Github-Family")

            self.assertEqual(result.returncode, 0, result.stderr)
            remote = self.run_git(cwd / "demo", "remote", "get-url", "origin")
            self.assertEqual(remote.stdout.strip(), "git@github.com:JohnsonArnek/Github-Family.git")

    def test_status_reports_optional_missing_repo(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.run_rf(cwd, "init", "demo")
            public = cwd / "public"
            public.mkdir()
            git_result = self.run_git(public, "init")
            self.assertEqual(git_result.returncode, 0, git_result.stderr)

            result = self.run_rf(cwd, "status")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("public", result.stdout)
            self.assertIn("private", result.stdout)
            self.assertIn("missing optional", result.stdout)

    def test_status_json_reports_repo_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            self.create_committed_repo(cwd / "public")

            result = self.run_rf(cwd, "status", "--json")

            self.assertEqual(result.returncode, 0, result.stderr)
            payload = self.read_json(result)
            self.assertEqual(payload["family"], "demo")
            self.assertEqual(payload["repos"][0]["role"], "public")
            self.assertEqual(payload["repos"][0]["state"], "clean")

    def test_snapshot_writes_head_lockfile(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            public = cwd / "public"
            self.create_committed_repo(public)

            result = self.run_rf(cwd, "snapshot", "--id", "bundle-test")

            self.assertEqual(result.returncode, 0, result.stderr)
            lockfile = cwd / ".repo-family.lock.toml"
            self.assertTrue(lockfile.exists())
            lock_text = lockfile.read_text(encoding="utf-8")
            self.assertIn('id = "bundle-test"', lock_text)
            self.assertIn('status = "complete"', lock_text)
            self.assertIn('domain = "public"', lock_text)
            self.assertIn("head =", lock_text)

    def test_check_json_reports_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            self.create_committed_repo(cwd / "public")
            (cwd / "public" / "dirty.txt").write_text("dirty\n", encoding="utf-8")

            result = self.run_rf(cwd, "check", "--json")

            self.assertEqual(result.returncode, 0, result.stderr)
            payload = self.read_json(result)
            self.assertTrue(payload["ok"])
            self.assertTrue(any("dirty worktree" in warning for warning in payload["warnings"]))

    def test_status_accepts_domain_selector(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            (cwd / ".repo-family.toml").write_text(
                """
[family]
name = "demo"

[repos.sdk]
url = "unused"
path = "sdk"
domain = "public"
visibility = "public"
optional = true

[repos.core]
url = "unused"
path = "core"
domain = "private"
visibility = "private"
optional = true

[repos.security]
url = "unused"
path = "security"
domain = "private.security"
visibility = "security"
optional = true
""".lstrip(),
                encoding="utf-8",
            )

            result = self.run_rf(cwd, "status", "private")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("core", result.stdout)
            self.assertIn("security", result.stdout)
            self.assertNotIn("sdk", result.stdout)

    def test_tree_shows_domain_hierarchy(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.run_rf(cwd, "init", "demo")
            add = self.run_rf(
                cwd,
                "add",
                "security",
                "unused",
                "--domain",
                "private.security",
                "--path",
                "security",
                "--optional",
                "--domain-description",
                "Embargoed work",
            )
            self.assertEqual(add.returncode, 0, add.stderr)

            result = self.run_rf(cwd, "tree")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("private", result.stdout)
            self.assertIn("security - Embargoed work", result.stdout)
            self.assertIn("security [private] missing optional", result.stdout)

    def test_ignore_updates_managed_gitignore_block(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            (cwd / ".gitignore").write_text("dist/\n", encoding="utf-8")

            result = self.run_rf(cwd, "ignore")

            self.assertEqual(result.returncode, 0, result.stderr)
            gitignore_text = (cwd / ".gitignore").read_text(encoding="utf-8")
            self.assertIn("dist/", gitignore_text)
            self.assertIn("# >>> repo-family child repos >>>", gitignore_text)
            self.assertIn("/public/", gitignore_text)

    def test_bootstrap_clones_fetches_and_verifies_lockfile(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            remote = root / "remote.git"
            control = root / "control"
            control.mkdir()

            self.create_committed_repo(source)
            self.assertEqual(self.run_git(root, "init", "--bare", str(remote)).returncode, 0)
            self.assertEqual(self.run_git(source, "remote", "add", "origin", str(remote)).returncode, 0)
            branch = self.run_git(source, "branch", "--show-current").stdout.strip()
            push = self.run_git(source, "push", "-u", "origin", branch)
            self.assertEqual(push.returncode, 0, push.stderr)
            head = self.run_git(source, "rev-parse", "HEAD").stdout.strip()

            (control / ".repo-family.toml").write_text(
                f"""
[family]
name = "demo"

[repos.public]
url = {json.dumps(remote.as_posix())}
path = "public"
domain = "public"
visibility = "public"
""".lstrip(),
                encoding="utf-8",
            )
            (control / ".repo-family.lock.toml").write_text(
                f"""
[snapshot]
id = "bundle-test"
status = "complete"
family = "demo"
created_at = "2026-06-23T00:00:00Z"

[repos.public]
path = "public"
domain = "public"
visibility = "public"
optional = false
branch = {json.dumps(branch)}
head = {json.dumps(head)}
dirty = false
""".lstrip(),
                encoding="utf-8",
            )

            result = self.run_rf(control, "bootstrap", "--json")

            self.assertEqual(result.returncode, 0, result.stderr)
            payload = self.read_json(result)
            self.assertTrue(payload["ok"])
            actions = {(action.get("repo"), action["action"], action["status"]) for action in payload["actions"]}
            self.assertIn(("public", "clone", "ok"), actions)
            self.assertIn(("public", "verify-lock", "ok"), actions)
            self.assertTrue((control / "public" / ".git").exists())
            gitignore_text = (control / ".gitignore").read_text(encoding="utf-8")
            self.assertIn("/public/", gitignore_text)

    def test_bundle_status_can_be_marked(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            self.create_committed_repo(cwd / "public")

            start = self.run_rf(cwd, "bundle", "start", "bundle-test")
            self.assertEqual(start.returncode, 0, start.stderr)

            status = self.run_rf(cwd, "bundle", "status")
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertIn("Recorded status: complete", status.stdout)
            self.assertIn("Computed status: complete", status.stdout)

            mark = self.run_rf(cwd, "bundle", "mark", "repaired")
            self.assertEqual(mark.returncode, 0, mark.stderr)

            repaired = self.run_rf(cwd, "bundle", "status")
            self.assertEqual(repaired.returncode, 0, repaired.stderr)
            self.assertIn("Recorded status: repaired", repaired.stdout)
            self.assertIn("Computed status: repaired", repaired.stdout)

    def test_exec_runs_command_in_selected_repo(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            self.create_committed_repo(cwd / "public")

            result = self.run_rf(cwd, "exec", "public", "--", "git", "status", "--short")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("==> public (public)", result.stdout)

    def test_diff_reports_lockfile_drift(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            public = cwd / "public"
            self.create_committed_repo(public)
            snapshot = self.run_rf(cwd, "snapshot", "--id", "bundle-test")
            self.assertEqual(snapshot.returncode, 0, snapshot.stderr)
            (public / "later.txt").write_text("later\n", encoding="utf-8")
            self.assertEqual(self.run_git(public, "add", "later.txt").returncode, 0)
            commit = self.run_git(public, "commit", "-m", "later")
            self.assertEqual(commit.returncode, 0, commit.stderr)

            result = self.run_rf(cwd, "diff", "--json")

            self.assertEqual(result.returncode, 1)
            payload = self.read_json(result)
            self.assertEqual(payload["repos"][0]["state"], "changed")
            self.assertFalse(payload["ok"])

    def test_doctor_json_reports_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            self.create_committed_repo(cwd / "public")

            result = self.run_rf(cwd, "doctor", "--json")

            self.assertEqual(result.returncode, 0, result.stderr)
            payload = self.read_json(result)
            check_names = {check["name"] for check in payload["checks"]}
            self.assertIn("git", check_names)
            self.assertIn("manifest", check_names)

    def test_paths_json_lists_repo_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            self.create_committed_repo(cwd / "public")

            result = self.run_rf(cwd, "paths", "--json")

            self.assertEqual(result.returncode, 0, result.stderr)
            payload = self.read_json(result)
            self.assertEqual(payload["repos"][0]["role"], "public")
            self.assertEqual(payload["repos"][0]["path"], "public")
            self.assertTrue(payload["repos"][0]["abs_path"].endswith("public"))

    def test_branch_and_switch_selected_repo(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            public = cwd / "public"
            self.create_committed_repo(public)
            original_branch = self.run_git(public, "branch", "--show-current").stdout.strip()

            branch = self.run_rf(cwd, "branch", "public", "feature-work")
            self.assertEqual(branch.returncode, 0, branch.stderr)
            current = self.run_git(public, "branch", "--show-current")
            self.assertEqual(current.stdout.strip(), "feature-work")

            switch = self.run_rf(cwd, "switch", "public", original_branch)
            self.assertEqual(switch.returncode, 0, switch.stderr)
            current = self.run_git(public, "branch", "--show-current")
            self.assertEqual(current.stdout.strip(), original_branch)

    def test_fetch_and_pull_selected_repo(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            public = cwd / "public"
            remote = cwd / "remote.git"
            other = cwd / "other"
            self.create_committed_repo(public)
            self.assertEqual(self.run_git(cwd, "init", "--bare", str(remote)).returncode, 0)
            self.assertEqual(self.run_git(public, "remote", "add", "origin", str(remote)).returncode, 0)
            branch = self.run_git(public, "branch", "--show-current").stdout.strip()
            push = self.run_git(public, "push", "-u", "origin", branch)
            self.assertEqual(push.returncode, 0, push.stderr)

            clone = subprocess.run(
                ["git", "clone", str(remote), str(other)],
                text=True,
                capture_output=True,
            )
            self.assertEqual(clone.returncode, 0, clone.stderr)
            self.assertEqual(self.run_git(other, "config", "user.email", "test@example.com").returncode, 0)
            self.assertEqual(self.run_git(other, "config", "user.name", "Test User").returncode, 0)
            (other / "remote.txt").write_text("remote\n", encoding="utf-8")
            self.assertEqual(self.run_git(other, "add", "remote.txt").returncode, 0)
            commit = self.run_git(other, "commit", "-m", "remote change")
            self.assertEqual(commit.returncode, 0, commit.stderr)
            push = self.run_git(other, "push")
            self.assertEqual(push.returncode, 0, push.stderr)

            fetch = self.run_rf(cwd, "fetch", "public", "--prune")
            self.assertEqual(fetch.returncode, 0, fetch.stderr)
            pull = self.run_rf(cwd, "pull", "public", "--ff-only")
            self.assertEqual(pull.returncode, 0, pull.stderr)
            self.assertTrue((public / "remote.txt").exists())

    def test_commit_stages_and_commits_selected_repo(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            public = cwd / "public"
            self.create_committed_repo(public)
            (public / "feature.txt").write_text("hello\n", encoding="utf-8")

            result = self.run_rf(cwd, "commit", "public", "--all", "-m", "family change")

            self.assertEqual(result.returncode, 0, result.stderr)
            log = self.run_git(public, "log", "-1", "--pretty=%s")
            self.assertEqual(log.stdout.strip(), "family change")
            status = self.run_git(public, "status", "--short")
            self.assertEqual(status.stdout.strip(), "")

    def test_push_sets_upstream_to_remote(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            public = cwd / "public"
            remote = cwd / "remote.git"
            self.create_committed_repo(public)
            self.assertEqual(self.run_git(cwd, "init", "--bare", str(remote)).returncode, 0)
            self.assertEqual(self.run_git(public, "remote", "add", "origin", str(remote)).returncode, 0)
            branch = self.run_git(public, "branch", "--show-current").stdout.strip()

            result = self.run_rf(cwd, "push", "public", "--set-upstream")

            self.assertEqual(result.returncode, 0, result.stderr)
            remote_head = self.run_git(remote, "rev-parse", f"refs/heads/{branch}")
            self.assertEqual(remote_head.returncode, 0, remote_head.stderr)

    def test_repair_records_repaired_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            public = cwd / "public"
            self.create_committed_repo(public)
            start = self.run_rf(cwd, "bundle", "start", "bundle-test")
            self.assertEqual(start.returncode, 0, start.stderr)
            (public / "fix.txt").write_text("fixed\n", encoding="utf-8")
            self.assertEqual(self.run_git(public, "add", "fix.txt").returncode, 0)
            commit = self.run_git(public, "commit", "-m", "fix")
            self.assertEqual(commit.returncode, 0, commit.stderr)

            repair = self.run_rf(cwd, "repair")

            self.assertEqual(repair.returncode, 0, repair.stderr)
            lock_text = (cwd / ".repo-family.lock.toml").read_text(encoding="utf-8")
            self.assertIn('id = "bundle-test"', lock_text)
            self.assertIn('status = "repaired"', lock_text)

    def test_revert_reverts_locked_bundle_commit_and_marks_lockfile(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            self.write_single_repo_manifest(cwd)
            public = cwd / "public"
            self.create_committed_repo(public)
            (public / "feature.txt").write_text("feature\n", encoding="utf-8")
            self.assertEqual(self.run_git(public, "add", "feature.txt").returncode, 0)
            feature_commit = self.run_git(public, "commit", "-m", "feature")
            self.assertEqual(feature_commit.returncode, 0, feature_commit.stderr)
            start = self.run_rf(cwd, "bundle", "start", "bundle-test")
            self.assertEqual(start.returncode, 0, start.stderr)

            revert = self.run_rf(cwd, "revert")

            self.assertEqual(revert.returncode, 0, revert.stderr)
            log = self.run_git(public, "log", "-1", "--pretty=%s")
            self.assertEqual(log.stdout.strip(), 'Revert "feature"')
            self.assertFalse((public / "feature.txt").exists())
            lock_text = (cwd / ".repo-family.lock.toml").read_text(encoding="utf-8")
            self.assertIn('status = "reverted"', lock_text)


if __name__ == "__main__":
    unittest.main()
