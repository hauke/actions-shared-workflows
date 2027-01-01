# LLM PR review — setup

Per-PR and nightly LLM-driven code review for OpenWrt repositories. Powered
by Claude Code routines fired over their HTTP API from GitHub Actions, so
forked-PR review works without exposing repo secrets to fork workflows.

There are two ways to run it. *Hourly reviews without a workflow* below is a
local cron job which reviews many repositories without any setup in them, with
one session per PR. Everything before that section describes the GitHub Actions
workflows, which it is meant to replace.

## Architecture

Two routines per consumer repository:

- **PR review routine** — fired by `pull_request_target: [opened, reopened]`.
  Posts inline line-anchored comments for issues, and one summary comment per
  PR with the commit-vs-message checks. No recap of the change, and inline
  comments are capped at three sentences plus an optional `suggestion` block.
  The hourly reviews use the same prompt, so this routine needs the
  *Cloud environment* described there as well and ignores `extra_repos`.
- **Nightly digest routine** — fired by an Actions cron at 03:00 UTC. Walks
  open PRs that have new commits since the last bot review and posts a new
  review covering only the newly-added commits, and replies
  `fixed, thanks` on its own earlier inline comments that the new commits
  resolve — only where nobody else has replied in that thread. Workflow
  skips the API fire entirely when no PR has changed, so quiet nights cost
  nothing.

Two reusable workflows live in this repository
(`openwrt/actions-shared-workflows`):

- `.github/workflows/reusable_llm-pr-review.yml`
- `.github/workflows/reusable_llm-nightly-digest.yml`

Each consumer repo (`openwrt`, `luci`, `netifd`, …) ships a thin
`.github/workflows/llm-review.yml` wrapper that calls the reusable workflows.

## Cap math

Routine `/fire` calls count against a per-account daily routine cap. With
this design:

- 1 fire per opened/reopened PR
- At most 1 fire per night (skipped when no PR has new commits)
- Re-pushes do not fire — they are picked up by the next nightly digest

Effective new-PR fires per day: cap minus 1 (for the nightly).

## One-time bot setup

Done once for the entire OpenWrt org, not per repo.

1. Use the dedicated bot GitHub account `openwrt-ai`.
2. Sign in to https://claude.ai as `openwrt-ai` and link the GitHub identity.
3. Install the Claude GitHub App on the `openwrt-ai` account, scoped to the
   consumer repos that will use the review.

No special repo role is required: posting PR reviews and inline comments
works for any GitHub user on a public repository.

## Per-repo routine creation

Done twice per consumer repo (once for the PR routine, once for the nightly
routine), as `openwrt-ai` at https://claude.ai/code/routines.

For each routine:

1. **New routine.** Name it `<repo>-llm-pr-review` or
   `<repo>-llm-nightly-digest` (e.g. `openwrt-llm-pr-review`).
2. **Prompt.** Copy the corresponding prompt from this repo:
   - `llm-review-prompts/llm-pr-review.md`
   - `llm-review-prompts/llm-nightly-digest.md`
3. **Repository.** Attach only the consumer repo. Leave
   *Allow unrestricted branch pushes* OFF.
4. **Connectors.** Trim to GitHub only. Disable Gmail, Drive, Calendar, etc.
5. **Model.** Sonnet 4.6 is a reasonable default. Switch to Opus 4.7 if
   reviews feel underpowered for the repo.
6. **Trigger.** Add an **API** trigger. Click **Generate token** — the token
   is shown once. Copy it directly into the consumer repo's secret
   (see next section). Note the routine ID (`trig_...`) — this goes into a
   variable.

## Per-repo GitHub configuration

In each consumer repo's *Settings → Secrets and variables → Actions*:

