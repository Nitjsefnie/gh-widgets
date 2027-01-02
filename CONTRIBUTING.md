# Contributing to gh-widgets

Issues and pull requests are welcome — especially if a widget renders wrong
for your account. This project draws SVGs from data GitHub returns, so a
report that says "my numbers are X, the widget says Y, here is the GraphQL
response" is the most valuable thing you can send.

## LLM and agent contributions are welcome

You may use an LLM or a coding agent to write your contribution. There is
no penalty, no separate review queue, and no expectation that you rewrite
its output by hand. Much of this repo is written that way.

Two conditions, and they are about honesty rather than provenance:

1. **Disclose the model** with a trailer on each commit it authored:

   ```
   Co-Authored-By: <Model Name> <noreply@example.com>
   ```

   e.g. `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>`. One
   primary-author trailer per commit.

2. **Do not submit claims you have not verified.** Paste the command and
   its real output. "Tests pass" without the run is not evidence, and an
   SVG change is easy to check — render it and look at it.

If a maintainer's reply reads like it was drafted by an agent, it probably
was. That is fine in both directions.

## The two constraints that reject the most patches

- **`src/render.py` is standard library only**, and `tests/test_render.py` is too. A
  patch that adds `requests`, `jinja2`, or an SVG library to that path will
  be declined — the point is that it drops onto a server and runs. If you
  need HTTP, use `urllib.request`; if you need templating, use f-strings.

  `src/render-impact.py` is the documented exception: its blame pass shells out
  to the **`git` CLI** and to **git-fame** (pip). That is the whole reason
  it is a separate script with separate units and its own cache, rather
  than another card in `src/render.py`. Keep the boundary — new dependencies
  belong on the impact side, if anywhere.
- **Identity is derived, never configured.** Whose repos count as insider,
  and whose lines count as ours, come from the token's own account via
  `fetch_identity`. `GH_WIDGETS_GH_EXTRA_INSIDERS` / `GH_WIDGETS_GH_EXTRA_EMAILS` may only *add*
  to that set. A patch that lets configuration *replace* the fetched set
  will be declined: a configured set goes stale, the failure deriving the
  identity avoids.
- **Ownership matching is exact.** Commit-author email in a third-party repo
  is attacker-controllable, so it is matched by exact set membership. Do not
  reintroduce a substring, prefix, or regex test.
- **Shared code lives in `src/ghwidgets_common.py`, `src/ghwidgets_cache.py`,
  `src/ghwidgets_journal.py`, and `src/ghwidgets_cards.py`**. Renderers load `src/ghwidgets_common.py` by path and
  version-check it via `COMMON_VERSION`. If you change that module's
  interface, bump `COMMON_VERSION` and both scripts' `REQUIRED_COMMON` —
  `tests/test_common.py` fails if they drift apart.
- **No request-time work.** The renderer runs on a timer and writes files.
  Nothing in this repo may fetch, compute, or phone home when a browser
  loads the SVG. That is the failure mode of the hosted services this
  replaces.

Related: keep the query filtered. `src/render.py` asks for `privacy: PUBLIC` and
skips `isPrivate` pull requests. Removing either leaks private repository
names into a public SVG.

## Getting it running

No install step and no dependencies:

```sh
GH_WIDGETS_GH_USER=octocat GH_TOKEN=ghp_xxx GH_WIDGETS_OUT_DIR=./widgets ./src/render.py
```

A classic PAT with the documented `public_repo` scope is enough;
`read:user` is not required. `GH_WIDGETS_THEME=` picks a
palette; `GH_WIDGETS_CACHE_FILE=` points at the cache described in the README (GitHub
rejects a full-year contribution query on large accounts, so the cache is
load-bearing, not an optimisation).

