#!/usr/bin/env python3
"""Check out the repositories which the LLM review sessions work with.

  setup             clone everything in llm-review-repos.list, for the setup
                    script of the cloud environment, whose result is cached
  update REPO PR    bring the clones up to date and check out a pull request,
                    the first step of every review session
  kernel REPO PR BRANCH
                    put together the kernel source files a pull request for
                    BRANCH changes, with all patches of OpenWrt applied

Nothing from a pull request is executed. See docs/llm-review-setup.md.
"""

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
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

# Kernel patches and files of a target, or the generic ones.
KERNEL_PATH_RE = re.compile(
    r"target/linux/([\w-]+)/(?:patches|files|backport|pending|hack)"
    r"(?:-(\d+\.\d+))?/")
LINUX_VERSION_RE = re.compile(r"^LINUX_VERSION-(\d+\.\d+)\s*=\s*([\w.-]*)", re.M)
# The files a patch touches.
PATCHED_RE = re.compile(rb"^(?:--- a/|\+\+\+ b/|rename from )([^\t\r\n]+)", re.M)

GITHUB_RE = re.compile(r"(\w[\w.-]*)/(\w[\w.-]*)")
# The ref is whatever follows the last ":".
ENTRY_RE = re.compile(
    r"(?P<source>https?://[^\s:]+(?::\d+)?/[^\s:]+|\w[\w.-]*/\w[\w.-]*)"
    r"(?::(?P<ref>\w[\w./-]*))?(?P<partial>\s+partial)?")


# Only one thread may fetch a kernel release.
LINUX_LOCK = threading.Lock()


class Failed(Exception):
    pass


def log(msg):
    print(msg, flush=True)


class Git:
    """Runs git commands which all have to finish before one deadline."""

    def __init__(self, budget):
        self.deadline = time.monotonic() + budget

    def __call__(self, *args, cwd=None, env=None):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise Failed("no time left")
        # In a process group of its own, to also stop the helpers of git.
        proc = subprocess.Popen(
            ["git", *args], cwd=cwd, text=True, errors="replace",
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})})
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


def find_repo(repos, name):
    """The repository of a pull request, which may not be in the list."""
    repo = next((r for r in repos if r.source == name and not r.ref), None)
    if not repo:
        repo = Repo(name)
        repo.full = True
        # Keeps a fork apart from the listed repository of the same name.
        repo.path = repo.path.with_name(name.replace("/", "-"))
    return repo


def update(name, number):
    git = Git(UPDATE_BUDGET)
    repos = load()
    target = find_repo(repos, name)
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


class KernelTree:
    """The source files which OpenWrt changes in the kernel of one target."""

    def __init__(self, git, repo, linux, tree, target, version, tag, path):
        self.git, self.repo, self.linux = git, repo, linux
        self.tree, self.target, self.version = tree, target, version
        self.tag = tag  # of the kernel release
        self.path = path
        self.own = {}  # file of OpenWrt: content
        self.patches = {}  # patch: content, in the order they are applied
        self.failed = {}  # patch: what went wrong

    def read(self):
        """Read what OpenWrt adds, and return the files the patches touch."""
        with tempfile.TemporaryDirectory() as tmp:
            dirs = [self.extract(Path(tmp), name)
                    for name in dict.fromkeys(["generic", self.target])]
            patches = [patch for name in ("backport", "pending", "hack")
                       for patch in self.files(dirs[0] / f"{name}-{self.version}")]
            if self.target != "generic":
                own = dirs[1] / f"patches-{self.version}"
                patches += self.files(own if own.is_dir() else dirs[1] / "patches")
            self.patches = {str(patch.relative_to(tmp)): patch.read_bytes()
                            for patch in patches}
            for top in dirs:
                for name in ("files", f"files-{self.version}"):
                    for file in self.files(top / name, "**/*"):
                        self.own[file.relative_to(top / name)] = file.read_bytes()
        return {name.decode(errors="replace") for patch in self.patches.values()
                for name in PATCHED_RE.findall(patch)}

    def write(self, names):
        """Do what Kernel/Patch/Default in include/quilt.mk does."""
        self.path.mkdir(parents=True)
        self.get_linux(names)
        for file, content in self.own.items():
            dest = self.path / file
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        for name, patch in self.patches.items():
            self.apply(name, patch)

    def extract(self, tmp, name):
        """Write a directory of the tree to disk, without touching the clone."""
        name = f"target/linux/{name}"
        # A pull request can add a target.
        if self.git("ls-tree", self.tree, name, cwd=self.repo.path):
            # Unlike most other commands, read-tree downloads what is missing
            # in a partial clone at once.
            self.git("--git-dir", str(self.repo.path / ".git"),
                     "--work-tree", str(tmp), "read-tree", "-u",
                     f"--prefix={name}/", f"{self.tree}:{name}",
                     cwd=tmp, env={"GIT_INDEX_FILE": str(tmp / ".index")})
        return tmp / name

    @staticmethod
    def files(path, pattern="*"):
        # No links, a pull request could let them point anywhere.
        return sorted(file for file in path.glob(pattern)
                      if file.is_file() and not file.is_symlink())

    def get_linux(self, names):
        """Write these files as they are in the release of the kernel."""
        tag = self.tag
        with LINUX_LOCK:
            if not self.git("tag", "--list", tag, cwd=self.linux.path):
                self.git("fetch", "--quiet", "--depth=1", "origin", "tag", tag,
                         cwd=self.linux.path)
        known = self.git("ls-tree", "-r", "--name-only", tag, cwd=self.linux.path)
        names = sorted(names.intersection(known.splitlines()))
        if not names:
            return
        with tempfile.TemporaryDirectory() as tmp:
            tar = Path(tmp) / "linux.tar"
            self.git("archive", f"--output={tar}", tag, "--", *names,
                     cwd=self.linux.path)
            shutil.unpack_archive(tar, self.path, filter="data")

    def apply(self, name, patch):
        # Like scripts/patch-kernel.sh, but goes on after a failure. With
        # --unified, patch never takes the input for a script of ed.
        proc = subprocess.run(
            ["patch", "--force", "--strip=1", "--unified", "--reject-file=-",
             "--no-backup-if-mismatch", "--directory", str(self.path)],
            input=patch, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=60)
        if proc.returncode:
            lines = proc.stdout.decode(errors="replace").splitlines()
            self.failed[name] = [line for line in lines
                                 if "FAILED" in line or "patch:" in line
                                 or "can't find" in line][:5] or lines[-2:]