| Name                          | Type     | Value                                  |
| ----------------------------- | -------- | -------------------------------------- |
| `LLM_ROUTINE_ID_PR`           | variable | `trig_...` ID of the PR review routine |
| `LLM_ROUTINE_TOKEN_PR`        | secret   | Bearer token for the PR review routine |
| `LLM_ROUTINE_ID_NIGHTLY`      | variable | `trig_...` ID of the nightly routine   |
| `LLM_ROUTINE_TOKEN_NIGHTLY`   | secret   | Bearer token for the nightly routine   |

Then drop the consumer wrapper into the repo at
`.github/workflows/llm-review.yml`. A template is in `openwrt/openwrt`'s
copy of this file; the basic shape is:

```yaml
name: LLM Review

on:
  pull_request_target:
    types: [opened, reopened]
  schedule:
    - cron: '0 3 * * *'
  workflow_dispatch:

permissions: {}

concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number || 'nightly' }}
  cancel-in-progress: false

jobs:
  pr-review:
    if: github.event_name == 'pull_request_target' && github.repository_owner == 'openwrt'
    permissions: {}
    uses: openwrt/actions-shared-workflows/.github/workflows/reusable_llm-pr-review.yml@main
    with:
      routine_id: ${{ vars.LLM_ROUTINE_ID_PR }}
      # extra_repos: gregkh/linux:v6.18.21
    secrets:
      llm_routine_token: ${{ secrets.LLM_ROUTINE_TOKEN_PR }}

  nightly:
    if: (github.event_name == 'schedule' || github.event_name == 'workflow_dispatch') && github.repository_owner == 'openwrt'
    permissions:
      pull-requests: read
    uses: openwrt/actions-shared-workflows/.github/workflows/reusable_llm-nightly-digest.yml@main
    with:
      routine_id: ${{ vars.LLM_ROUTINE_ID_NIGHTLY }}
      # extra_repos: gregkh/linux:v6.18.21
    secrets:
      llm_routine_token: ${{ secrets.LLM_ROUTINE_TOKEN_NIGHTLY }}
```

## Per-repo project rules (optional)

Drop a `.github/llm-review-rules.md` file into the consumer repo to teach
the routine project-specific patterns to flag. The routine reads it at
session start. Typical content: deprecated bindings the project is
migrating away from, where in-tree neighbours still use the old form.
See `openwrt/openwrt/.github/llm-review-rules.md` for an example.

A project in C without this file is reviewed with the shared
`llm-review-prompts/rules-c-projects.md` of this repository. A file of its own
replaces that one, it is not read in addition.

## Customising per repo

Reusable workflow inputs:

| Input         | Default          | Notes                                                                                    |
| ------------- | ---------------- | ---------------------------------------------------------------------------------------- |
| `routine_id`  | required         | The `trig_...` ID for that routine.                                                      |
| `extra_repos` | `''`             | Comma-separated entries, each either `owner/name:ref` or a full `http(s)://host/path[.git]:ref` (e.g. `gregkh/linux:v6.18.21,https://thekelleys.org.uk/git/dnsmasq.git:master`). The ref is required and is checked out as a shallow clone. The routine inspects the PR and only consults the entries it actually needs. |
| `max_prs`     | `16` (nightly)   | Upper bound on PRs per nightly session.                                                  |
| `bot_user`    | `openwrt-ai`     | Nightly digest only. Used to identify the bot's own previous reviews.                    |

`extra_repos` is a *list of repos the routine may clone if relevant*.
Each entry takes one of two forms:

- `owner/name:ref` — GitHub shorthand, expanded to `https://github.com/owner/name`.
- `http(s)://host/path[.git]:ref` — any other public HTTPS git remote
  (e.g. `https://thekelleys.org.uk/git/dnsmasq.git:master`,
  `https://git.w1.fi/hostap.git:main`).

The ref (tag or branch) is required and is checked out as a shallow
clone. The routine itself decides whether each entry is needed based
on the PR's changed files, so it is safe to list reference repos you
only sometimes need (for example, the Linux stable tree at a specific
kernel version). The same repo may appear at several refs — entries
land in distinct directories keyed by the ref, and the routine picks
the version that matches the PR.

