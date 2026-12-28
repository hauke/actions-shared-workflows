#!/usr/bin/env python3
"""Fire the LLM nightly digest routine for many repositories from one place.

Does what .github/workflows/reusable_llm-nightly-digest.yml does, for every
repository named in a config file, so the repositories need no workflow of
their own. Meant to run from cron or a systemd timer.

See scripts/llm-nightly.conf.example for the configuration and
docs/llm-review-setup.md for the setup.
"""

import argparse
import configparser
import fcntl
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DEFAULT_CONFIG = "~/.config/llm-nightly/config"
MAIN = "nightly"
REPO_KEYS = {"routine_id", "routine_token_file", "extra_repos", "max_prs"}
MAIN_KEYS = REPO_KEYS | {
    "repos", "skip", "bot_user", "max_fires", "github_token_file",
}

REPO_RE = re.compile(r"[\w.-]+/[\w.-]+")
# The ref is whatever follows the last ":", as in the routine prompt.
EXTRA_RE = re.compile(r"(?:https?://[^\s,]+/[^\s,:]+|[\w.-]+/[\w.-]+):[\w./-]+")

# Like the workflow: the 100 most recently updated open PRs. Asking for the
# bot's own last review costs one request per repository instead of two per PR,
# and other people's reviews cannot push it out of view.
PR_QUERY = """
query($owner: String!, $name: String!, $bot: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 100, states: OPEN,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number updatedAt headRefOid
        reviews(last: 1, author: $bot) { nodes { commit { oid } } }
      }
    }
  }
}"""


def log(msg):
    print(msg, flush=True)


def die(msg):
    sys.exit(f"error: {msg}")


def read_secret(path):
    path = Path(path).expanduser()
    try:
        if path.stat().st_mode & 0o077:
            die(f"{path} is accessible by other users, run: chmod 600 {path}")
        secret = path.read_text().strip()
    except OSError as e:
        die(f"cannot read token file: {e}")
    return secret or die(f"{path} is empty")


def github_token(path):
    if path:
        return read_secret(path)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token
    try:
        return subprocess.run(["gh", "auth", "token"], check=True, text=True,
                              capture_output=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        die("no GitHub token: set github_token_file in the config")


def post(url, body, headers):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json",
                 "User-Agent": "llm-nightly-fire", **headers})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def graphql(token, query, **variables):
    return post("https://api.github.com/graphql",
                {"query": query, "variables": variables},
                {"Authorization": f"Bearer {token}"})


def prs_needing_review(token, repo, bot):
    """(number, updatedAt) of PRs whose head the bot has not reviewed."""
    owner, name = repo.split("/")
    reply = graphql(token, PR_QUERY, owner=owner, name=name, bot=bot)
    if reply.get("errors"):
        raise RuntimeError(reply["errors"][0]["message"])
    pending = []
    for pr in reply["data"]["repository"]["pullRequests"]["nodes"]:
        reviewed = [(r["commit"] or {}).get("oid") for r in pr["reviews"]["nodes"]]
        if reviewed != [pr["headRefOid"]]:
            pending.append((pr["number"], pr["updatedAt"]))
    return pending


def default_branches(token, repos):
    """Map each repository to its default branch, leaving out unknown ones."""
    if not repos:
        return {}
    fields = "\n".join(
        "r{}: repository(owner: {}, name: {}) {{ defaultBranchRef {{ name }} }}"
        .format(i, *map(json.dumps, repo.split("/")))
        for i, repo in enumerate(repos))
    data = graphql(token, f"query {{ {fields} }}").get("data") or {}
    return {repo: data[f"r{i}"]["defaultBranchRef"]["name"]
            for i, repo in enumerate(repos)
            if (data.get(f"r{i}") or {}).get("defaultBranchRef")}


def fire(routine_id, token, text):
    """Start one session and return its URL. Never retried: not idempotent."""
    return post(
        f"https://api.anthropic.com/v1/claude_code/routines/{routine_id}/fire",
        {"text": text},
        {"Authorization": f"Bearer {token}",
         "anthropic-beta": "experimental-cc-routine-2026-04-01",
         "anthropic-version": "2023-06-01"},
    ).get("claude_code_session_url", "")


def error_text(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}"
    return str(e)


