# gh-widgets

Self-hosted alternative to `github-readme-stats` and friends. Renders seven
profile SVGs and repository star-history SVGs on a cron — no JavaScript,
no third-party service, no flakiness.

<picture><source media="(max-width: 600px)" srcset="https://nitjsefni.eu/widgets/stats-narrow.svg"><img src="https://nitjsefni.eu/widgets/stats.svg" width="720" alt="GitHub stats: followers, public repositories, stars and forks received, and contributions in the last year." /></picture><br/>
<picture><source media="(max-width: 600px)" srcset="https://nitjsefni.eu/widgets/streak-narrow.svg"><img src="https://nitjsefni.eu/widgets/streak.svg" width="720" alt="Contribution streak: current streak, longest streak and total contributions in the last year." /></picture><br/>
<picture><source media="(max-width: 600px)" srcset="https://nitjsefni.eu/widgets/languages-narrow.svg"><img src="https://nitjsefni.eu/widgets/languages.svg" width="720" alt="Top languages by share of code bytes." /></picture><br/>
<picture><source media="(max-width: 600px)" srcset="https://nitjsefni.eu/widgets/external-narrow.svg"><img src="https://nitjsefni.eu/widgets/external.svg" width="720" alt="External contributions: pull requests opened and merged, and issues opened and accepted by maintainers, in other people's repositories." /></picture><br/>
<picture><source media="(max-width: 600px)" srcset="https://nitjsefni.eu/widgets/impact-narrow.svg"><img src="https://nitjsefni.eu/widgets/impact.svg" width="720" alt="External impact: the repositories with the highest scores for merged pull requests, completed issues and live code." /></picture><br/>
<picture><source media="(max-width: 600px)" srcset="https://nitjsefni.eu/widgets/responsiveness-narrow.svg"><img src="https://nitjsefni.eu/widgets/responsiveness.svg" width="720" alt="External responsiveness: repositories ranked by how many pull requests they took and how long those waited." /></picture><br/>
<picture><source media="(max-width: 600px)" srcset="https://nitjsefni.eu/widgets/popularity-narrow.svg"><img src="https://nitjsefni.eu/widgets/popularity.svg" width="720" alt="Repository popularity: top five owned repositories, scored relative to the leader on a 0–10 scale." /></picture><br/>
<picture><source media="(max-width: 600px)" srcset="https://nitjsefni.eu/widgets/stars-nitjsefnie-overflow-narrow.svg"><img src="https://nitjsefni.eu/widgets/stars-nitjsefnie-overflow.svg" width="720" alt="Star history of Nitjsefnie/Overflow." /></picture><br/>

## Why

The popular widget services (vercel-hosted readme-stats, heroku streak
counters, etc.) routinely break — Vercel rate-limits them, the Heroku ones
sleep, GitHub camo caches the broken state, your README looks half-empty.

Render the SVGs yourself instead:

- **Static output.** A cron job (or systemd timer) writes `stats.svg`,
  `streak.svg`, `languages.svg` to a directory. Your web server serves them
  as plain files. No request-time API calls, no runtime dependencies.
- **Fails gracefully.** If a refresh fails (API rate limit, network), the
  previous SVGs keep serving. They can't 404 unless you delete them.
- **No JS, no fonts loaded by the SVG.** Uses `JetBrains Mono, monospace`
  with system fallback so embedding into a GitHub README looks right
  without pulling Google Fonts.
- **Pure Python stdlib.** `urllib` + `json` + `argparse`. CI tests
  Python 3.14 and 3.15; that does not establish compatibility with untested
  future releases. No `pip install` needed.

## Install

You need git and Python: CI tests 3.14 and 3.15, and the installed renderers
also start on Debian 13's Python 3.13.

```sh
git clone https://github.com/Nitjsefnie/gh-widgets.git
cd gh-widgets
sudo ./install.sh              # -> /usr/local/bin, or pass a directory

# token: a classic PAT with public_repo and read:org; read:user is NOT required.
# popularity.svg needs read:org to list the organizations you administer, and
# push access to every repository it ranks, for the traffic figures.
# Save it to a file with mode 600.
echo "ghp_xxx..." | sudo tee /etc/gh-widget.token
sudo chmod 600 /etc/gh-widget.token

# customise both service units alike (username, output dir, theme)
sudo cp examples/gh-widgets.service        examples/gh-widgets.timer        /etc/systemd/system/
sudo cp examples/gh-widgets-resync.service examples/gh-widgets-resync.timer /etc/systemd/system/
# set GH_WIDGETS_GH_USER, GH_WIDGETS_OUT_DIR
sudoedit /etc/systemd/system/gh-widgets.service /etc/systemd/system/gh-widgets-resync.service

sudo systemctl daemon-reload
sudo systemctl enable --now gh-widgets.timer gh-widgets-resync.timer

# verify: the seven SVGs of the Embedding section, each with its -narrow.svg
sudo systemctl start gh-widgets.service
ls -la /var/www/example.com/widgets/
```

