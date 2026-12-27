#!/usr/bin/env python3
"""The GitHub pull request of the branch each folder has checked out.

    sterna_prs.py FOLDER...     or `-` for a JSON list of folders on stdin

Prints {"prs": {folder: {number, state, checks, url, title}}, "at": epoch s}.
`state` is open, draft, merged or closed; `checks` is passing, failing, pending
or null, and only an open or draft pull request has any. A folder without an
answer has no entry: no repository, a detached HEAD, a default branch, a remote
that isn't GitHub's, no pull request.

Answers are cached per repository in the state directory, "none" too. The data
is advisory: a failed lookup keeps the previous answer, goes to stderr, and
still exits 0.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, NamedTuple

import state_paths
from waiting_github import FAILED, PR_STATES, REPO_RE, GhError, Json, Run, _bucket, _gh, _json

CACHE_NAME = "prs-cache.json"
TTL_S = 120
# A repository this account can't see won't appear within two minutes.
REFUSED_TTL_S = 600
SIGNED_OUT_TTL_S = 900
# Each time a branch still has no pull request the next look waits twice as
# long, up to this; a push starts over.
NONE_TTL_S = 600
# Branches nobody asked about for this long leave the cache.
KEEP_S = 7 * 86400
GIT_TIMEOUT_S = 5
# All gh calls of one run together; waiting_github's own timeout bounds each.
BUDGET_S = 60
WORKERS = 4
MAX_FOLDERS = 64
MAX_REPOS = 8
# Branches without an open pull request looked up one by one, per repository.
MAX_LOOKUPS = 10
OPEN_LIMIT = 100
HEAD_LIMIT = 10
FIELDS = "number,title,url,state,isDraft,headRefName,headRepositoryOwner,statusCheckRollup"

GITHUB_URL = re.compile(
    r"(?:(?:https?|git|ssh|git\+ssh)://(?:[^@/]+@)?(?:www\.|ssh\.)?github\.com(?::\d+)?/|"
    r"(?:[^@/]+@)?github\.com:)/*(.+?)(?:\.git)?/*",
    re.IGNORECASE,
)
REMOTE_LINE = re.compile(r"([^\t]+)\t(.+) \((fetch|push)\)")


class Head(NamedTuple):
    """Where a folder's branch would have its pull request."""

    repo: str  # the repository pull requests go to, as owner/name
    owner: str  # who owns the repository the branch is pushed to
    branch: str  # its name there
    tip: str = ""  # the commit last pushed there, as far as this clone knows

    @property
    def key(self) -> str:
        return f"{self.owner.lower()}:{self.branch}"


