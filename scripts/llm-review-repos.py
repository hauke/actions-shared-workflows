#!/usr/bin/env python3
"""Check out the repositories which the LLM review sessions work with.

  setup             clone everything in llm-review-repos.list, for the setup
                    script of the cloud environment, whose result is cached
  update REPO PR    bring the clones up to date and check out a pull request,
                    the first step of every review session

Nothing from a pull request is executed. See docs/llm-review-setup.md.
"""

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LIST = Path(__file__).resolve().with_name("llm-review-repos.list")
BASE = Path(os.environ.get("LLM_REVIEW_DIR", "/opt/llm-review"))
# Written by update: path, source and commit of every repository.
COMMITS = BASE / "commits.txt"
JOBS = 8

# Seconds. The cloud environment only caches a setup script which finishes in
# about five minutes, and a command in a session may run for ten at most. What
# is not cloned by then is left out, the next update tries again.
SETUP_BUDGET = 240
UPDATE_BUDGET = 480

GITHUB_RE = re.compile(r"(\w[\w.-]*)/(\w[\w.-]*)")
# The ref is whatever follows the last ":".
ENTRY_RE = re.compile(
    r"(?P<source>https?://[^\s:]+(?::\d+)?/[^\s:]+|\w[\w.-]*/\w[\w.-]*)"
    r"(?::(?P<ref>\w[\w./-]*))?(?P<partial>\s+partial)?")


class Failed(Exception):
    pass


def log(msg):
    print(msg, flush=True)