For `openwrt/openwrt`, the consumer wrapper computes `extra_repos`
dynamically by reading the `target/linux/generic/kernel-*` files in the
base branch, so the kernel version is always current. Other consumer repos
can either pass a static `extra_repos` value or add a similar pre-step.

Cron time can be changed in the consumer wrapper. Default 03:00 UTC.

## Hourly reviews without a workflow

`scripts/llm-nightly-fire.py` looks through many repositories from a local cron
job and starts one session for every PR which needs a review. The repositories
need no wrapper workflow, variables or secrets.

- **Which PRs.** All open PRs whose head the bot has not reviewed. PRs without
  any review go first, over all repositories, then the ones which changed since
  their last review. Only the 100 most recently updated PRs of a repository are
  looked at. Weblate pushes every few minutes while somebody translates, so its
  PRs are only reviewed again when the last push is an hour ago.
- **What is posted.** New findings on the code are posted as a review with
  inline comments. Everything else is in one comment per PR, which the bot
  edits on every review. It names the reviewed commit, lists the
  commit-message problems which are still open, and explains why CI failed.
  GitHub does not notify anybody about an edited comment.
- **CI.** A review starts no matter whether CI is pending, running or done, and
  never waits for it. It explains the jobs which have failed by the time it
  posts. If CI finishes later, or is run again, another session updates only
  this part of the comment. There is none if everything passed and the comment
  names no failure. These sessions come after all reviews and count towards the
  same limits.
- **Limits.** A routine accepts 30 fires per hour and an account 100 over all
  its routines. When a limit is reached, the run ends normally and the next one
  finds the remaining PRs again. The same goes for `max_fires`.

| File                                | Purpose                                                  |
| ----------------------------------- | -------------------------------------------------------- |
| `scripts/llm-nightly-fire.py`       | Finds the PRs and fires the routine, runs locally        |
| `scripts/llm-nightly.conf.example`  | Its configuration                                        |
| `llm-review-prompts/llm-pr-review.md` | Prompt of the routine                                  |
| `llm-review-prompts/rules-c-projects.md` | Rules for C projects without rules of their own     |
| `scripts/llm-review-repos.list`     | Repositories checked out in every session                |
| `scripts/llm-review-repos.py`       | Clones and updates them and applies the kernel patches of OpenWrt, runs in the cloud environment |

The sessions load the last three from the `main` branch of this repository, so a
change to them takes effect with the next session after it is merged.

### Cloud environment

Every session works with the same set of repositories: all OpenWrt ones and the
external projects they use. Cloning them takes minutes, so the setup script of
the cloud environment does it once. Anthropic takes a snapshot of the disk
afterwards and starts the following sessions from it, for about two days. The
first step of every session then only fetches what is new.

1. Create an environment at https://claude.ai/code with this setup script:

   ```sh
   #!/bin/bash
   git clone -q --depth=1 https://github.com/openwrt/actions-shared-workflows /opt/llm-review/tools
   python3 /opt/llm-review/tools/scripts/llm-review-repos.py setup || true
   ```

2. Under *Network access* choose *Full*. Some repositories in
   `llm-review-repos.list` are not on GitHub, and a review may look up other
   upstream projects as well.

A snapshot is only taken if the setup script finishes within about five
minutes. `setup` therefore stops after four and leaves out what is not cloned
by then. Every session clones what is missing, so a repository which never makes
it into the snapshot costs time in each of them. The log of the setup script
names the ones left out.

To add a repository or change a version, edit `llm-review-repos.list`. Update
the versions of external projects when OpenWrt updates the package.

### Routine

Create one routine as described in *Per-repo routine creation*, with these
differences:

- **Prompt:** `llm-review-prompts/llm-pr-review.md`.
- **Repository:** attach every repository that should be reviewed. A session
  can only post to attached repositories.
