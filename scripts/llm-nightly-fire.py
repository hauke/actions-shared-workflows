#!/usr/bin/env python3
"""Fire the LLM review routine for the pull requests which need a review.

Looks through the repositories named in a config file and starts one session
per pull request whose head the bot has not reviewed yet, or where CI finished
with failures after the review. Meant to run every hour from cron or a systemd
timer, what one run leaves over is found again by the next one.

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
import time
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
# it reviewed and when it looked at CI in there, together with the failures it
# found, see llm-review-prompts/llm-pr-review.md.
HEAD_RE = re.compile(r"<!-- openwrt-ai-review:head=([0-9a-f]{40}) -->")
CI_RE = re.compile(r"<!-- openwrt-ai-review:ci=([0-9-]+T[0-9:]+Z) -->")
CI_HEADING = "## CI failures"

# States of check runs in GraphQL.
CI_RUNNING = {"IN_PROGRESS", "PENDING", "QUEUED", "WAITING"}
CI_FAILED = {"FAILURE", "STARTUP_FAILURE", "TIMED_OUT"}
# The app of openwrt[bot]. It repeats its formality checks after every comment,
# also after the one of the review, which does not explain them anyway.
FORMALITY_APP = "openwrt"

# What a session is started for, the most important first.
KINDS = ["first review", "re-review", "CI update"]
FIRST_REVIEW, RE_REVIEW, CI_UPDATE = range(3)

# Weblate pushes every few minutes for hours while somebody translates. Wait until
# its last push is this many seconds ago before reviewing its PR again.
WEBLATE_USER = "weblate"
SETTLE = 3600

# The 100 most recently updated open PRs of a repository are looked at. GitHub
# stops a query after ten seconds with a 502, so ask for a few at a time.
PR_PAGE = 25
PR_PAGES = 4

# The bot edits its comment on every review, so sorting by update keeps it in
# view.
PR_QUERY = """
query($owner: String!, $name: String!, $bot: String!, $count: Int!,
      $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: $count, after: $after, states: OPEN,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number updatedAt headRefOid author { login }
        reviews(last: 1, author: $bot) { nodes { commit { oid } } }
        comments(first: 100, orderBy: {field: UPDATED_AT, direction: DESC}) {
          nodes { author { login } body updatedAt }
        }
        commits(last: 1) {
          nodes { commit { committedDate statusCheckRollup { contexts {
            checkRunCountsByState { state count }
          } } } }
        }
        timelineItems(last: 1, itemTypes: HEAD_REF_FORCE_PUSHED_EVENT) {
          nodes { ... on HeadRefForcePushedEvent { createdAt } }
        }
      }
    }
  }
}"""


class PullRequest(NamedTuple):
    repo: str
    number: int
    updated: str
    kind: int  # index into KINDS
    settling: bool  # Weblate is still pushing, wait with the next review

    def __str__(self):
        return f"{self.repo}#{self.number} ({KINDS[self.kind]})"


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


def request(url, headers, body=None):
    """GET, or POST if there is a body."""
    req = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "User-Agent": "llm-nightly-fire", **headers})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def graphql(token, query, **variables):
    """Run a query. It changes nothing, so try again if the server fails."""
    for delay in 5, 15, None:
        try:
            return request("https://api.github.com/graphql",
                           {"Authorization": f"Bearer {token}"},
                           {"query": query, "variables": variables})
        except OSError as e:
            if delay is None or getattr(e, "code", 500) < 500:
                raise
            time.sleep(delay)


def open_prs(token, repo, bot):
    """The most recently updated open pull requests of a repository."""
    owner, name = repo.split("/")
    prs = {}
    after = None
    for _ in range(PR_PAGES):
        reply = graphql(token, PR_QUERY, owner=owner, name=name, bot=bot,
                        count=PR_PAGE, after=after)
        if reply.get("errors"):
            raise RuntimeError(reply["errors"][0]["message"])
        page = reply["data"]["repository"]["pullRequests"]
        # One which is updated meanwhile can show up twice.
        prs.update((pr["number"], pr) for pr in page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    return prs.values()


def summary_comment(pr, bot):
    """The comment the bot keeps on a pull request, or None."""
    for comment in pr["comments"]["nodes"]:
        if ((comment["author"] or {}).get("login") == bot
                and HEAD_RE.search(comment["body"])):
            return comment
    return None


def last_reviewed(pr, comment):
    """The commit the bot reviewed last, or None if it never did."""
    if comment:
        return HEAD_RE.search(comment["body"])[1]
    # Last reviewed before the bot started to keep that comment.
    for review in pr["reviews"]["nodes"]:
        return (review["commit"] or {}).get("oid", "")
    return None


def settling(pr):
    """Whether this is a PR of Weblate, pushed less than SETTLE seconds ago.

    GitHub only tells the time of a force-push. For any other push use the one
    of the commit, which can be older.
    """
    if (pr["author"] or {}).get("login") != WEBLATE_USER:
        return False

    def timestamp(seconds):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))

    times = [node["createdAt"] for node in pr["timelineItems"]["nodes"]]
    times += [node["commit"]["committedDate"] for node in pr["commits"]["nodes"]]
    now = time.time()
    # A commit can be dated in the future, which must not block the PR.
    return any(timestamp(now - SETTLE) < t <= timestamp(now) for t in times)


def ci_result(token, repo, sha):
    """When the last check run of a commit completed, and whether any failed."""
    last = ""
    failed = False
    page = 1
    while True:
        runs = request(
            f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs"
            f"?per_page=100&page={page}",
            {"Authorization": f"Bearer {token}"})["check_runs"]
        for run in runs:
            if (run["app"] or {}).get("slug") != FORMALITY_APP:
                last = max(last, run["completed_at"] or "")
                failed |= (run["conclusion"] or "").upper() in CI_FAILED
        if len(runs) < 100:
            return last, failed
        page += 1


def ci_outdated(token, repo, pr, comment):
    """Whether CI finished after the bot wrote about it in its comment.

    Only counts if there is something to explain, or an explanation to drop.
    """
    states = set()
    for node in pr["commits"]["nodes"]:
        rollup = node["commit"]["statusCheckRollup"] or {"contexts": {}}
        for check in rollup["contexts"].get("checkRunCountsByState") or []:
            if check["count"]:
                states.add(check["state"])
    if not states or states & CI_RUNNING:
        return False
    explained = CI_HEADING in comment["body"]
    if not states & CI_FAILED and not explained:
        return False
    # Comments written before the prompt recorded the time have no marker.
    seen = CI_RE.search(comment["body"])
    seen = seen[1] if seen else comment["updatedAt"]
    last, failed = ci_result(token, repo, pr["headRefOid"])
    return last > seen and (failed or explained)


def prs_needing_review(token, repo, bot):
    """The pull requests to start a session for."""
    pending = []
    for pr in open_prs(token, repo, bot):
        comment = summary_comment(pr, bot)
        reviewed = last_reviewed(pr, comment)
        if reviewed is None:
            kind = FIRST_REVIEW
        elif reviewed != pr["headRefOid"]:
            kind = RE_REVIEW
        elif comment and ci_outdated(token, repo, pr, comment):
            kind = CI_UPDATE
        else:
            continue
        pending.append(PullRequest(repo, pr["number"], pr["updatedAt"], kind,
                                   kind == RE_REVIEW and settling(pr)))
    return pending


def review_order(prs):
    """By kind, the ones of the same kind by most recent activity."""
    return sorted(sorted(prs, key=lambda pr: pr.updated, reverse=True),
                  key=lambda pr: pr.kind)


def fire(routine_id, token, pr):
    """Start one session and return its URL. Never retried: not idempotent."""
    text = f"mode=pr-review\nbase_repo={pr.repo}\npr_number={pr.number}"
    return request(
        f"https://api.anthropic.com/v1/claude_code/routines/{routine_id}/fire",
        {"Authorization": f"Bearer {token}",
         "anthropic-beta": "experimental-cc-routine-2026-04-01",
         "anthropic-version": "2023-06-01"},
        {"text": text},
    ).get("claude_code_session_url", "")


def error_text(e):
    if isinstance(e, urllib.error.HTTPError):
        text = e.read().decode(errors="replace")
        try:
            text = json.loads(text)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            pass
        # The load balancer answers with a web page.
        return f"HTTP {e.code}: {e.reason if text.startswith('<') else text[:300]}"
    return str(e)


def retry_text(e):
    """From when on the API accepts requests again, if it says so."""
    seconds = e.headers.get("Retry-After") or ""
    if not seconds.isdecimal():
        return ""
    then = time.localtime(time.time() + int(seconds))
    return time.strftime(" (try again after %Y-%m-%d %H:%M)", then)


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
    waiting = [pr for pr in pending if pr.settling]
    pending = [pr for pr in pending if not pr.settling]
    count = [sum(pr.kind == kind for pr in pending) for kind in range(3)]
    log(f"{len(pending)} PRs: {count[FIRST_REVIEW]} to review for the first "
        f"time, {count[RE_REVIEW]} again, {count[CI_UPDATE]} CI updates")
    if waiting:
        log("Weblate is still pushing, left for a later run: "
            + ", ".join(f"{pr.repo}#{pr.number}" for pr in waiting))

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
                # a limit is normal, everything else is a mistake. It can be the
                # hourly one or the usage of the account, so print the reason.
                closed.add(routine_id)
                left += 1
                if e.code == 429:
                    log(f"{pr}: postponed, {error_text(e)}{retry_text(e)}")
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