class Git:
    """Runs git commands which all have to finish before one deadline."""

    def __init__(self, budget):
        self.deadline = time.monotonic() + budget

    def __call__(self, *args, cwd=None):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise Failed("no time left")
        # In a process group of its own, to also stop the helpers of git.
        proc = subprocess.Popen(
            ["git", *args], cwd=cwd, text=True, errors="replace",
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        try:
            out, err = proc.communicate(timeout=left)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise Failed(f"git {args[0]} took too long") from None
        if proc.returncode:
            lines = err.strip().splitlines() or [f"exit code {proc.returncode}"]
            raise Failed(f"git {args[0]}: {lines[-1]}")
        return out.strip()


class Repo:
    def __init__(self, entry):
        match = ENTRY_RE.fullmatch(entry)
        if not match:
            sys.exit(f"error: '{entry}' is neither owner/name[:ref] nor "
                     "http(s)://host/path[:ref], optionally with 'partial'")
        self.source, self.ref = match["source"], match["ref"]
        on_github = GITHUB_RE.fullmatch(self.source)
        self.url = f"https://github.com/{self.source}" if on_github else self.source
        self.full = self.source.startswith("openwrt/") and not self.ref
        self.partial = bool(match["partial"])
        name = self.source.rsplit("/", 1)[1].removesuffix(".git")
        if self.ref:
            name += "-" + self.ref.replace("/", "-")
        self.path = BASE / "repos" / name

    def clone(self, git):
        args = [] if self.full else ["--depth=1"]
        if self.ref:
            args += ["--branch", self.ref]
        if self.partial:
            args.append("--filter=blob:none")
        # Only a complete clone gets the final name.
        partial = self.path.with_name(self.path.name + ".partial")
        shutil.rmtree(partial, ignore_errors=True)
        partial.parent.mkdir(parents=True, exist_ok=True)
        try:
            git("clone", "--quiet", *args, self.url, str(partial))
            partial.rename(self.path)
        finally:
            shutil.rmtree(partial, ignore_errors=True)

    def update(self, git):
        if not self.path.is_dir():
            return self.clone(git)
        if self.full:
            git("fetch", "--quiet", "--prune", "origin", cwd=self.path)
            git("reset", "--quiet", "--hard", "origin/HEAD", cwd=self.path)
            return None
        # Only a clone of a tag has no current branch, and tags do not move.
        branch = git("branch", "--show-current", cwd=self.path)
        if branch:
            git("fetch", "--quiet", "--depth=1", "origin", branch, cwd=self.path)
            git("reset", "--quiet", "--hard", "FETCH_HEAD", cwd=self.path)
        return None

    def checkout_pr(self, git, number):
        """Check out the head of a pull request next to the clone."""
        ref = f"refs/pr/{number}"
        git("fetch", "--quiet", "origin", f"+refs/pull/{number}/head:{ref}",
            cwd=self.path)
        path = BASE / "pr" / f"{self.path.name}-{number}"
        if path.is_dir():
            git("checkout", "--quiet", "--force", "--detach", ref, cwd=path)
        else:
            git("worktree", "prune", cwd=self.path)
            git("worktree", "add", "--quiet", "--detach", str(path), ref,
                cwd=self.path)
        return path


def load():
    lines = (line.split("#", 1)[0].strip() for line in LIST.read_text().splitlines())
    repos = [Repo(line) for line in lines if line]
    seen = {}
    for repo in repos:
        other = seen.setdefault(repo.path, repo)
        if other is not repo:
            sys.exit(f"error: {other.source} and {repo.source} both use {repo.path}")
    return repos


def for_all(repos, action):
    """Run action for all repositories, return what went wrong with which."""
    def run(repo):
        try:
            action(repo)
        except (Failed, OSError) as e:
            return e
        return None

    with ThreadPoolExecutor(JOBS) as pool:
        errors = dict(zip(repos, pool.map(run, repos)))
    return {repo: error for repo, error in errors.items() if error}


def setup():
    git = Git(SETUP_BUDGET)
    repos = [repo for repo in load() if not repo.path.is_dir()]
    failed = for_all(repos, lambda repo: repo.clone(git))
    # Once more, some servers are overloaded now and then.
    again = for_all(failed, lambda repo: repo.clone(git))
    failed = {repo: failed[repo] for repo in again}
    for repo, error in failed.items():
        log(f"not cloned: {repo.source}: {error}")
    log(f"{len(repos) - len(failed)} of {len(repos)} repositories cloned")
    # A setup script which fails keeps the session from starting, and the
    # first step of the session clones what is missing.
    return 0


def update(name, number):
    git = Git(UPDATE_BUDGET)
    repos = load()
    target = next((r for r in repos if r.source == name and not r.ref), None)
    if not target:
        target = Repo(name)
        target.full = True
        # Keeps a fork apart from the listed repository of the same name.
        target.path = target.path.with_name(name.replace("/", "-"))
    # First, the review is impossible without this one.
    repos = [target] + [repo for repo in repos if repo is not target]
    failed = for_all(repos, lambda repo: repo.update(git))

    lines = []
    for repo in repos:
        if repo.path.is_dir():
            try:
                head = git("rev-parse", "HEAD", cwd=repo.path)
            except Failed as e:
                head = str(e)
            lines.append(f"{repo.path}  {repo.source}  {head}\n")
    COMMITS.write_text("".join(lines))
    log(f"{len(lines)} repositories, paths and commits are in {COMMITS}")
    for repo, error in failed.items():
        state = "not updated" if repo.path.is_dir() else "missing"
        log(f"{state}: {repo.source}: {error}")

    if target in failed:
        log(f"error: {name} is not up to date, cannot check out the pull request")
        return 1
    try:
        path = target.checkout_pr(git, number)
        head = git("rev-parse", "HEAD", cwd=path)
    except Failed as e:
        log(f"error: cannot check out {name}#{number}: {e}")
        return 1
    log(f"Pull request {name}#{number}:")
    log(f"  base clone  {target.path}")
    log(f"  checkout    {path}")
    log(f"  head        {head}")
    return 0


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="clone all repositories")
    up = sub.add_parser("update", help="update them and check out a pull request")
    up.add_argument("repo", help="owner/name of the reviewed repository")
    up.add_argument("pr", type=int, help="number of the pull request")
    args = ap.parse_args()
    if args.command == "setup":
        return setup()
    if not GITHUB_RE.fullmatch(args.repo) or args.pr < 1:
        ap.error("REPO must be owner/name and PR a positive number")
    return update(args.repo, args.pr)


if __name__ == "__main__":
    sys.exit(main())