- **Connectors:** remove all of them. The sessions use `gh api`, which acts as
  the GitHub account linked to the claude.ai account. This has to be
  `openwrt-ai`, the comments of any other account are not found again.
- **Environment:** the one from above.

A busy repository can get a routine, and with it an hourly limit, of its own.

### Cron job

1. Install the script, so that switching branches in the checkout does not
   affect the cron job, and the configuration:

   ```sh
   install -Dm755 scripts/llm-nightly-fire.py ~/.local/bin/llm-nightly-fire
   install -Dm600 scripts/llm-nightly.conf.example ~/.config/llm-nightly/config
   install -m600 /dev/null ~/.config/llm-nightly/routine-token
   ```

2. Put the routine token into `routine-token` and set `routine_id` in
   `config`. The file also selects the reviewed repositories (`repos`).

   The script first looks for `llm-nightly.conf` in its own directory and uses
   that instead if it exists, which is handy for running it from a checkout.
   `-c` selects any other file. The first line of the output names the one
   used.
3. Check with `llm-nightly-fire --dry-run`, then set `max_fires = 1` and review
   a single PR with `llm-nightly-fire openwrt/odhcpd`.
4. Run it every hour, either from cron:

   ```
   0 * * * * $HOME/.local/bin/llm-nightly-fire
   ```

   or from a systemd user timer:

   ```ini
   # ~/.config/systemd/user/llm-nightly.service
   [Service]
   Type=oneshot
   ExecStart=%h/.local/bin/llm-nightly-fire

   # ~/.config/systemd/user/llm-nightly.timer
   [Timer]
   OnCalendar=hourly
   Persistent=true

   [Install]
   WantedBy=timers.target
   ```

   ```sh
   systemctl --user enable --now llm-nightly.timer
   loginctl enable-linger   # also run while logged out
   ```

The output lists the session URL of every fire. The script exits non-zero if a
repository could not be checked or a fire failed for another reason than the
rate limit. It does not remember what it fired:

- A PR whose session is still running when the next run starts is fired again.
  A session checks for a review of the same commit before it posts, so this
  normally costs a session, not a duplicate review.
- A PR whose session fails is fired again by every run. If the same PR shows up
  every hour, look at its session.

When changing the format of the request, update the prompt in the routine first
and the installed script afterwards.

## Verifying

1. Open a small test PR. Within ~1 minute, the PR-review routine should fire
   and a review should appear.
2. Manually trigger the nightly: *Actions → LLM Review → Run workflow*.
   This dispatches via `workflow_dispatch`. Watch the live session via the
   URL printed in the routine UI.

## Operations

- **View routine runs.** https://claude.ai/code/routines → routine →
  *Past runs*. Each run opens as a full session with all tool calls visible.
- **Live monitoring.** The `/fire` API response includes a session URL.
  Open it in a browser to watch the run in real time.
- **Token rotation.** In the routine UI, click *Regenerate* on the API
  trigger. Copy the new token into the corresponding repo secret.
- **Pause reviews.** Either disable the workflow file in the consumer repo
  or revoke the trigger token in the routine UI.
- **Daily cap exhausted.** The reusable workflow's `curl` will fail with a
  non-2xx response and the workflow will report failure. The PR is silently
  unreviewed; the next nightly digest will pick it up.

## Troubleshooting

- **`curl` returns 401.** Token is wrong or revoked. Regenerate.
- **`curl` returns 404.** Routine ID is wrong, or the routine has been
  deleted. Check `LLM_ROUTINE_ID_*` variables.
- **Nightly job runs but no review appears.** Open the session URL from the
  routine's *Past runs* page. Common causes: PR has been merged/closed, or
  the routine prompt judged the PR up-to-date and exited.
- **Routine clones the wrong tree.** Only the consumer repo is cloned by the
  routine itself; everything else is `git clone` from inside the prompt and
  uses public HTTPS. Check that the `extra_repos` argument actually lists
  the repo you wanted.