def _git(folder: str, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", folder, *args], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT_S,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def github_repo(url: str) -> str | None:
    """owner/name of a github.com remote URL."""
    found = GITHUB_URL.fullmatch(url.strip())
    return found[1] if found and REPO_RE.fullmatch(found[1]) else None


def _config(folder: str) -> dict[str, str]:
    """The settings that say where a branch is pushed, by git's normalized key."""
    text = _git(folder, "config", "--null", "--get-regexp", r"^(branch|remote|push)\.") or ""
    pairs = (entry.partition("\n") for entry in text.split("\0") if entry)
    return {key: value for key, _, value in pairs}


def read_head(folder: str) -> Head | None:
    """The branch checked out in `folder` and its GitHub repositories; None on a
    detached HEAD, a default branch, or without a github.com remote."""
    ref = (_git(folder, "symbolic-ref", "--quiet", "HEAD") or "").strip()
    if not ref.startswith("refs/heads/"):
        return None
    branch = ref.removeprefix("refs/heads/")
    fetch: dict[str, str] = {}
    push: dict[str, str] = {}
    for line in (_git(folder, "remote", "-v") or "").splitlines():
        if found := REMOTE_LINE.match(line):
            (fetch if found[3] == "fetch" else push).setdefault(found[1], found[2])
    config = _config(folder)

    # The repository pull requests go to, chosen as gh does: the one
    # `gh repo set-default` marked, else by the remote's name.
    order = sorted(fetch, key=lambda name: (
        f"remote.{name}.gh-resolved" not in config,
        {"upstream": 0, "github": 1, "origin": 2}.get(name, 3)))
    bases = [(name, repo) for name in order if (repo := github_repo(fetch[name]))]
    if not bases:
        return None
    base_remote, base = bases[0]
    resolved = config.get(f"remote.{base_remote}.gh-resolved", "")
    if REPO_RE.fullmatch(resolved):
        base = resolved

    # As git picks a push remote. "." tracks a local branch.
    target = next((name for name in (
        config.get(f"branch.{branch}.pushremote"), config.get("remote.pushdefault"),
        config.get(f"branch.{branch}.remote")) if name and name != "."), None)
    if target is None:
        target = "origin" if "origin" in push else base_remote
    pushed = github_repo(push.get(target, target))
    if pushed is None:
        return None

    defaults = set()
    for name in {base_remote, target} & set(fetch):
        text = (_git(folder, "symbolic-ref", "--quiet", f"refs/remotes/{name}/HEAD") or "").strip()
        if text:
            defaults.add(text.removeprefix(f"refs/remotes/{name}/"))
    if branch in (defaults or {"main", "master"}):
        return None

    # A branch often tracks the one it was cut from, so its upstream's name counts
    # only where git pushes to it: push.default, or `gh pr checkout` of a fork's
    # branch, which sets a URL as the remote.
    merge = config.get(f"branch.{branch}.merge", "")
    if merge.startswith("refs/heads/") and (
            target not in push or config.get("push.default") in ("upstream", "tracking")):
        branch = merge.removeprefix("refs/heads/")
    # Moves when the branch is pushed, which often comes just before its pull request.
    tip = (_git(folder, "rev-parse", "--quiet", "--verify", f"refs/remotes/{target}/{branch}") or "").strip()
    return Head(base, pushed.split("/")[0], branch, tip)


def _checks(contexts: list[Json]) -> str | None:
    buckets = {_bucket(check) for check in contexts}
    if not buckets:
        return None
    if buckets & set(FAILED):
        return "failing"
    return "pending" if "pending" in buckets else "passing"


def _answer(pr: Json) -> Json:
    state = PR_STATES.get(pr.get("state") or "", "closed")
    is_open = state == "open"
    return {
        "number": pr.get("number"),
        "state": "draft" if is_open and pr.get("isDraft") else state,
        "checks": _checks(pr.get("statusCheckRollup") or []) if is_open else None,
        "url": pr.get("url") or "",
        "title": pr.get("title") or "",
    }


def _by_head(prs: list[Json]) -> dict[str, Json]:
    """Each head's pull request: an open one, else the newest. The owner is part
    of the key, so a fork's branch of the same name stays apart."""
    found: dict[str, Json] = {}
    for pr in sorted(prs, key=lambda pr: (pr.get("state") == "OPEN", pr.get("number") or 0)):
        owner = (pr.get("headRepositoryOwner") or {}).get("login") or ""
        found[f"{owner.lower()}:{pr.get('headRefName')}"] = pr
    return found


def _list(run: Run, repo: str, *args: str) -> dict[str, Json]:
    # The host is explicit: GH_HOST may name another one.
    text = _gh(run, ["pr", "list", "-R", f"github.com/{repo}", *args, "--json", FIELDS])
    return _by_head(_json(text, list))


def _ask(run: Run, repo: str, heads: list[Head]) -> tuple[dict[str, Json | None], GhError | None]:
    """The answers for `heads` by key, and the error that kept the rest from one."""
    answers: dict[str, Json | None] = {}
    try:
        opened = _list(run, repo, "--state", "open", "--limit", str(OPEN_LIMIT))
        for head in heads:
            if pr := opened.get(head.key):
                answers[head.key] = _answer(pr)
        for head in [head for head in heads if head.key not in answers][:MAX_LOOKUPS]:
            # "all": the list of open ones may have been cut at its limit.
            found = _list(run, repo, "--state", "all", "--head", head.branch, "--limit", str(HEAD_LIMIT))
            pr = found.get(head.key)
            answers[head.key] = _answer(pr) if pr else None
    except GhError as error:
        return answers, error
    return answers, None


def _bounded_run() -> Run:
    """subprocess.run for gh, all calls sharing BUDGET_S."""
    deadline = time.monotonic() + BUDGET_S

    def run(argv: list[str], **options: Any) -> subprocess.CompletedProcess:
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(argv, BUDGET_S)
        options["timeout"] = min(options["timeout"], left)
        return subprocess.run(argv, **options)

    return run


def _load_cache(path: Any, now: float) -> tuple[float, dict[str, dict[str, Json]]]:
    """When a signed-out gh is asked again, and the entries by repository and head:
    {"until": when the answer expires, "pr": answer or null}. One without a pull
    request also has "wait", how long that answer lasts, and "tip", its head's."""
    data = state_paths.read_json_object(path)
    retry = data.get("retryAt")
    repos: dict[str, dict[str, Json]] = {}
    stored = data.get("repos")
    for repo, heads in (stored.items() if isinstance(stored, dict) else ()):
        kept = {key: entry for key, entry in (heads.items() if isinstance(heads, dict) else ())
                if isinstance(entry, dict) and isinstance(entry.get("until"), (int, float))
                and isinstance(entry.get("pr"), (dict, type(None))) and entry["until"] > now - KEEP_S}
        if kept:
            repos[repo] = kept
    return (retry if isinstance(retry, (int, float)) else 0), repos


@contextlib.contextmanager
def _held_lock():
    """One lookup at a time: a second Tern waits, then reads the first one's answers."""
    directory = state_paths.state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / "prs-cache.lock", "a", encoding="utf-8") as held:
        state_paths.make_private(held.fileno())
        state_paths.lock(held)
        yield