def kernel_tag(git, repo, trees, version):
    """The release of a kernel version in the first tree which has one."""
    for tree in trees:
        for path in "target/linux/generic", "include":
            try:
                text = git("show", f"{tree}:{path}/kernel-{version}", cwd=repo.path)
            except Failed:
                continue
            for match in LINUX_VERSION_RE.finditer(text):
                if match[1] == version:
                    return f"v{version}{match[2]}"
    raise Failed(f"found no release of kernel {version}")


def kernel_targets(git, repo, trees):
    """The targets and kernel versions whose source changes between trees."""
    changed = git("diff", "--name-only", "--no-renames", *trees, "--",
                  "target/linux", cwd=repo.path)
    found = {match.groups() for match in
             map(KERNEL_PATH_RE.match, changed.splitlines()) if match}
    listing = git("ls-tree", "--name-only", trees[1], "target/linux/generic/",
                  cwd=repo.path)
    versions = re.findall(r"/backport-(\d+\.\d+)$", listing, re.M)
    found = {(target, v) for target, version in found for v in versions
             if version in (None, v)}
    # The source of a target has the generic changes as well.
    own = {v for target, v in found if target != "generic"}
    return sorted((target, v) for target, v in found
                  if target != "generic" or v not in own)


def kernel(name, number, branch):
    git = Git(UPDATE_BUDGET)
    repos = load()
    repo = find_repo(repos, name)
    linux = next(r for r in repos if r.source == "gregkh/linux")
    base, head = f"origin/{branch}", f"refs/pr/{number}"
    for ref in base, head:
        git("rev-parse", "--verify", "--quiet", ref, cwd=repo.path)
    try:
        # As it would be after the merge.
        trees = base, git("merge-tree", "--write-tree", base, head, cwd=repo.path)
    except Failed:
        log("The pull request has conflicts, this is its own state.")
        trees = git("merge-base", base, head, cwd=repo.path), head

    targets = kernel_targets(git, repo, trees)
    if not targets:
        log("no kernel patches or files changed")
    shutil.rmtree(BASE / "kernel" / str(number), ignore_errors=True)
    for target, version in targets:
        top = BASE / "kernel" / str(number) / f"{target}-{version}"
        # The pull request can also add a kernel version.
        old, new = sides = [
            KernelTree(git, repo, linux, tree, target, version,
                       kernel_tag(git, repo, [tree, trees[1]], version), top / side)
            for tree, side in zip(trees, ("before", "after"))]
        # Both get the same files, otherwise they cannot be compared.
        names = old.read() | new.read()
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda side: side.write(names), sides))
        log(f"{target}, kernel {new.tag}:")
        log(f"  {old.path}")
        log(f"  {new.path}")
        for patch, lines in new.failed.items():
            if patch in old.failed:
                log(f"  did not apply before either: {patch}")
                continue
            log(f"  does not apply: {patch}")
            for line in lines:
                log(f"    {line}")
    return 0


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="clone all repositories")
    up = sub.add_parser("update", help="update them and check out a pull request")
    ke = sub.add_parser("kernel", help="apply the kernel patches of OpenWrt")
    for cmd in up, ke:
        cmd.add_argument("repo", help="owner/name of the reviewed repository")
        cmd.add_argument("pr", type=int, help="number of the pull request")
    ke.add_argument("branch", help="branch the pull request is for")
    args = ap.parse_args()
    if args.command == "setup":
        return setup()
    if not GITHUB_RE.fullmatch(args.repo) or args.pr < 1:
        ap.error("REPO must be owner/name and PR a positive number")
    if args.command == "update":
        return update(args.repo, args.pr)
    try:
        return kernel(args.repo, args.pr, args.branch)
    except (Failed, OSError, subprocess.SubprocessError) as e:
        log(f"error: cannot put together the kernel source: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