class Config:
    def __init__(self, path):
        self.cp = configparser.ConfigParser(interpolation=None)
        try:
            with open(path) as f:
                self.cp.read_file(f)
        except (OSError, configparser.Error) as e:
            die(f"cannot read config: {e}")
        if MAIN not in self.cp:
            die(f"{path} has no [{MAIN}] section")
        for section in self.cp.sections():
            known = MAIN_KEYS if section == MAIN else REPO_KEYS
            for key in set(self.cp[section]) - known:
                die(f"unknown key '{key}' in [{section}]")

        self.main = self.cp[MAIN]
        self.bot = self.main.get("bot_user", "openwrt-ai")
        self.max_fires = self.number(self.main.get("max_fires", ""),
                                     "max_fires", 25)

        repos = self.words(self.main, "repos")
        for repo in repos + self.words(self.main, "skip"):
            if not REPO_RE.fullmatch(repo):
                die(f"'{repo}' is not an owner/name repository")
        self.repos = [r for r in repos if r not in self.words(self.main, "skip")]
        self.unused = [s for s in self.cp.sections() if s not in [MAIN, *self.repos]]

    @staticmethod
    def number(value, key, default):
        value = value.strip() or str(default)
        if not value.isdecimal() or int(value) < 1:
            die(f"{key} must be a positive number, not '{value}'")
        return int(value)

    @staticmethod
    def words(section, key):
        """Split a list value and drop duplicates."""
        words = re.split(r"[\s,]+", section.get(key, ""))
        return list(dict.fromkeys(filter(None, words)))

    def get(self, repo, key):
        """A per-repository value, falling back to the [nightly] one."""
        own = self.cp[repo].get(key) if repo in self.cp else None
        return (own if own is not None else self.main.get(key, "")).strip()

    def max_prs(self, repo):
        return self.number(self.get(repo, "max_prs"), "max_prs", 8)

    def extra_repos(self, repo):
        """The global extra repositories plus the repository's own ones."""
        extra = self.words(self.main, "extra_repos")
        if repo in self.cp:
            extra += self.words(self.cp[repo], "extra_repos")
        for entry in extra:
            if not REPO_RE.fullmatch(entry) and not EXTRA_RE.fullmatch(entry):
                die(f"extra_repos entry '{entry}' is neither owner/name[:ref] "
                    "nor http(s)://host/path:ref")
        # The reviewed repository itself is already in the session.
        return [e for e in dict.fromkeys(extra) if e.split(":")[0] != repo]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG,
                    help="config file (default: %(default)s)")
    ap.add_argument("-n", "--dry-run", action="store_true",
                    help="show what would be fired, fire nothing")
    ap.add_argument("repo", nargs="*",
                    help="only handle these configured repositories")
    args = ap.parse_args()

    path = Path(args.config).expanduser()
    cfg = Config(path)
    if not args.dry_run:
        # Held until the process exits.
        lock = os.open(path, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            die("another run is still active")

    for repo in args.repo:
        if repo not in cfg.repos:
            die(f"{repo} is not one of the configured repos")
    repos = args.repo or cfg.repos
    if not repos:
        die("no repos configured")

    # Settle every setting before the first fire, so that a mistake in the
    # config cannot stop a run halfway through.
    extra = {repo: cfg.extra_repos(repo) for repo in repos}
    max_prs = {repo: cfg.max_prs(repo) for repo in repos}
    routines = {}
    if not args.dry_run:
        for repo in repos:
            routine_id = cfg.get(repo, "routine_id")
            token_file = cfg.get(repo, "routine_token_file")
            if not re.fullmatch(r"trig_\w+", routine_id) or not token_file:
                die(f"{repo}: routine_id (trig_...) and routine_token_file "
                    "must be set")
            routines[repo] = routine_id, read_secret(token_file)
    elif cfg.unused:
        # Fine for repositories left out on purpose, but shows a mistyped name.
        log(f"not in repos, section ignored: {' '.join(cfg.unused)}")
    gh_token = github_token(cfg.main.get("github_token_file", "").strip())

    failed = False

    def check(repo):
        try:
            return prs_needing_review(gh_token, repo, cfg.bot)
        except (OSError, RuntimeError, ValueError) as e:
            return e

    with ThreadPoolExecutor(8) as pool:
        results = dict(zip(repos, pool.map(check, repos)))
    pending = {}
    for repo, result in results.items():
        if isinstance(result, Exception):
            log(f"{repo}: cannot list PRs: {error_text(result)}")
            failed = True
        elif result:
            pending[repo] = result
    log(f"{len(pending)} of {len(repos)} repositories have PRs to review")

    refless = sorted({e for r in pending for e in extra[r] if ":" not in e})
    try:
        branches = default_branches(gh_token, refless)
    except (OSError, ValueError) as e:
        die(f"cannot look up default branches: {error_text(e)}")
    for entry in refless:
        if entry not in branches:
            log(f"extra repository {entry} not found, leaving it out")
            failed = True

    # Most recent activity first, so that a repository working off a backlog
    # does not keep the others waiting once max_fires is reached.
    order = sorted(pending, key=lambda r: pending[r][0][1], reverse=True)
    exhausted = set()
    fired = 0
    for repo in order:
        numbers = [str(number) for number, _ in pending[repo]]
        now = ",".join(numbers[:max_prs[repo]])
        left = len(numbers) - max_prs[repo]
        what = f"{repo}: PRs {now}" + (f" ({left} more left)" if left > 0 else "")
        if fired >= cfg.max_fires:
            log(f"{what}: postponed, max_fires reached")
            continue
        refs = [e if ":" in e else f"{e}:{branches[e]}"
                for e in extra[repo] if ":" in e or e in branches]
        text = (f"mode=nightly-digest\nrepo={repo}\npr_numbers={now}\n"
                f"extra_repos={','.join(refs)}")
        if args.dry_run:
            log(f"{what}: would fire with\n    " + text.replace("\n", "\n    "))
            fired += 1
            continue
        routine_id, token = routines[repo]
        if routine_id in exhausted:
            log(f"{what}: postponed, routine is rate limited")
            continue
        try:
            # Count failures too: a timed out request may have started a session.
            fired += 1
            log(f"{what}: fired {fire(routine_id, token, text)}")
        except (OSError, ValueError) as e:
            log(f"{what}: fire failed: {error_text(e)}")
            failed = True
            if isinstance(e, urllib.error.HTTPError) and e.code == 429:
                exhausted.add(routine_id)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
