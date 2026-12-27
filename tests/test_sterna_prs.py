"""sterna_prs.py against real git repositories and a stand-in `gh`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "contents" / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import sterna_prs as prs  # noqa: E402
from fakes import fake_program  # noqa: E402

# Answers `gh pr list` from gh.json beside it, by repository, state and head as
# GitHub filters them, and appends each argv to gh.log.
FAKE_GH = """\
import json, os, sys
folder = os.environ["FAKE_GH_DIR"]
args = sys.argv[1:]
with open(os.path.join(folder, "gh.log"), "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
with open(os.path.join(folder, "gh.json"), encoding="utf-8") as fh:
    answers = json.load(fh)
if answers.get("exit"):
    sys.stderr.write(answers["stderr"])
    sys.exit(answers["exit"])
def option(name):
    return args[args.index(name) + 1] if name in args else None
found = answers["prs"].get(option("-R"), [])
if option("--state") == "open":
    found = [pr for pr in found if pr["state"] == "OPEN"]
if option("--head"):
    found = [pr for pr in found if pr["headRefName"] == option("--head")]
print(json.dumps(found))
"""


def pull(number: int, head: str = "feature", owner: str = "me", state: str = "OPEN",
         draft: bool = False, checks: list[dict] | None = None) -> dict:
    return {
        "number": number, "title": f"PR {number}", "url": f"https://github.com/me/app/pull/{number}",
        "state": state, "isDraft": draft, "headRefName": head, "headRepositoryOwner": {"login": owner},
        "statusCheckRollup": checks or [],
    }


def run_check(conclusion: str, status: str = "COMPLETED") -> dict:
    return {"__typename": "CheckRun", "name": "ci", "status": status, "conclusion": conclusion}


class PrsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        binaries = self.root / "bin"
        binaries.mkdir()
        fake_program(binaries / "gh", FAKE_GH)
        (self.root / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.invalid\n")
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}", "FAKE_GH_DIR": str(self.root),
            "XDG_STATE_HOME": str(self.root / "state"), "HOME": str(self.root), "USERPROFILE": str(self.root),
            "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
        }))
        self.now = 1_000_000.0
        self.github()

    def github(self, *found: dict, repo: str = "me/app") -> None:
        (self.root / "gh.json").write_text(json.dumps({"prs": {f"github.com/{repo}": found}}))

    def github_fails(self, code: int, stderr: str) -> None:
        (self.root / "gh.json").write_text(json.dumps({"exit": code, "stderr": stderr}))

    def calls(self) -> list[list[str]]:
        log = self.root / "gh.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def git(self, folder: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)

    def repo(self, name: str = "app", branch: str = "feature", **remotes: str) -> Path:
        folder = self.root / name
        folder.mkdir()
        self.git(folder, "init", "-q")
        self.git(folder, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
        for remote, url in (remotes or {"origin": "https://github.com/me/app.git"}).items():
            self.git(folder, "remote", "add", remote, url)
        return folder

    def ask(self, *folders: Path) -> dict:
        self.errors = io.StringIO()
        with contextlib.redirect_stderr(self.errors):
            return prs.pull_requests([str(folder) for folder in folders], lambda: self.now)

    def test_states(self) -> None:
        folder = self.repo()
        for given, expected in ((pull(1), "open"), (pull(1, draft=True), "draft"),
                                (pull(1, state="MERGED"), "merged"), (pull(1, state="CLOSED"), "closed")):
            with self.subTest(state=expected):
                self.github(given)
                self.assertEqual(self.ask(folder), {str(folder): {
                    "number": 1, "state": expected, "checks": None, "title": "PR 1",
                    "url": "https://github.com/me/app/pull/1"}})
                self.now += prs.TTL_S

    def test_an_open_pull_request_wins_over_a_newer_closed_one(self) -> None:
        folder = self.repo()
        self.github(pull(9, state="CLOSED"), pull(3))
        self.assertEqual(self.ask(folder)[str(folder)]["number"], 3)
        self.now += prs.TTL_S
        self.github(pull(4, state="MERGED"), pull(9, state="CLOSED"), pull(2, state="CLOSED"))
        self.assertEqual(self.ask(folder)[str(folder)]["number"], 9)

    def test_checks(self) -> None:
        folder = self.repo()
        passed, failed = run_check("SUCCESS"), run_check("FAILURE")
        running = run_check("", "IN_PROGRESS")
        status = {"__typename": "StatusContext", "context": "ci/x", "state": "PENDING"}
        for checks, expected in (([passed, run_check("SKIPPED")], "passing"), ([passed, running], "pending"),
                                 ([passed, status], "pending"), ([passed, running, failed], "failing"),
                                 ([run_check("CANCELLED")], "failing"), ([], None)):
            with self.subTest(expected=expected, checks=checks):
                self.github(pull(1, checks=checks))
                self.assertEqual(self.ask(folder)[str(folder)]["checks"], expected)
                self.now += prs.TTL_S

    def test_a_forks_branch_of_the_same_name_is_not_ours(self) -> None:
        folder = self.repo()
        self.github(pull(5, owner="stranger"), pull(6, owner="", state="CLOSED"))
        self.assertEqual(self.ask(folder), {})
        self.now += prs.TTL_S
        self.github(pull(5, owner="stranger"), pull(2, owner="Me"))
        self.assertEqual(self.ask(folder)[str(folder)]["number"], 2)

    def test_a_branch_pushed_to_a_fork_is_found_upstream(self) -> None:
        folder = self.repo(origin="git@github.com:me/app.git", upstream="ssh://git@github.com/org/app")
        self.github(pull(5, owner="org"), pull(4, owner="me"), repo="org/app")
        self.assertEqual(self.ask(folder)[str(folder)]["number"], 4)

    def test_a_checked_out_fork_pull_request(self) -> None:
        # What `gh pr checkout` writes for a fork's branch without a remote.
        folder = self.repo(branch="stranger/main")
        for key, value in (("remote", "https://github.com/stranger/app.git"), ("merge", "refs/heads/main")):
            self.git(folder, "config", f"branch.stranger/main.{key}", value)
        self.github(pull(8, head="main", owner="stranger"))
        self.assertEqual(self.ask(folder)[str(folder)]["number"], 8)

    def test_a_branch_cut_from_another_keeps_its_own_name(self) -> None:
        folder = self.repo()
        for key, value in (("remote", "origin"), ("merge", "refs/heads/other")):
            self.git(folder, "config", f"branch.feature.{key}", value)
        self.github(pull(1, head="other"), pull(2))
        self.assertEqual(self.ask(folder)[str(folder)]["number"], 2)

    def test_folders_without_an_answer_ask_nothing(self) -> None:
        main = self.repo("main", branch="main")
        develop = self.repo("develop", branch="develop")
        self.git(develop, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
        detached = self.repo("detached")
        self.git(detached, "commit", "-q", "--allow-empty", "-m", "x")
        self.git(detached, "checkout", "-q", "--detach")
        local = self.repo("local")
        self.git(local, "remote", "remove", "origin")
        gitlab = self.repo("gitlab", origin="https://gitlab.com/me/app.git")
        plain = self.root / "plain"
        plain.mkdir()
        self.github(pull(1), pull(2, head="main"), pull(3, head="develop"))
        self.assertEqual(self.ask(main, develop, detached, local, gitlab, plain, self.root / "gone"), {})
        self.assertEqual(self.calls(), [])

    def test_worktrees_share_one_list_of_open_pull_requests(self) -> None:
        folder = self.repo()
        self.git(folder, "commit", "-q", "--allow-empty", "-m", "x")
        tree = self.root / "tree"
        self.git(folder, "worktree", "add", "-q", "-b", "second", str(tree))
        self.github(pull(1), pull(2, head="second"))
        found = self.ask(folder, tree)
        self.assertEqual([found[str(path)]["number"] for path in (folder, tree)], [1, 2])
        self.assertEqual(len(self.calls()), 1)

    def test_answers_are_cached_even_none(self) -> None:
        folder, other = self.repo(), self.repo("other", branch="nothing")
        self.github(pull(1))
        first = self.ask(folder, other)
        asked = len(self.calls())
        self.github(pull(1, draft=True), pull(2, head="nothing"))
        self.now += prs.TTL_S - 1
        self.assertEqual(self.ask(folder, other), first)
        self.assertEqual(len(self.calls()), asked)
        self.now += 1
        found = self.ask(folder, other)
        self.assertEqual((found[str(folder)]["state"], found[str(other)]["number"]), ("draft", 2))

    def test_a_branch_without_a_pull_request_is_asked_about_ever_less_until_pushed(self) -> None:
        folder = self.repo()
        self.git(folder, "commit", "-q", "--allow-empty", "-m", "one")
        self.git(folder, "update-ref", "refs/remotes/origin/feature", "HEAD")

        def asks() -> bool:
            before = len(self.calls())
            self.assertEqual(self.ask(folder), {})
            return len(self.calls()) > before

        def waited() -> int:
            """How long after an answer the next one comes."""
            start = self.now
            while not asks():
                self.now += 60
            return int(self.now - start)

        self.assertTrue(asks())
        self.assertEqual([waited() for _ in range(5)], [120, 240, 480, 600, 600])
        self.git(folder, "commit", "-q", "--allow-empty", "-m", "two")
        self.assertFalse(asks(), "a commit isn't a push")
        self.git(folder, "update-ref", "refs/remotes/origin/feature", "HEAD")
        self.assertTrue(asks(), "a push waited")
        self.assertEqual(waited(), 120)
        self.github(pull(1))
        self.now += 240
        self.assertEqual(self.ask(folder)[str(folder)]["number"], 1)

    def test_a_failed_refresh_keeps_the_answer_and_waits(self) -> None:
        folder = self.repo()
        self.github(pull(1))
        first = self.ask(folder)
        self.now += prs.TTL_S
        self.github_fails(1, "HTTP 502: Bad gateway")
        self.assertEqual(self.ask(folder), first)
        self.assertIn("me/app: HTTP 502", self.errors.getvalue())
        asked = len(self.calls())
        self.assertEqual(self.ask(folder), first)
        self.assertEqual(len(self.calls()), asked)

    def test_a_signed_out_gh_is_left_alone_for_a_while(self) -> None:
        folder = self.repo()
        self.github_fails(4, "To get started with GitHub CLI, please run: gh auth login")
        self.assertEqual(self.ask(folder), {})
        self.github(pull(1))
        self.now += prs.SIGNED_OUT_TTL_S - 1
        self.assertEqual(self.ask(folder), {})
        self.assertEqual(len(self.calls()), 1)
        self.now += 1
        self.assertEqual(self.ask(folder)[str(folder)]["number"], 1)
        self.now += prs.TTL_S
        self.github_fails(4, "To get started with GitHub CLI, please run: gh auth login")
        for _ in range(2):  # as gh says so, then while it is left alone
            self.assertEqual(self.ask(folder)[str(folder)]["number"], 1, "signing out dropped the known answer")

    def test_a_missing_gh_is_an_empty_answer(self) -> None:
        folder = self.repo()
        output = io.StringIO()
        with mock.patch.object(prs.shutil, "which", return_value=None), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(prs.main([str(folder)]), 0)
        self.assertEqual(json.loads(output.getvalue())["prs"], {})

    def test_folders_on_stdin(self) -> None:
        folder = self.repo()
        self.github(pull(1))
        done = subprocess.run([sys.executable, str(ROOT / "contents" / "scripts" / "sterna_prs.py"), "-"],
                              input=json.dumps([str(folder)]), capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["prs"][str(folder)]["number"], 1)

    def test_remote_urls(self) -> None:
        for url in ("https://github.com/o/r", "https://github.com/o/r.git/", "git@github.com:o/r.git",
                    "ssh://git@ssh.github.com:443/o/r.git",
                    "https://user:token@github.com/o/r.git"):  # betterleaks:allow
            with self.subTest(url=url):
                self.assertEqual(prs.github_repo(url), "o/r")
        for url in ("https://notgithub.com/o/r", "https://github.com.evil.example/o/r", "/srv/github.com/o/r",
                    "https://github.com/o", "C:\\src\\r"):
            with self.subTest(url=url):
                self.assertIsNone(prs.github_repo(url))


if __name__ == "__main__":
    unittest.main()