See [SECURITY.md](SECURITY.md#credentials) for the full credential and scope statement.

## Tests

```sh
python3 -m unittest discover -v
```

Every case builds its own contribution calendar by hand — the suite never
touches the network, and it must stay that way. If you add a rendering
branch, add a case that pins its output; SVG regressions are invisible
until someone looks at a broken README.

`GH_WIDGETS_TEST_TIMEOUT=<seconds>` arms the per-test hang watchdog in
`tests/_ghw_watchdog.py`: when that long passes from one test's start without
the next test starting, it dumps every thread's stack and exits 1. A stall in
the test or its `setUp`/`tearDown` is named by its unittest id; a later one
(class teardown, interpreter exit) shows only its own stack. CI sets it to
120 in the `test` and `speed` jobs; unset, it is off.

Every test file is stdlib unittest. The `test` job in `tests.yml` runs the
suite through `Nitjsefnie-Actions/test-ratchet`'s `pytest` runner, which
collects a plain `unittest` test case as pytest collects it and adds no other
collection rule. The `speed` job runs `unittest discover` and counts
deterministic statement counts with `scripts/ci/counter.py`, writing its own
JUnit, since stdlib unittest cannot emit `--junitxml`. Do not write a test
against pytest fixtures or `assert`-rewriting — it would run in the `test` job
and then not run under `unittest discover`, in the `speed` job or for anyone
using the documented command.

## CI

The consolidated `tests.yml` workflow owns the path-aware CI gates:
unit tests and coverage, Python style and lint checks, Python type checks,
dependency vulnerability checks, security analysis, workflow syntax and
security checks, and the speed job. The speed job counts deterministic
**statement counts** (sys.monitoring LINE events in the measured Python
child) for each renderer workload and for the unit suite, on pinned offline
fixtures, and compares each against a committed baseline in
`gate/speed-baseline.json` that only ever ratchets down. A unit-suite
maximum may rise only when the judged
range contains a commit subject starting `feat:`, `feat(scope):`, `feat!:` or
`feat(scope)!:` (case-sensitive, read from git's folded subject). On a PR the range is
the merge checkout's first parent..HEAD; on a main push it is
`GH_WIDGETS_BEFORE_SHA`..HEAD, so a squash merge keeps the raise only when its title
starts `feat:`. Shallow or unreadable history refuses: the step fails closed.
Any other unit-suite raise is refused with the remedy: a non-feature change
trims its own tests until the suite fits its envelope. Renderer ceilings
remain down-only, feature or not, with one exception: moving the speed job's
interpreter. The document's `interpreter` names the CPython `MAJOR.MINOR` its
counts were measured on (one without it was measured on 3.13), and the ratchet
step refuses a head document whose `interpreter` is not the one the job runs
or that drops the base's. When the base and head interpreters differ, a raised
renderer `entries` maximum is admitted for that window only, once per move;
renderer `wall` maxima stay down-only. The gate checks that the interpreter
moved, not why a count rose, so the move must be the increase's only reason by
construction: the moving change alters no measured workload, and the raising
commit message records, with run ids, the old interpreter's measurement of the
same tree fitting the previous ceiling beside the new interpreter's. Seeding an absent seed-declared
entry stays allowed without a feature, population digest moves ride with the
tests that cause them, and lowering a recorded maximum is always allowed.
Any raise keeps n ≥ 2 envelopes in the baseline and its measured provenance
(the measurements and their run ids) in the raising commit message. A record's
`basis` states only why its numbers sit where they do (population, instrument,
the rule that sets the threshold), names ratchet-written values by field name,
and is replaced, never appended to, when a record is re-derived by hand.

The statement count is runner-invariant by construction — the same code with
the same collected population executes the same lines — so neither load nor
the machine factor reaches the gated value. It counts the direct child's own
executed lines: nested Python children and non-Python subprocesses (the
renderers' git calls) are not counted, which is what the gross wall smoke
bound is the net for. The gate is therefore a **step-change detector, not a
regression detector** — it catches a gross step change and the gross wall
smoke bound; it will not catch a 20 % regression anywhere, and whether it
catches a doubling is derived from the current record. The baseline records
an observed **range** per entry rather than a single number, because the
raw CPU fallback path is not deterministic and a budget wide enough to cover
its spread would be a gate that cannot fire.
The `plan`, `test` and `report` jobs in `tests.yml` run the suite through
`Nitjsefnie-Actions/test-ratchet`: `plan` splits the test files into shards
balanced by recorded run time (`.github/test-times.json`), `test` runs one
shard's tests with coverage measured in every OS × Python cell, and `report`
combines the shards' coverage, gates it against a committed floor that only
rises, and comments on the pull request.
The aggregate job in `tests.yml` reports on every pull request and push to
`main`, regardless of changed paths; branch protection requires
it instead of the path-filtered gates. The `changes` job decides which gates
apply to each change, and the aggregate also folds two cross-workflow
verdicts waited for on the head SHA: the `gitleaks` job of `secrets.yml` and
the `size-baseline` job of `size-baseline.yml`. The workflow lint (the
`actionlint` job) and the freshness step (in the `gates` job) live in
`tests.yml` rather than in workflows of their own so that `aggregate` takes
their results through `needs` instead of waiting on another workflow's run, and
so that the lint takes its path filter from `changes`. The `pyright` job runs
pyright directly rather than through `Nitjsefnie-Actions/type-ratchet` because
any type error fails it, so there is no error count to ratchet down.

Dependabot groups each ecosystem's version and security updates separately.
Each GitHub Actions group keeps CodeQL's init and analyze pins together.
Updating only one breaks the scan. `applies-to: version-updates` is GitHub's
default, written out so each group names the updates it takes; `tests/test_ci_workflows.py` checks
both values.

The other workflow files in `.github/workflows/` are:

- `release.yml` — a push to `main` that changes `VERSION` starts the gate checks
  and the release job. The job waits for the checks on that commit before
  creating its tag; when the tip changed only `.github/comment-share.json` and
  its code gates were skipped, it also checks its ancestors back to the nearest
  code commit. A tag push does not start it, because the tag would then exist
  before the gates had passed, and the ruleset on `refs/tags/v*` lets nobody
  move or delete one. A manual run releases the branch tip unless `sha` names
  another commit, for when `main` has moved past the one to release. Its `waive`
  names gates to release without, whether they failed, are still running or
  cannot report. The single job publishes a tag and generated notes with no
  assets to build or replace.
- `codeql.yml` — weekly and manual scans pick up new queries. The
  path-aware `analyze` job in `tests.yml` already covers pull requests and
  pushes to `main`, so the weekly workflow needs no push trigger. Having
  none to carry `paths-ignore`, it excludes `docs` through the CodeQL config,
  as the `analyze` job does.
- `scorecard.yml` — retries a failed artifact upload twice inline to recover
  from transient failures within Scorecard's list of allowed actions.
- `audit.yml` — scans `requirements/*.txt` and installs the audit tool from
  `requirements/pip-audit.txt`, alongside the other pinned toolchains. A pull
  request runs it only as a leg of `tests`; a push to `main` also runs it on its
  own, for the `pip-audit` check `release` waits for.
- `secrets.yml` — checks whether the tree or full Git history carries a
  credential with `Nitjsefnie-Actions/secret-scan`, which runs gitleaks 8.30.1
  with no file exempt by its path alone. Its daily cron
  catches commits no workflow saw, and the aggregate check waits for its
  `gitleaks` job on the head SHA.
- `size-baseline.yml` — gates per-file line counts against committed records;
  its action commits tightened records on `main` pushes, and the aggregate
  check waits for its `size-baseline` job on the head SHA.
- `ratchet-push.yml` — validates the speed artifact as data, then uses the
  protected `main-push` deploy key to commit a tightened record to `main`.
- `comment-share.yml` — checks per-file comment shares; its action commits tightened
  records on `main` pushes.
- `test-ratchet-comment.yml` — once `tests` completes, runs test-ratchet's
  `report` on that run's artifacts to comment on a fork's or Dependabot's pull
  request, whose own `report` job cannot; it checks out the default branch and
  runs nothing from the pull request.
- `pr-gate.yml` — pull request policy checks.
- `pin-guard.yml` — screens a pull request's test files for assertions that
  pin a dependency and reports candidates as review comments; not a gate.
- `claim.yml` — issue assignment commands.
- `targeted-blame-audit.yml` — contribution-counting correctness audit.
- `gitfame-resync-memory.yml` — resync memory measurements.
- `gitfame-pool-probe.yml` — worker-pool measurements.

A run of an automated ratchet commit (committer
`41898282+github-actions[bot]@users.noreply.github.com`) gets a concurrency
group of its own in every workflow a push triggers, and no later push cancels
or evicts a run whose verdict the aggregate folds: `tests.yml` keys every push
run by its bare run id; `secrets.yml`, and `comment-share.yml` and
`size-baseline.yml` through their actions' install blocks, key every push run
by its branch and commit; `release.yml`, which serializes releases, gives a
ratchet run a group ending in `-ratchet-<run id>` and every other push its
`release` group. A shared group would let a push cancel the in-progress run of
the commit it follows, or evict that run while it is pending, since the default
queue keeps only the newest pending run. `tests/test_ratchet_concurrency.py`
evaluates the group of every push-triggered workflow for the ratchet rule, and
for the aggregate rule checks each workflow `scripts/ci/aggregate_gate.py`
names.

These checks can run locally — **on ONE platform, whatever platform that
is**, and that is the whole of what they cover:

```sh
python3 -m unittest discover -v                                  # tests
python3 -m coverage run --source=. -m unittest discover \
  && python3 -m coverage report                                 # coverage
git ls-files -co --exclude-standard '*.py' | xargs pylint        # lint
git ls-files -co --exclude-standard '*.py' | xargs pycodestyle   # lint
pyright                                                          # types
pip-audit -r requirements/dev.txt -r requirements/test.txt       # audit
actionlint .github/workflows/*.yml && zizmor .github/workflows/ .github/actions/  # actionlint
```

**THOSE COMMANDS ARE NOT WHAT DECIDES WHETHER A CHANGE IS MERGEABLE.**
`tests.yml` runs the suite across an OS × Python matrix —
windows-latest, macos-latest and ubuntu-latest on 3.14 and 3.15 — and a
green run of everything above on one machine says nothing about the other
five. A POSIX-only import, a `/proc` read, a path separator, a `case` in a
shell script: all four shipped past a fully green local checklist in this
repository's history, because the checklist does not run them.

Run one cell locally if you can — a Linux-only dependency does not stop
`python3 -m unittest discover` exercising a suite that also has to import on
Windows, and `python3 -m unittest tests.test_the_thing` is usually enough to see
an import error the full run only reports as a mass failure. What you cannot
do locally is the reverse: nothing above exercises a POSIX-only import on a
platform that has none, and nothing above runs a shell script under bash on
Windows at all. **So if your change touches anything platform-shaped —
imports, `/proc`, `/dev`, signals, file modes, shell in a workflow — open the
pull request and let the matrix decide.** That costs a reader nothing and it
is the only instruction here that has no local substitute.

`pip install -r requirements/dev.txt -r requirements/test.txt` gets the
pinned toolchain. The coverage population is **every shipped source family**,
`scripts/` included — the CI scripts and the bench harness all run in
workflows, so leaving them out would report coverage for a smaller program than
the one that ships; `.coveragerc` leaves only `tests/` out. The floor is
`coverage.python` in `.github/ci-thresholds.json`, measured on the
`ubuntu-latest-py3.15` cell, and `report` compares the merged figure with the
floor committed at the pull request's base. The records move only on a push to
`main` whose gate passed and whose artifacts all passed and cover every shard
of every cell: when the figure exceeds the recorded `measured` by more than the
1.5-point hysteresis, `measured` becomes the figure and `floor` becomes the
figure minus the 1.5-point gap, rounded down to one decimal, unless the old
floor is higher. `report` commits the thresholds and times files as one commit,
`chore(ratchet): update the test-ratchet records`, with the
`main-push` deploy key. Raise coverage by writing tests; never edit a floor to
fit a result.

The feature-gated unit-suite raise above stays human-reviewed: a person
writes the raised envelope into a `feat:` change, and it must never be
automated.

The rest need GitHub: `codeql` (security analysis of the Python code and
the workflow files — this repo has no JS; weekly cron, because a query
published today would otherwise
only ever run against files touched after it shipped), `speed` (counts the
work this commit does in deterministic statement counts — per renderer
workload and for the unit suite, on pinned offline fixtures — and fails
when a committed baseline is exceeded, with renderer ceilings
down-only outside an interpreter move and unit-suite raises requiring a `feat:` subject in the judged
range; with no
baseline committed it reports what
it measured and exits 0, because no data is not a regression; elapsed time
survives only as a gross smoke check that reports no number), `release`
(tags `v<VERSION>` once every gate a `VERSION` push
schedules — `lint`, `pyright`, `speed`, `pip-audit`, `analyze`, `plan`,
`test`, `report`, `aggregate`, `gitleaks`, `size-baseline` —
has both *reported* and passed; a gate that never reports stops the release
rather than shrinking the bar, and a `workflow_dispatch` may waive one by
name, loudly), and the three bespoke `gitfame-*` / `targeted-blame-audit`
measurement workflows.

A successful main `tests` run also stages any entry or wall maximum that its
measured value strictly beats, and `ratchet-push.yml` validates and commits
that data. The feature-gated unit-suite raise and the interpreter-move renderer
raise above remain the only routes that move speed maxima UP.

The speed staging step skips a landed window that changed only
`gate/speed-baseline.json`, `.github/comment-share.json`,
`.github/size-baseline.json`, `.github/ci-thresholds.json` and/or
`.github/test-times.json`. This ends the feedback after one follow-up run,
regardless of CPU noise. Unknown comparisons and
missing/new-branch before SHAs stage normally; the push still checks staleness.

### Size baseline

`size-baseline.yml` runs the pinned size-ratchet action at the default 500-line
per-type ceiling. Pull requests compare every measured file's line count
against the base record, so a recorded file may not grow and an unrecorded one
may not exceed its ceiling; main pushes tighten `.github/size-baseline.json`,
and the action commits the change itself as a fast-forward of `main`, using the
`push-key` deploy key from the `main-push` environment that the job binds only
on a `main` push. `ratchet-push.yml` does not carry this record. A recorded
number is never raised and no entry is ever added by hand: growth is answered
by relocating code into a new file, or by shrinking the file. The records file
itself is never measured. The size gate supersedes pylint's `too-many-lines`
(C0302), which is disabled in `.pylintrc` — a module-length question is a
records question, not a flat 1000-line cap.
The reported check name is the job key `size-baseline`, which the required
`aggregate` check folds the same way it folds the `gitleaks` job.

### Comment share

`comment-share.yml` runs the pinned comment-ratchet action at its default 15%
target. Pull requests compare each tracked source file's exact comment byte
share with the base record; main pushes tighten `.github/comment-share.json`,
and the action commits the change itself as a fast-forward of `main`, using the
`push-key` deploy key from the `main-push` environment that the job binds only
on a `main` push. `ratchet-push.yml` does not carry this record.
For adoption, when the base has no record, the action checks the head seed
against exactly what tighten-from-scratch writes. Generate that seed with the
pinned action's tighten on the proposed tree; equivalent fractions, missing
entries and extra entries fail the fallback. After adoption the base record
binds every check. The reported check name is the job key `comment-share`.

The measured Ubuntu/Python 3.15 cell in `tests.yml` installs the pinned
Nitjsefnie-OSC/git-fame build and requires its pin checks; if the binary is
missing, those checks fail instead of skipping. Other matrix cells skip those
environment-conditional checks when git-fame is absent.

**Release = edit `VERSION`.** One bare semver line at the repo root, no
leading `v`. `REPO_VERSION` in `src/ghwidgets_common.py` reads it — and note
it is NOT `COMMON_VERSION`, which is the interface-compatibility marker
between that module and the renderers. Bumping one never means the other
moved. A deployed copy has no `VERSION` beside it (`install.sh` copies the
scripts to `/usr/local/bin/`), so `REPO_VERSION` reads `"unknown"` there,
which is correct rather than a bug.

**Actions are hash-pinned**, with the version in a trailing comment. Do
not "tidy" one back to `@v4`: a tag is a moving pointer, and these jobs
hold a repository token. Dependabot keeps the hashes current.

**`.gitignore` is deny-by-default**: `*` first, then each shipped path
named back. Runtime code lives in `src/`, unit tests in `tests/`, gate data in `gate/`,
and pinned toolchains in `requirements/`. Each kept directory is re-opened,
its contents denied again, then its shipped file types named back with a
directory-scoped glob. `__pycache__/` stays denied and is never re-opened.
The root names back only the public `ghwidgets_data.py` module. A new
file of an unlisted type is invisible to git and will NOT appear in
`git status`; `git check-ignore -v <path>` names the rule hiding an
UNTRACKED file. For a file the repo tracks, add `--no-index`, because
`check-ignore` otherwise consults the index and a tracked path is never
subject to the rules.

## Commit messages

Every commit message follows [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/):
`type(scope)!: subject`, the scope and `!` optional, and the type one of:

| Type | Change |
| --- | --- |
| `build` | Build system and dependency updates |
| `chore` | Maintenance that fits no other type |
| `ci` | Workflows and CI tooling |
| `docs` | Documentation |
| `feat` | New features |
| `fix` | Bug fixes |
| `perf` | Performance improvements |
| `refactor` | Code changes that neither fix a bug nor add a feature |
| `revert` | Reverts of earlier commits |
| `style` | Formatting and style |
| `test` | Tests |

A breaking change carries `!`. Messages an automation writes follow the
same format: Dependabot commits pip bumps as `build(deps)` or
`build(deps-dev)` and GitHub Actions bumps as `ci(deps)`.

A workflow's name (its top-level `name:`) or file stem is a scope only with
the `ci` type: use `ci(tests)` for the tests workflow. The `gates` job
enforces this with `Nitjsefnie-Actions/commit-scopes`, whose
`workflow-stems: 'true'` adds each file stem beside the top-level `name:`, on
unmerged commits only (`origin/main..HEAD`); already-merged history is never
re-judged. A name with a space is a scope like any other and is judged the
same way: `pr-gate.yml` is named `pr gate`, so `fix(pr gate)` and
`fix(pr-gate)` are both refused.

## House style

- **Python** — stdlib only, type hints where they help, no framework.
- **SVG** — emitted as plain strings. There is no template engine and no
  DOM library; match the surrounding code.
- Themes live in one table. Adding a theme means adding a row, not a
  special case elsewhere.
- There is no linter or formatter config. Match the surrounding file.

## Claiming an issue

Comment `/claim` on an open, unassigned issue to be assigned to it — no write
access needed. `/unclaim` (or `/release`) drops your own assignment. The
comment must be exactly the command; anything else is declined with a reply.
Check that your login actually appears among the assignees before starting.

## Pull requests

Small and single-purpose beats large and comprehensive. Fill in the pull
request template: an automated gate checks the description against it and
fails its own check while sections are missing, reordered or still carry the
template's instruction comments; editing the description re-runs it. It
re-runs on every push too, and also fails when a commit subject is not a
Conventional Commit. The gate also requires the issue the pull request
resolves to be assigned to you, so claim it first.

In Testing, include the output of the test run and — for anything that
changes rendering — the before and after SVG, or a screenshot of both.

If you are unsure whether something is a bug or intended, open an issue and
ask. A wrong premise caught early is cheaper than a correct fix to the
wrong problem.