def _refresh(repos: dict[str, dict[str, Json]], wanted: dict[str, dict[str, Head]], now: float) -> bool:
    """Asks GitHub for the expired answers and stores them in `repos`; False when
    gh is signed out."""

    def until(head: Head) -> float:
        entry = repos.get(head.repo.lower(), {}).get(head.key, {})
        value = entry.get("until", 0)
        # Later than any answer can last: the clock was set back since.
        if value > now + max(REFUSED_TTL_S, NONE_TTL_S) or entry.get("tip", head.tip) != head.tip:
            return 0
        return value

    # Longest expired first, so what a cap leaves out comes first next time.
    stale: dict[str, list[Head]] = {}
    for repo, heads in wanted.items():
        due = sorted((head for head in heads.values() if until(head) <= now), key=until)
        if due:
            stale[repo] = due
    due_repos = sorted(stale, key=lambda repo: until(stale[repo][0]))[:MAX_REPOS]
    if not due_repos:
        return True
    run = _bounded_run()
    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(lambda repo: _ask(run, stale[repo][0].repo, stale[repo]), due_repos))
    signed_in = True
    for repo, (answers, error) in zip(due_repos, results):
        entries = repos.setdefault(repo, {})
        for head in stale[repo]:
            if head.key not in answers:
                continue
            pr, former = answers[head.key], entries.get(head.key, {})
            entry: Json = {"until": now + TTL_S, "pr": pr}
            if pr is None:
                wait = former.get("wait") if former.get("tip") == head.tip else None
                wait = min(2 * wait, NONE_TTL_S) if isinstance(wait, (int, float)) else TTL_S
                entry = {"until": now + wait, "pr": None, "wait": wait, "tip": head.tip}
            entries[head.key] = entry
        if error:
            print(f"{repo}: {error}", file=sys.stderr)
            signed_in = signed_in and not error.auth
            wait = TTL_S if error.transient else REFUSED_TTL_S
            for head in stale[repo]:
                if head.key not in answers:
                    entries[head.key] = {"until": now + wait, "pr": entries.get(head.key, {}).get("pr")}
    return signed_in


def pull_requests(folders: list[str], clock: Callable[[], float] = time.time) -> dict[str, Json]:
    """Each folder's pull request, from the cache or GitHub."""
    if not shutil.which("gh"):
        print("gh is not installed", file=sys.stderr)
        return {}
    folders = list(dict.fromkeys(folders))[:MAX_FOLDERS]
    with ThreadPoolExecutor(WORKERS) as pool:
        heads = {folder: head for folder, head in zip(folders, pool.map(read_head, folders)) if head}
    wanted: dict[str, dict[str, Head]] = {}
    for head in heads.values():
        wanted.setdefault(head.repo.lower(), {})[head.key] = head
    if not wanted:
        return {}
    path = state_paths.state_dir() / CACHE_NAME
    with _held_lock():
        now = clock()
        retry_at, repos = _load_cache(path, now)
        # While gh is signed out the previous answers stand.
        if not now < retry_at <= now + SIGNED_OUT_TTL_S:
            signed_in = _refresh(repos, wanted, now)
            text = json.dumps({"retryAt": 0 if signed_in else now + SIGNED_OUT_TTL_S, "repos": repos})
            state_paths.write_file(path, text, durable=False)
    found = {folder: repos.get(head.repo.lower(), {}).get(head.key, {}).get("pr")
             for folder, head in heads.items()}
    return {folder: pr for folder, pr in found.items() if pr}


def main(argv: list[str]) -> int:
    folders = argv
    if argv == ["-"]:
        try:
            folders = json.load(sys.stdin)
        except ValueError:
            folders = None
        if not isinstance(folders, list) or not all(isinstance(folder, str) for folder in folders):
            print("stdin isn't a JSON list of folders", file=sys.stderr)
            return 2
    try:
        state_paths.migrate()
        prs = pull_requests(folders)
    except OSError as error:
        print(f"pull requests: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"prs": prs, "at": int(time.time())}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
