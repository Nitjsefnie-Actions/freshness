# freshness

A SHA-pinnable GitHub composite action that fails a pull request whose head
lacks a commit of the default branch that touches a file a required check
reads.

A ruleset that does not require branches to be up to date lets a pull request
merge on a green head whose checks ran against a default branch that has since
moved. A commit that lands there touching a file a required check reads is then
never applied to the pull request before it merges, and the merge publishes a
tree no green run ever saw. This action compares the two in the pull request's
own run, and its `publish` sub-action compares every open head again whenever
the default branch moves.

## Usage

Pin the action to a reviewed full commit SHA from this repository. The
`# vX.Y.Z` comment after the pin names the reviewed release carrying that
SHA; the version comment is documentation, never the pin itself: do not
substitute a mutable branch or tag.

```yaml
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: Nitjsefnie-Actions/freshness@cfe1aee93344dee8723eba151599543c10152aa9 # v1.5.0
```

Put the step in a job that is already a required check: a new job is a new
required context only once the ruleset names it, and a `paths:` filter on a
workflow with a required job stops that check reporting and blocks every pull
request instead.

## What it checks

The action reads the default branch's rules with the job's token and takes the
required status checks from them. It derives, from the head's own workflows,
every file those required jobs read: the jobs they `needs`, the local reusable
workflows they call, and the tracked scripts their steps run, followed through
imports and the files the scripts name; a workflow a script names by its path
has every job followed the same way. A name is looked up in the default
branch's tree too, so a file added there under a directory a required check
reads counts. It then fails when the default branch holds a commit touching
one of those files that the head does not contain. It passes on every other
event, and on a `push` to a head the default branch already holds.

Every required context must still be found in a workflow of the head, as a job
id or a display name, or the run refuses: a job renamed out of every workflow
would otherwise shrink the set in silence. The derivation reads text, so a file
a required check reads without a `run:` block or `with:` value naming it is
outside the set; the header of `scripts/ci/gate_base_freshness.py` lists each
such limit.

