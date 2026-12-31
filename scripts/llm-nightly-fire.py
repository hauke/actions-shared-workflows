#!/usr/bin/env python3
"""Fire the LLM review routine for the pull requests which need a review.

Looks through the repositories named in a config file and starts one session
per pull request whose head the bot has not reviewed yet. Meant to run every
hour from cron or a systemd timer, what one run leaves over is found again by
the next one.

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
from typing import NamedTuple

# The first one which exists is used, they are not merged.
CONFIGS = [Path(__file__).resolve().with_name("llm-nightly.conf"),
           Path("~/.config/llm-nightly/config").expanduser()]
MAIN = "nightly"
REPO_KEYS = {"routine_id", "routine_token_file"}
MAIN_KEYS = REPO_KEYS | {
    "repos", "skip", "bot_user", "max_fires", "github_token_file",
}

REPO_RE = re.compile(r"[\w.-]+/[\w.-]+")
# The review routine keeps one comment per pull request and records the commit
# it reviewed in there, see llm-review-prompts/llm-pr-review.md.
MARKER_RE = re.compile(r"<!-- openwrt-ai-review:head=([0-9a-f]{40}) -->")

# The 100 most recently updated open PRs of a repository. The bot edits its
# comment on every review, so sorting by update keeps it in view.
PR_QUERY = """
query($owner: String!, $name: String!, $bot: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 100, states: OPEN,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number updatedAt headRefOid
        reviews(last: 1, author: $bot) { nodes { commit { oid } } }
        comments(first: 100, orderBy: {field: UPDATED_AT, direction: DESC}) {
          nodes { author { login } body }
        }
      }
    }
  }
}"""


class PullRequest(NamedTuple):
    repo: str
    number: int
    updated: str
    new: bool  # the bot has not reviewed it at all

    def __str__(self):
        kind = "first review" if self.new else "re-review"
        return f"{self.repo}#{self.number} ({kind})"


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


def last_reviewed(pr, bot):
    """The commit the bot reviewed last, or None if it never did."""
    for comment in pr["comments"]["nodes"]:
        if (comment["author"] or {}).get("login") == bot:
            marker = MARKER_RE.search(comment["body"])
            if marker:
                return marker[1]
    # Last reviewed before the bot started to keep that comment.
    for review in pr["reviews"]["nodes"]:
        return (review["commit"] or {}).get("oid", "")
    return None


def prs_needing_review(token, repo, bot):
    """The pull requests whose head the bot has not reviewed."""
    owner, name = repo.split("/")
    reply = graphql(token, PR_QUERY, owner=owner, name=name, bot=bot)
    if reply.get("errors"):
        raise RuntimeError(reply["errors"][0]["message"])
    pending = []
    for pr in reply["data"]["repository"]["pullRequests"]["nodes"]:
        reviewed = last_reviewed(pr, bot)
        if reviewed != pr["headRefOid"]:
            pending.append(PullRequest(repo, pr["number"], pr["updatedAt"],
                                       reviewed is None))
    return pending


def review_order(prs):
    """First the never reviewed ones, each group by most recent activity."""
    return sorted(sorted(prs, key=lambda pr: pr.updated, reverse=True),
                  key=lambda pr: not pr.new)


def fire(routine_id, token, pr):
    """Start one session and return its URL. Never retried: not idempotent."""
    text = f"mode=pr-review\nbase_repo={pr.repo}\npr_number={pr.number}"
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


def find_config():
    for path in CONFIGS:
        if path.is_file():
            return path
    die(f"no config file, looked for {' and '.join(map(str, CONFIGS))}")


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
                                     "max_fires", 30)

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


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("-c", "--config",
                    help="config file (default: llm-nightly.conf next to this "
                         "script, then ~/.config/llm-nightly/config)")
    ap.add_argument("-n", "--dry-run", action="store_true",
                    help="show what would be fired, fire nothing")
    ap.add_argument("repo", nargs="*",
                    help="only handle these configured repositories")
    args = ap.parse_args()

    path = Path(args.config).expanduser() if args.config else find_config()
    log(f"using {path}")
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
    pending = []
    for repo, result in results.items():
        if isinstance(result, Exception):
            log(f"{repo}: cannot list PRs: {error_text(result)}")
            failed = True
        else:
            pending += result
    new = sum(pr.new for pr in pending)
    log(f"{len(pending)} PRs to review: {new} for the first time, "
        f"{len(pending) - new} again")

    fired = 0
    left = 0
    closed = set()  # routines which accept nothing more in this run
    for pr in review_order(pending):
        routine_id, token = routines.get(pr.repo, (None, None))
        if fired >= cfg.max_fires or routine_id in closed:
            left += 1
            continue
        if args.dry_run:
            log(f"{pr}: would fire")
            fired += 1
            continue
        try:
            log(f"{pr}: fired {fire(routine_id, token, pr)}")
            fired += 1
        except (OSError, ValueError) as e:
            if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                # Refused, and it would refuse the other PRs as well. Reaching
                # the hourly limit is normal, everything else is a mistake.
                closed.add(routine_id)
                left += 1
                if e.code == 429:
                    log(f"{pr}: postponed, the routine is rate limited")
                    continue
            else:
                # Count it, a timed out request may have started a session.
                fired += 1
            log(f"{pr}: fire failed: {error_text(e)}")
            failed = True
    if left:
        log(f"{left} PRs left for the next run")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