The first run takes longest, because `render-impact.py` clones the external
repositories you contributed to. Without a network `render.py` prints nothing
for about 90 seconds, while it retries, and then one error line.

The hourly timer reads what changed since the last run; the weekly one reads
everything again, which corrects what an hourly run cannot see (see
[Caching](#caching)).

Then add the nginx snippet from `examples/nginx.conf` (CORS + cache-control).
Star-history cards need a repository list and a service line of their own; see
[Repository star history](#repository-star-history-srcrender-starspy).

The units in `units/`, which `install.sh --units` installs, are this
repository's own deployment, with its account, paths and interpreter. Use the
ones in `examples/`.

### Update and remove

To update, pull and install again:

```sh
git pull --ff-only
sudo ./install.sh
```

The units and the token stay as they are, so an older install lacks what
`examples/` has gained since. Add to your `gh-widgets.service` every `ExecStart`
line of `examples/gh-widgets.service` that it does not have, in the order given
there, or cards stay unrendered; then run `sudo systemctl daemon-reload`. Without
`gh-widgets-resync.timer`, add its two units as in Install.

To remove everything the steps above created, except the rendered SVGs:

```sh
sudo systemctl disable --now gh-widgets.timer gh-widgets-resync.timer
sudo rm /etc/systemd/system/gh-widgets.service /etc/systemd/system/gh-widgets.timer \
  /etc/systemd/system/gh-widgets-resync.service /etc/systemd/system/gh-widgets-resync.timer
sudo systemctl daemon-reload
(cd /usr/local/bin && sudo rm run-gh-widgets.sh render-gh-widgets.py \
  render-impact.py render-responsiveness.py render-stars.py render-popularity.py \
  impact_loc.py impact_clone.py impact_pins.py ghwidgets_common.py \
  ghwidgets_cache.py ghwidgets_journal.py ghwidgets_cards.py ghwidgets_share.py \
  ghwidgets_data.py)
sudo rm -r /var/lib/gh-widgets    # the caches
sudo rm /etc/gh-widget.token
```

### Why `install.sh` rather than `cp`

`install.sh` stages a fifteen-file deployment set: `scripts/run-gh-widgets.sh`, the five
renderer entry points, `src/render-impact.py`'s `src/impact_loc.py` sibling and its
`src/impact_clone.py` and `src/impact_pins.py` dependencies, their shared
`src/ghwidgets_common.py` runtime dependency and its `src/ghwidgets_cache.py`,
`src/ghwidgets_journal.py`, `src/ghwidgets_cards.py` and `src/ghwidgets_share.py`
siblings, and the separately installed `ghwidgets_data.py` public API for pinned consumers.
The renderers assert `src/ghwidgets_common.py`'s `COMMON_VERSION` on startup;
they do not import `ghwidgets_data.py`. The installer moves the complete set
into place and starts every entry point to prove the renderer deployment is
coherent. A hand-rolled copy that omits a shared module can leave a
renderer refusing to run, deliberately preventing rendering from a stale
shared module.

Note the rename: `src/render.py` installs as `render-gh-widgets.py` (the name the
units use). The scripts find their sibling modules relative to their own path,
so the rename is safe.

## Who counts as "you"

The external-contribution and impact cards need to know which repos are
*yours* and which lines are *yours*. Both are **derived from the token's own
account** — `login`, `databaseId`, and the orgs it administers — so taking
over an organisation needs no config change; an org where the account is only
a member is not yours, so work in its repos counts as external. Ownership of a
line is decided by exact match against the account's GitHub noreply addresses,
not by pattern-matching a name.

The two identity overrides are **additive** — neither can remove something
the API reported. `GH_WIDGETS_GH_EXTRA_ORGS` separately adds public organization repos to
the stats card. Its stars received leave out the account's own stars on the repos it counts.

| Variable | Use it for |
|---|---|
| `GH_WIDGETS_GH_EXTRA_INSIDERS` | Owners to treat as yours that the API will not report — e.g. an org whose membership is private. Comma-separated. |
| `GH_WIDGETS_GH_EXTRA_EMAILS` | Commit-author addresses that are yours but are not a GitHub noreply address — e.g. the address you use on a workstation. Comma-separated. |
| `GH_WIDGETS_GH_EXTRA_ORGS` | Organization logins whose public, non-fork repos add to the stats card's repo, stars, and forks totals. Comma-separated; empty by default; the units in `units/` fill it at each run with every org the token's account administers (`gh api user/memberships/orgs`, role `admin`, state `active`); private repos are filtered out. |

## Tuning the impact score (`src/render-impact.py`)

Each table ranks repos by `WilsonLowerBound(mine/total, z) * mine**gamma`. The
defaults are the validated values; override only if you know why.

Pull-request and issue scores also carry a bounded per-contribution freshness
weight. A merged PR or completed issue starts aging immediately: its weight is
`0.05 + 0.95 * 2**(-age_days / 7)`, so credit halves within a week and settles
at a twentieth rather than reaching zero. A repo's freshness is the
mean of its contributions' weights; one new contribution therefore cannot
refresh the whole history. PR age starts at merge, issue age at completion,
and live code does not decay because surviving lines already describe current
impact.

Display scores are renormalised so the strongest row in each section reads
10.0, anchored on **every** scored repo rather than the rendered five — a repo
falling out of the top five therefore cannot rescale the rows that remain.
Decay shows up in the ranking and in the gaps between rows, not in the leader's
own number.

Each section renders five rows by default. `-n N` (`--top N`) renders `N`
instead — the ranking, the scores, and the ten-point anchor are unchanged, so
widening the card only reveals rows that were already there. The card grows
taller to fit them. `N` must be a whole number of at least 1.

| Variable | Default | Effect |
|---|---|---|
| `GH_WIDGETS_IMPACT_Z` | `2.58` | Confidence level of the lower bound. Higher = more sceptical of small samples. |
| `GH_WIDGETS_IMPACT_PR_GAMMA` | `1.0` | How much raw PR volume counts against share. |
| `GH_WIDGETS_IMPACT_COUNT_BOT_PRS` | `0` | Exclude merged PRs whose author is a GraphQL `Bot` from PR totals, shares and scores. Set `1` to include them; unset, empty or `0` excludes them. Other values abort. Cached fallback uses the same setting. |
| `GH_WIDGETS_IMPACT_ISSUE_GAMMA` | `1.75` | Same, for issues. |
| `GH_WIDGETS_IMPACT_LOC_GAMMA` | `0.5` | Same, for surviving lines. |

An unparseable value aborts the run rather than silently reverting to the
default — a mis-typed knob that quietly renders wrong numbers is worse than a
failed run.

### Kept clones (`GH_WIDGETS_IMPACT_CLONE_DIR`)

The live-code count blames each external repository whose default-branch head
moved, in a bare clone with full history and no working tree. Its
`.gitattributes` and `.mailmap` are read from the counted commit, as a checkout
would read them, so the renderer needs git 2.41 or newer.

Unset or empty, each clone is scratch and removed after counting. Set to a
directory, it keeps one bare copy per repository there and brings it up to date
with a fetch of the default branch, so a repository that moved by a few commits
transfers those commits. A copy that is missing, does not resolve its branch,
fails to fetch, was not fast-forwarded (a force-push, a renamed or changed
default branch, a deleted repository) or cannot reach the wanted head is
replaced in the same run by a fresh clone, and a failed replacement keeps the
old count like any failed clone. `--resync` clones every counted repository
afresh and replaces its copy. A copy another run is using is left alone: that
run clones the repository to scratch instead. After each pass the directory is
held to `GH_WIDGETS_IMPACT_CLONE_BUDGET_MB` (default `4096`), evicting copies
of repositories no longer counted first and then the least recently used. The
copies run no automatic gc or maintenance, so no git process outlives a run,
and keep fetched objects in packs. A copy whose count fails is cloned afresh
once in the same run. Under `targeted` (the default) and `both`, a count fails
on any unreadable object, because git's untranslated `error:` and `fatal:`
lines fail it; git-fame's own blame (`fame`) swallows those errors, so `fame`
alone can still undercount a damaged copy.
Both units in `units/` use `/var/lib/gh-widgets/clones`.

## Tuning the responsiveness score (`src/render-responsiveness.py`)

The board ranks repos by `n**gamma * 1/(1 + t/half_life)`, where `n` is your
PRs in the repo that are merged or **still open**, and `t` is the
**trimmed-mean** hours they waited (mean of the p10..p90 range, inclusive;
plain mean for fewer than 4 PRs). A merged PR's wait ends at the merge; an
open one is counted at its age right now, so it grows on every render until
somebody acts on it. Without that, a repo that never answers would have no
slow merges to average and would outrank one that answers late. A PR closed
without merging is excluded: it was answered, with a no.

| Variable | Default | Effect |
|---|---|---|
| `GH_WIDGETS_RESP_GAMMA` | `0.5` | How much raw PR volume counts against turnaround. |
| `GH_WIDGETS_RESP_HALF_LIFE_H` | `24.0` | Turnaround at which the speed factor is 0.5 (0.25 at three times it). |
| `GH_WIDGETS_RESP_MIN_PRS` | `3` | PRs (merged or open) a repo needs before it is ranked at all. |

Same contract as the impact knobs: an unparseable value aborts the run.

## Score growth (`render-impact.py --score-growers`)

```sh
render-impact.py --score-growers --cache-file /var/lib/gh-widgets/impact-cache.json
```

ranks repos by how their four card scores moved over the last week: PR, issue,
live code and responsiveness, each on its card's 0-10 scale anchored on the
whole table and computed at the fetch time of the record it comes from. It
reads only the live impact cache and its daily copies (see Caching), needs no
user or token and makes no request, and writes nothing. A repo's `raw` is the
sum of its four changes, a score it lacks on one side counting 0; `raw` is then
min-max scaled over every repo on either side, the lowest to 0 and the highest
to 10, and rows are ranked on that. All four scores are relative to their
table's leader, so a repo's change also moves when the leader's does.
Responsiveness counts only the repos in the cache's totals, the public set the
impact run checked, in place of the card's own live visibility check.

The baseline is the newest copy fetched at least 7 days before the live cache;
until one exists it is the oldest copy, and the first line says how many days
apart the two are. A copy that cannot be read or scored is skipped with a
warning. With no copy yet, or no spread between repos, it prints that and
exits 0. Scripts that import `render-impact.py` get the same rows from
`score_growers(cache_file)`: `repo, scaled, raw, pr, issue, loc,
responsiveness, new, baseline_days`, ranked by `scaled`, empty when there is no
ranking.

## Usage (manual run)

```sh
export GH_WIDGETS_GH_USER=octocat GH_TOKEN=ghp_xxx GH_WIDGETS_OUT_DIR=./widgets GH_WIDGETS_THEME=catppuccin
GH_WIDGETS_CACHE_FILE=./cache.json ./src/render.py
./src/render-impact.py --cache-file ./impact-cache.json
./src/render-responsiveness.py --cache-file ./impact-cache.json
./src/render-popularity.py
```

The caches are named because their default place, `/var/lib/gh-widgets`, is
writable only for root. The profile cache and the impact cache are two files;
`render-responsiveness.py` reads the one that `render-impact.py` writes.

To see cards without a token, render the offline fixture that the benchmark
uses. It writes six of them in both widths (all but `popularity.svg`) for an invented account
under `/tmp/ghw-demo/work/outputs/head-1/`:

```sh
mkdir /tmp/ghw-demo
python3 scripts/bench/fixture_setup.py --root /tmp/ghw-demo/fixture
GH_WIDGETS_GH_BENCH_FIXTURE_ROOT=/tmp/ghw-demo/fixture python3 scripts/bench/e2e_bench.py \
  --side head --repo-root . --round 1 --work-root /tmp/ghw-demo/work --junit-file /tmp/ghw-demo/junit.xml
```

## Public snapshots

`ghwidgets_data.py` is the supported importable boundary for consumers such as
ghpulse. Its public snapshot is an acquisition/interchange contract, not an
input format for the renderer-private profile, impact, or responsiveness data.

`SCHEMA_VERSION` is currently `1`. `fetch_authored_snapshot(token, login)`
acquires the complete authored issue and pull-request history, following every
page until GitHub reports the final page. Pagination cursor failures and an
explicit safety limit fail loudly instead of returning a plausible partial
snapshot. Its exact v1 top-level shape is:

```json
{
  "schema_version": 1,
  "generated_at": "2026-01-05T00:00:00Z",
  "account": {"login": "account-login"},
  "repositories": [],
  "issues": [],
  "pull_requests": []
}
```

There are no membership, `insiders`, token, credential, or other unlisted
fields. Repository records have exactly `id`, `nameWithOwner`, `url`,
`isPrivate`, and `owner`; `owner` has exactly `login`, and `isPrivate` is
always `false`. Issue records have exactly
`node_id`, `repository_id`, `repository`, `owner`, `repository_url`,
`is_private`, `number`, `url`, `created_at`, `updated_at`, `closed_at`,
`state`, and `state_reason`; pull-request records have exactly the same fields
except `state_reason`, plus exactly `merged_at` and `merged`. The PR source
does not produce an issue `state_reason`, so adding that field to a PR is
rejected. Strings are non-empty, numbers are positive integers, booleans are
actual booleans, nullable outcome timestamps are RFC 3339 strings or `null`,
and every item references a repository in the same snapshot. States and final
outcomes must be internally consistent. The allowed issue state matrix is —
every `state_reason` is `null` or a non-empty, non-blank string of at most
`MAX_STATE_REASON_LENGTH` characters, and each row adds the rules its state
imposes:

| record | `state` | `closed_at` | `state_reason` |
|---|---|---|---|
| issue | `OPEN` | `null` | `null`, `REOPENED`, or any reason string other than `COMPLETED` or `NOT_PLANNED` |
| issue | `CLOSED` | RFC 3339 | any reason string that is not `null` or `REOPENED` |

`state` and `closed_at` are exact; `state_reason` is bounded, not enumerated.
An `OPEN` issue may not carry `COMPLETED` or `NOT_PLANNED`, and a `CLOSED`
issue needs a `closed_at` plus a reason that is neither `null` nor `REOPENED`.
Every other reason string is accepted and preserved verbatim — GitHub's
`IssueStateReason` is upstream-controlled and returns values this contract
never named (`DUPLICATE`, for one), so unknown reasons cross the boundary by
design and a consumer can reconcile them.

The complete allowed pull-request state matrix is:

| record | `state` | `merged` | `closed_at` | `merged_at` |
|---|---|---|---|---|
| pull request | `OPEN` | `false` | `null` | `null` |
| pull request | `CLOSED` | `false` | RFC 3339 | `null` |
| pull request | `MERGED` | `true` | RFC 3339 | RFC 3339 |

Those are all valid pull-request combinations. In particular, an open item
cannot have a close timestamp, a closed issue requires a reason that is neither
`null` nor `REOPENED` (and accepts any other reason string), PRs do not have a
`state_reason` field, a PR in `MERGED` state must have both outcome timestamps,
and an `OPEN` or `CLOSED` PR must be unmerged with `merged_at: null`.

The supported public functions are `normalise_issue`,
`normalise_pull_request`, `fetch_authored_snapshot`, `load_snapshot`, and
`write_snapshot` (plus `SCHEMA_VERSION`). Arbitrary snapshot construction is
internal (`_build_snapshot`) and is not a consumer API. The producer publishes
public external data only: private repositories are removed, the account and
explicitly public organizations it administers are excluded transiently during
acquisition, and credentials are never serialized. Membership relationships
are not part of the interchange contract. Environment-based insider and email
additions are not read by the public producer.

`load_snapshot()` and `write_snapshot()` perform the same exact nested
validation. Invalid data raises the stable `SnapshotValidationError` (with
unsupported versions reported as its `SnapshotVersionError` subclass) before
`write_snapshot()` invokes the locked, atomic strict writer. Lock or filesystem
failures raise separately instead of silently losing a snapshot. Consumers that
embed or submodule gh-widgets must pin the exact gh-widgets commit defining
this contract and upgrade it deliberately with compatibility tests; an
unpinned moving branch is not a supported interface.

The renderer CLIs and their SVG output remain unchanged and independently
runnable; they do not consume public snapshots. `cache.json` and
`impact-cache.json` remain separate private implementation caches and are not
the public integration API.

## Caching

GitHub rejects a full-year contribution-calendar query with
`RESOURCE_LIMITS_EXCEEDED` once an account's history is large enough, so the
renderer caches the data that cannot change and refetches only what can.

- `GH_WIDGETS_CACHE_FILE` — cache location, default `/var/lib/gh-widgets/cache.json`.
  Missing, unreadable, corrupt, or schema-mismatched caches are not errors: the
  run falls back to a full fetch. A cache that cannot be written is one: the run
  stops and writes no card.
- `GH_WIDGETS_REST_CACHE` — REST conditional-GET store (per-URL ETag, body and
  `Link` header) for the popularity renderer's reads of public listings,
  default `/var/lib/gh-widgets/rest-cache.json` under the units. An unchanged
  resource is re-requested with `If-None-Match` and answered from the store on
  a `304 Not Modified`, which GitHub does not charge against the primary rate
  limit; each run prints `rest-cache: requests=N not-modified=M`. Each save
  rewrites the file with just the URLs that run used, so idle URLs drop out.
  Missing or corrupt stores degrade to a full fetch; unset, the renderer
  fetches everything.
- Each successful `render-impact.py` save keeps the first impact cache of the
  UTC day in `impact-cache-history/<date>.json` beside it (directory `0700`,
  files `0600`), and keeps the nine newest copies dated up to today: the week
  plus a baseline at least 7 days old, even across missed days. A copy dated
  after today, left by a clock that ran ahead, is neither counted nor pruned,
  and a temp file from a killed copy goes at the next save. A copy that cannot
  be written warns and leaves the render and the cache alone. `--score-growers`
  reads them.
- `cache.json` and `impact-cache.json` are private renderer implementation
  details. Do not use either cache as an interchange format for another
  process; use the versioned `ghwidgets_data` API instead.
- Settled calendar days and `MERGED` pull requests are cached. Open and closed
  PRs, and the calendar from the last cached day on, at least the trailing
  7 days, are refetched every run — closed items can be reopened, so they are
  never treated as final.
- Issues are cached too, and a run reads only those updated since the newest
  cached one, with an hour of overlap. A deleted or transferred issue stays
  counted until the next `--resync`, and a repository made public or moved to
  another owner is judged by its old state until then or until one of its issues
  is updated. Once one is, every cached issue and PR of a renamed repository
  takes its new name.
- A cold cache backfills the year in 12 monthly windows rather than one
  full-year request, so the first run cannot trip the node limit.
- If a fetch fails and a cache exists, the widgets render from cache and the
  card shows the cache timestamp, so staleness is visible rather than silent.
- `--resync` discards the cache and rebuilds it. `gh-widgets-resync.timer` runs it
  weekly, so nothing depends indefinitely on `MERGED` being one-way, on an issue
  that is gone or on a calendar day the cache is missing.

## Themes

Four built-in palettes. Pick one in `GH_WIDGETS_THEME=` or via `--theme`:

- `tokyonight` (default)
- `catppuccin`
- `gruvbox`
- `github-dark`

Adding a new theme is ~12 lines — just add a dict to `THEMES` in `src/ghwidgets_common.py`.

## Embedding

```html
<img src="https://your-domain/widgets/stats.svg"     width="720" alt="GitHub stats" />
<img src="https://your-domain/widgets/streak.svg"    width="720" alt="Contribution streak" />
<img src="https://your-domain/widgets/languages.svg" width="720" alt="Top languages" />
<img src="https://your-domain/widgets/external.svg"  width="720" alt="External contributions" />
<img src="https://your-domain/widgets/impact.svg"    width="720" alt="External impact" />
<img src="https://your-domain/widgets/responsiveness.svg" width="720" alt="External responsiveness" />
<img src="https://your-domain/widgets/popularity.svg" width="720" alt="Repository popularity" />
```

Each card is also written 340 units wide as `<name>-narrow.svg`, with no text
under 12 units. A phone shows a README image about 330 px wide, where the
smallest text of the wide cards is 6 to 9 px high and that of the narrow ones
11.6 px. Offer it to narrow screens with a `<picture>`:

```html
<picture>
  <source media="(max-width: 600px)" srcset="https://your-domain/widgets/impact-narrow.svg">
  <img src="https://your-domain/widgets/impact.svg" width="720" alt="External impact">
</picture>
```

Put one card in a row: two beside each other halve the text again.

Works in GitHub READMEs (it goes through GitHub's camo proxy — note camo
caches images for ~10 minutes, so README updates lag by that much).
## Repository star history (`src/render-stars.py`)

The cumulative step line plots dates from the first star to render time and
shows the current total. It uses the shared card, fonts, and four theme
palettes; the existing palettes are all dark themes.

```sh
GH_WIDGETS_GH_STAR_REPOS=Nitjsefnie/Overflow GH_WIDGETS_GH_TOKEN_FILE=/etc/gh-widget.token \
  GH_WIDGETS_OUT_DIR=./widgets ./src/render-stars.py
./src/render-stars.py --repos owner/one,owner/two --token-file /path/to/token \
  --out-dir ./widgets --cache-file ./stars-cache.json --theme catppuccin
```

`--repos` overrides the comma-separated `GH_WIDGETS_GH_STAR_REPOS` list. Names are
deduplicated case-insensitively, and each repository writes a lowercase
`stars-<owner>-<repo>.svg` (for Overflow, `stars-nitjsefnie-overflow.svg`)
and its `-narrow.svg`.
A list whose names would produce the same filename is rejected.
GitHub's canonical `nameWithOwner` casing is used for the card's subtitle,
title, and description and retained in the cache. Older cache entries without
it use the first configured spelling of the repository name.
Only public repositories are published. `GH_WIDGETS_OUT_DIR`, `GH_WIDGETS_THEME`, `GH_TOKEN`, and `GH_WIDGETS_GH_TOKEN_FILE`
and their CLI flags behave like the other renderers.

GitHub supplies timestamps for **current stargazers only**: users who
un-starred are absent, so this reconstructs surviving stars rather than a
complete historical total. GitHub caps the list at **40,000**. Above that
limit, the graph shows the first 40,000 returned stars and discloses the cap;
the headline still shows the repository's current total. Neither limitation
is worked around.

Every run fetches the complete available list through the shared GraphQL
retry helper, so un-stars are reflected on the next refresh. The separate
cache defaults to `/var/lib/gh-widgets/stars-cache.json`, configurable with
`GH_WIDGETS_STARS_CACHE_FILE` or `--cache-file`; it ignores the profile's `GH_WIDGETS_CACHE_FILE`.
Updates use the shared locked, atomic cache writer. A failed fetch uses a
valid cached history with a visible fetch timestamp; without one it fails
and leaves the previous SVG intact. An explicitly missing or private repo
fails even if a formerly public history is cached. No credentials or
stargazer identities are cached.

Both services in `units/` configure `GH_WIDGETS_GH_STAR_REPOS=Nitjsefnie/Overflow` and run
the stars renderer after the other renderers, with its cache passed explicitly.
It has no `--resync`: every run already refetches the current list.
After deployment, embed Overflow's widget with:

```html
<img src="https://nitjsefni.eu/widgets/stars-nitjsefnie-overflow.svg" width="720" alt="Overflow star history" />
```

## Repository popularity (`src/render-popularity.py`)

`popularity.svg` ranks your public, non-fork, non-archived repositories and
those owned by every organization the token's `GET /user/memberships/orgs`
lists with role `admin` and state `active`. It uses the shared card, fonts, accessibility and four themes.

```sh
GH_WIDGETS_GH_TOKEN_FILE=/etc/gh-widget.token GH_WIDGETS_OUT_DIR=./widgets ./src/render-popularity.py
./src/render-popularity.py --token-file /path/to/token --out-dir ./widgets --theme catppuccin
```

The score is `stars × 50 + forks × 40 + outsider commits × 5 + unique cloners × 2 + unique visitors`.
Cloners and visitors are the **14-day uniques** from GitHub's traffic API,
not the raw checkout or view counts. Traffic requires push access to every
eligible repository; an unreadable endpoint (including HTTP 403) fails the
whole run with the repository named, leaving the previous SVG intact.

Outsider commits are counted from a fresh bare, commits-only
(`--filter=tree:0`), single-branch clone of each repository's **default
branch**, removed after the count; it writes no working tree and fetches no
trees or file contents. An author is
excluded when their lowercased email exactly matches one of your GitHub
noreply addresses (with or without your numeric account id), an additive
`GH_WIDGETS_GH_EXTRA_EMAILS` address, the public/profile email returned by `GET /user`,
or any of `noreply@anthropic.com`,
`noreply@openai.com`, `noreply@z.ai`, `noreply@openrouter.ai`, and
`noreply@github.com`. Authors are also excluded when `[bot]` appears in
their name or email (case-insensitive), or their name exactly matches the
token account's name or login. All remaining commits count, including authors
whose email is not linked to a GitHub account. Clone or log failures abort.
Private owner addresses unavailable to the token can be added with
`GH_WIDGETS_GH_EXTRA_EMAILS`; fetched addresses and noreply identities remain excluded.
Empty repositories contribute zero outsider commits; missing branches in
nonempty repositories and corrupt histories remain errors.

Only the top five repositories appear, sorted by descending score and then
case-insensitive owner/repository name (canonical casing breaks remaining
ties). Scores display as `raw × 10 / top raw` to three significant digits: the leader
is 10.0, tied leaders share 10.0, and an all-zero population shows 0.00.
Raw scores are never displayed. Beside the score, each row shows the
repository's stars, unique visitors (`views`), unique cloners and forks.

Every run fetches all API data and clones anew; there is no cache or
`--resync`. `GH_WIDGETS_OUT_DIR`, `GH_WIDGETS_THEME`, `GH_TOKEN`, `GH_WIDGETS_GH_TOKEN_FILE` and their CLI
flags work like the star-history renderer. Both services in `units/` run it
after responsiveness. After deployment, embed it with:

```html
<img src="https://nitjsefni.eu/widgets/popularity.svg" width="720" alt="Repository popularity" />
```

## The `external` widget

`external.svg` answers "what have I done in *other people's* repos" — the
number profile stats usually bury, since a repo you own and a repo you
contributed to both just count as "a repo". It has two parallel rows,
**pull requests** and **issues**, each with three figures.

Pull requests:

- **opened** — PRs you authored in repos owned by neither you nor any org you
  administer.
- **merged** — how many of those were merged. Merged is what the API actually
  records, so that's what it says.
- **repos** — how many distinct external repos you reached.

Issues (the same external predicate — repos owned by neither you nor an org
you administer, private repos excluded):

- **opened** — issues you filed in those external repos.
- **maintainer-accepted** — how many the maintainer closed as completed
  (state `CLOSED` + stateReason `COMPLETED`; `NOT_PLANNED` closures don't
  count). It's the issue analog of a merged PR — and the wording is
  deliberate: *you* opened the report, the *maintainer* accepted it, so it
  doesn't claim you did the fixing.
- **repos** — how many distinct external repos those issues touched.

Issues come from the GraphQL `user.issues` connection, which returns issues
only, so pull requests are never double-counted. The footer pairs the two
rows' success rates: PR merge rate and the maintainer-accepted rate.

The orgs you administer are read from the API and excluded automatically, so it
keeps working when you take one over or hand it on; an org where you are only a
member counts as external. Private repos, and repos that have since been deleted
or made private, are left out — nobody looking at the SVG could verify them.

It pages through your open and closed PRs (100 per request), so a run costs a
few extra API calls. A non-issue on an hourly timer; worth knowing if you run
it every minute.

## The `responsiveness` widget

`responsiveness.svg` answers the other half of the external question: not just
how much lands in other people's repos, but **how long it takes to land**. One
row per repo, ranked by volume × speed — `n` merged or still open PRs with
diminishing returns, damped by the **trimmed-mean** hours from PR creation to
merge, or to now for an open one.

Trimmed mean, not plain mean, on purpose. A plain mean ranks a repo by its
single worst outlier — one PR parked over a holiday — rather than by what a
contributor should actually expect. The p10..p90 trim keeps the body of typical
PRs while dropping the holiday-weekend tail. Repos with fewer than 4 such PRs
fall back to the plain mean so the trim cannot collapse to a single value or an
empty set.

A repo needs `GH_WIDGETS_RESP_MIN_PRS` merged or open PRs (default 3) to be ranked: a
summary over one or two samples is not an estimate of anything. The card does
not mention what it leaves out: each run **prints to its log** the repo and PR
counts below that floor, and how many of the ranked repos the card shows.

It needs a token for standalone PR acquisition; in the units it reuses the
profile renderer's same-run acquisition share. Both units invoke
`scripts/run-gh-widgets.sh`: lookup → profile → impact → responsiveness → stars
is serial, while popularity runs independently alongside it. The runner
waits for all branches and fails the unit if any step fails, skipping its
dependents. Stars uses GraphQL too, so serializing it keeps the unit's
in-flight GraphQL requests within the per-process cap of two.
The hourly timer uses normal mode; the weekly resync uses
`--resync` on `render-gh-widgets.py` and `render-impact.py`
only — `render-responsiveness.py` takes none, since re-running it after the
impact resync is its resync — and the order is load-bearing:
`src/render-impact.py` refreshes the shared cache `src/render-responsiveness.py`
then reads.
It shares that script's cache,
because that is where the account's authored PRs already live: it **merges**
its half in and leaves every other section alone, above all `ourloc`, the
git-blame result `src/render-impact.py` produces. Both writers take a lock
around the file and write it via a temp file plus `os.replace`, so the two can
overlap without either observing or leaving a half-written cache. A failed
fetch renders from the cache and says so, exactly like the other two.

Merged PRs recorded in a cache without timestamps stay frozen there, so their
timestamps only arrive on a `render-impact.py --resync` (the weekly timer does
one). Until then the card counts what it can and the run's log says how many PRs
it had to leave out — run the resync once after installing if you don't want to wait.

## Caveats

- The streak counter walks newest→oldest contribution days and skips a single
  leading zero (today might not be logged yet, or your timezone is ahead of
  UTC). A **second** zero is a real gap and ends the streak. It does **not**
  try to be cleverer than that.
- Token only needs read access. If you accidentally grant `repo` write
  scope, that's on you.

## Tests

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements/test.txt
PATH="$PWD/.venv/bin:$PATH" python3 -m unittest discover -v
```

Stdlib `unittest`, no network — the streak and external-contribution maths run
against hand-built calendars. The workflow tests need PyYAML, which
`requirements/test.txt` pins, and `jq` from your system's packages.

## Auditing the blame method

`GH_WIDGETS_BLAME_METHOD` selects how per-repo line counts are produced: `targeted` (the
default) blames only the files your own commits touched, `fame` runs git-fame
over every file, and `both` runs the two and compares them per repo. The fast
path's failure mode is a silent under-count — a smaller number on the card,
never an error — so `both` makes the renderer **exit non-zero** on any
disagreement rather than reporting it into a log.

`.github/workflows/targeted-blame-audit.yml` runs that comparison weekly. It
must audit the identity that renders your card (`GH_WIDGETS_GH_EXTRA_EMAILS`), or it
measures a different set of lines than production does.

Comparing two runs only means something if they blame the same code, so pin
the commits first:

```sh
scripts/resolve-repo-pins.py --user <login> --out pins.json
GH_WIDGETS_IMPACT_REPO_PINS=pins.json GH_WIDGETS_BLAME_METHOD=both python3 src/render-impact.py --resync
```

The manifest is `{repo: {branch, head}}`, resolved from the same query the
renderer uses, with an integer `shard` per repo under `--shards N`. With it set, every counted copy has its HEAD detached at its pinned commit; a
pin that cannot be honoured, an unreadable manifest, or a blamed repo the
manifest does not mention ends the run rather than falling back to a live
branch tip. Unset, copies are counted at the default branch's head, which is what
production does.

`--shards N` balances the repos' GitHub disk usage across shards `0` to `N-1`,
and `GH_WIDGETS_IMPACT_SHARD=K` then blames only shard `K`'s repos, so the
weekly audit runs its shards as parallel jobs. Naming a shard without a
manifest whose every repo carries one ends the run.

## Security

Report vulnerabilities through GitHub's private reporting route on this
repository's Security tab — not as a public issue. `SECURITY.md` covers the
reporting path, the single-maintainer situation, and the renderer's API
credential (scope, rotation, and what to do on suspected exposure).

## License

Licensed under [MITNC-1.1](LICENSE) (MIT + No Capture). It gives the MIT permissions to everyone except the AI labs its section 2 excludes, and is source-available, not OSI open source. Versions published under MIT stay under [MIT](LICENSES/MIT.txt).