The action needs a checkout of the head (it fetches the default branch itself),
Bash and the GitHub CLI `gh` on the runner (GitHub-hosted runners provide
them), and a `python3` on `PATH`. Its Python uses only the standard library.
The rules read and the fetch, like every network call of the `publish` stage
below, are retried after a transient failure (DNS, a refused or reset
connection, a timeout, HTTP 429 or 5xx) up to three times, pausing 2, 4 and 8
seconds, until the retrying script has lost two minutes to failed attempts and
pauses (the root action's step runs two such scripts); any other failure, such
as another 4xx or a missing ref, is final at once.

| Input | Meaning |
| --- | --- |
| `github-token` | Optional token that reads the default branch's rules; defaults to the job's `github.token`. |
| `exclude-paths` | Optional newline-separated exact tracked paths the derived set leaves out, such as records a ratchet rewrites on the default branch and reads at the base revision; what an excluded path reaches stays in the set, and a path the head does not track fails the run. Defaults to none. |
| `bot-paths` | Optional newline-separated `<author email> <exact path>` entries, as below, added to the ratchets' record files. Defaults to none. |

### Exempting a bot's data commits

Both actions exempt the commits in which a ratchet updates its records, with
no setting: `41898282+github-actions[bot]@users.noreply.github.com` changes
nothing but `.github/ci-thresholds.json`, `.github/comment-share.json`,
`.github/size-baseline.json`, `.github/test-times.json` and
`pyright-baseline.json`, and the commit arrived as `bot-paths` demands below. A
commit that also changes another file, a gate path or not, still makes a head
stale unless `bot-paths` lists that file for the bot.

`bot-paths`, an input of both actions, adds to that list. It exempts a
default-branch commit with one parent whose git author email has entries when
every gate path it touches is listed for that email and GitHub's [repository
activity](https://docs.github.com/rest/repos/repos#list-repository-activities)
holds a `push` that moved the default branch from that parent to the commit.
A git author is free text, so the email only selects the commit; the activity
attests how it arrived. A pull request GitHub merges reaches the branch as a
`pr_merge` or `merge_queue_merge` activity, so none of its commits is exempt,
whatever author it names, and a hand edit of a listed path by anyone else
still makes a head stale; a pull request's head someone pushes straight to the
branch is a `push` like any other. The activity's actor is not compared, since a push
made with a deploy key or a workflow token is attributed to a user rather than
to the bot: anyone allowed to push straight to the default branch can earn the
exemption with the bot's email. A push carrying several commits is not
exempt, and only the newest 1000 pushes are searched, at up to 10 extra API
calls a run; a commit either way still makes a head stale. The activity is read
with the action's token and retried like the other reads; a read that still
fails counts the commit stale and says why.

```yaml
          bot-paths: |
            41898282+github-actions[bot]@users.noreply.github.com data/rates.json
```

## Publishing on every open head

The root action checks a head only in that pull request's own run, so a head
is never re-checked when the default branch moves. The `publish` sub-action
does that. It takes its gate set from its `gate-paths` input, not from the
required checks. On a `push` to the default branch it compares every open head
of the default branch. A fresh head is kept, and so is a head whose newest
`gate freshness` check is already red. Any other head has the newest completed
`pull_request_target` run of the calling workflow re-run. A head with no such
run, or whose run is past GitHub's 30-day re-run limit, gets the push run's
verdict written instead, as below, with a check run created when it has none
carrying `external-id`. On `pull_request_target` the stage computes the
event's head's verdict, and the job fails unless that verdict is green, so the
job's own `gate freshness` check carries it. A re-run applies the workflow as
the original event's default-branch commit defined it, so when that commit's
copy of the calling workflow differs from the default branch's now, the
verdict is red, titled as a gate-definition change. The stage writes the
verdict to the head's newest completed `gate freshness` check run that carries
its `external-id`, and renames any older such checks `superseded gate
freshness`. It keeps that check unchanged when it is stamped with a newer
default-branch commit, or when it is unstamped and red and the verdict is
green. On `pull_request_target` it creates a check run only when the head has
no `gate freshness` check at all. When git cannot order that check's stamp
against this run's default-branch commit, or a GitHub API read fails, it
writes nothing: the event run fails, and a push run skips that head, though
an unreadable open pull-request list fails it. A write that still fails after
its retries fails the job in either event; a check-run creation is retried
only after a re-read finds no check run it created. When the head moves
while the stage works, it writes nothing and the job passes. Every other event
or branch fails the job and publishes nothing. A head is stale when the
default branch holds a commit the head lacks that changes a `gate-paths` path.

Add this workflow as `.github/workflows/gate-freshness.yml`. It is pinned to
a reviewed release; fill in only `gate-paths`, with the consumer's entries.

```yaml
name: gate freshness
on:  # zizmor: ignore[dangerous-triggers] the publish stage checks out the default branch only and runs nothing from the pull request
  push:
    branches: [main, master]
  pull_request_target:
    branches: [main, master]
    types: [opened, synchronize, reopened, edited, ready_for_review]
permissions:
  actions: write
  checks: write
  contents: read
  pull-requests: read
concurrency:
  group: gate-freshness-${{ github.event.pull_request.number || github.sha }}
  cancel-in-progress: true
jobs:
  publish-freshness:
    name: gate freshness
    runs-on: ubuntu-latest
    timeout-minutes: 35
    permissions:
      actions: write
      checks: write
      contents: read
      pull-requests: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: Nitjsefnie-Actions/freshness/publish@cfe1aee93344dee8723eba151599543c10152aa9 # v1.5.0
        with:
          github-token: ${{ github.token }}
          gate-paths: |
            <the consumer's entries, one per line>
```

| Input | Meaning |
| --- | --- |
| `github-token` | Token that reads pull requests, check runs and runs, writes check runs and re-runs runs; defaults to `github.token`. |
| `gate-paths` | Required. One entry per line, each `<dir>/**` (every path under `<dir>/`) or an exact path. Any other `*`, `?` or `[` fails the step. An exact path must name a file on the default branch. |
| `external-id` | The `external_id` of the check runs the stage owns; defaults to `Nitjsefnie-Actions/freshness/publish`. |
| `call-budget` | Positive integer, default `1210`. The run fails, publishing nothing, when `11 + 9 × open heads` exceeds it; the estimate counts no retry. |
| `dry-run` | `true` computes and prints every verdict and writes, re-runs and summarises nothing; defaults to `false`. |
| `check-coverage` | `true` fails the step on every workflow token that names a tracked file or directory that neither `gate-paths` nor `coverage-exempt` covers; defaults to `false`. |
| `coverage-exempt` | Exact tokens the coverage check skips, one per line; text after `#` is a comment. |
| `bot-paths` | `<author email> <exact path>` entries, one per line, added to the ratchets' record files and judged as the root action judges them (above). |

### The `pull_request_target` trust boundary

`pull_request_target` runs the default branch's workflow with a token that can
write, so the stage takes nothing from the pull request that could run. The
checkout is the default branch at the event, with `persist-credentials:
false`. Nothing from a pull-request tree is checked out, imported, sourced or
executed. A head reaches the stage only as git objects that `git log` lists,
fetched anonymously; the two workflow copies it compares both come from
default-branch commits. The gate set and `bot-paths` come from the default
branch's `with:` block, and its exact entries are checked against the default branch, so a head
cannot shrink its own set. Event values reach the scripts only through the
event file and `env:`, and they are validated before they enter a URL or a git
argument. `checks: write` is used only to write `gate freshness` check runs:
on `pull_request_target`, and on a push to the default branch only for a head
that has no run to re-run or whose run is past the 30-day limit. `actions:
write` is granted only because a push to the default branch publishes by
re-running each stale head's own `pull_request_target` run, which needs it.
That run then writes the check under the same boundary.

## Development and community

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, the exact checks and commit
attribution. Use the shipped issue and PR templates. Participation follows the
[Code of Conduct](CODE_OF_CONDUCT.md). Report vulnerabilities privately as
described in [SECURITY.md](SECURITY.md). Licensed under [MITNC-1.1](LICENSE) (MIT + No Capture). It gives the MIT permissions to everyone except the AI labs its section 2 excludes, and is source-available, not OSI open source. Versions published under MIT stay under [MIT](LICENSES/MIT.txt).
