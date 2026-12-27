# type-ratchet

A composite GitHub Action that holds a pyright error count to a committed
baseline and lowers it as errors are fixed. The count is the number of
`error` diagnostics in pyright's `--outputjson` report; `pyright-baseline.json`
at the checkout root records it as `{"error_count": N}`. A run fails only when
the measured count is higher than the recorded one, so the count falls freely
and rises only through a deliberate baseline edit.

## Install

Save this workflow as `.github/workflows/types.yml`, commit a
`pyright-baseline.json` holding the count a real run measured, and give the
action its deploy key (below). The file is the same in every consumer except
its `with:` block. Its `push:` filter names both conventional default
branches, `main` and `master`, and its steps and environment resolve the
actual default branch at run time, so the file is the same in a `main` and a
`master` repository; a default branch with any other name is added to that
`branches:` list. The workflow, its job and its check are all named `types`.

```yaml
name: types
on:
  pull_request:
  push:
    branches: [main, master]
  workflow_dispatch:
permissions:
  contents: read
concurrency:
  group: types-${{ github.event_name == 'push' && github.sha || github.ref }}
  cancel-in-progress: true
jobs:
  types:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    environment: ${{ github.event_name == 'push' && github.ref_type == 'branch' && github.ref_name == github.event.repository.default_branch && format('{0}-push', github.event.repository.default_branch) || '' }}
    steps:
      - if: github.event_name == 'pull_request' || github.event_name == 'workflow_dispatch' || (github.event_name == 'push' && github.ref_type == 'branch' && github.ref_name == github.event.repository.default_branch)
        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - if: github.event_name == 'pull_request' || github.event_name == 'workflow_dispatch' || (github.event_name == 'push' && github.ref_type == 'branch' && github.ref_name == github.event.repository.default_branch)
        uses: Nitjsefnie-Actions/type-ratchet@b3dc898e6eb7b4ffafb1a8e1fcbd148443d17988 # v1.0.0
        with:
          project: ''
          push-key: ${{ secrets.MASTER_PUSH_DEPLOY_KEY }}
```

The `with:` block shows **every input with its default**, except `push-key`,
which reads the deploy key. The steps run on a pull request, a manual
`workflow_dispatch` run and a push to the repository's default branch; on a
push to `main` or `master` where that is not the default branch, the job
completes green without measuring. A pull request run shares its concurrency
group with that pull request's earlier run and replaces it; a push run's group
is its commit, so the run the action's own records commit starts cancels no
earlier commit's run.

The action sets up Python 3.15 itself (the patch release follows the runner
image). From the checkout root it installs `requirements-lint.txt` and then
`requirements-test.txt` into that interpreter, each with
`python -m pip install --require-hashes --only-binary=:all: --retries 8 --timeout 60 -r <file>`,
so pyright resolves the consumer's imports. The pyright version is the one
`requirements-lint.txt` pins: the action pins none of its own. A missing
requirements file fails the run and names it, and so does a `pyright` that is
not on `PATH` after the installs.

It then runs `pyright --outputjson` from the checkout root, with
`--project <project>` when that input is set. pyright exits 1 while a backlog
stands, so its exit status alone never fails the run: the report decides. A
report that is empty, not JSON, not a JSON object, or carries a non-list
`generalDiagnostics` or a non-object entry fails the run with the reason and no
verdict, as does a baseline that is missing, not valid JSON, not an object
holding `error_count`, or whose `error_count` is not a non-negative integer (a
boolean is not one). Every run that measures prints
`type errors: <N> measured, <M> recorded: within baseline` or
`… over baseline`, and an over-baseline count fails. A pull request that
raises `error_count` in its own tree passes against that raised value.

A pull request and a `workflow_dispatch` run check only. A push to the actual
default branch, read at run time, checks and then tightens. Any other event,
or a push to another branch, that reaches the action fails closed and names
the event.

## Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `project` | `''` | Path pyright reads with `--project`, relative to the checkout root. Empty runs pyright without it. A path that does not exist, resolves outside the checkout, or starts with `-` fails. |
| `push-key` | `''` | SSH write deploy key a default-branch push commits the lowered baseline with. Empty pushes nothing, and a default-branch push whose count fell then fails (see [Without a key](#without-a-key)). A value that is not an SSH private key fails the run when the push step reads it. |

Invalid inputs fail the run and name the input. Inputs reach the action through
environment variables. They are never interpolated into shell programs.

## The default branch commits its own records

On a default-branch push, after a passing check, the action requires a
complete report: a list `generalDiagnostics`, an object `summary` whose
`errorCount` is the integer it measured, and a severity of `error`, `warning`
or `information` on every diagnostic. Otherwise the run fails without writing.
When the measured count is equal to or higher than the recorded one, nothing is
written or pushed, so the records commit's own push run commits nothing. When
it is lower, the action replaces `pyright-baseline.json` atomically with
`{"error_count": <N>}` (2-space indent, trailing newline, the file's mode
kept), then a separate step commits it.

That step reads the default branch's tip fresh over SSH first, through a
scratch repository that borrows the checkout's objects, so the read adds
nothing to the checkout. A tip that cannot be read fails the run and names the
read error. When the tip is `github.sha`, the action commits the baseline alone
on top of `github.sha`. Every records commit is made as `github-actions[bot]`
with the message `ci: tighten type-ratchet records` and pushed as a
fast-forward of its parent.

When the tip has moved past `github.sha`, the action merges or drops. A drop
passes the run, commits and pushes nothing, prints
`::notice::<default branch> moved under the measurement; the next <default branch> push measures again`
and adds a step-summary section naming the reason. The run drops when the tip
does not contain `github.sha`, and when `git diff --name-only github.sha <tip>`
names any path other than the records files `pyright-baseline.json`,
`.github/ci-thresholds.json`, `.github/test-times.json`,
`.github/comment-share.json` and `.github/size-baseline.json`. Otherwise only
records files moved, and the action three-way merges the baseline with
`git merge-file`: the tip's baseline is the current file, the baseline at
`github.sha` the merge base, and the lowered one the other side. A conflict,
a baseline missing at the tip, or a merge result that is not valid JSON drops
the run. A merge result byte-identical to the tip's baseline commits nothing.
Any other merge result is committed alone on top of the tip, with the tip's
file mode, and every other records edit stays as the tip has it.

A refused push is not retried. The action reads the branch again: when it has
moved past the records commit's parent (`github.sha`, or the tip it merged
onto), the run passes with a notice, since the newer push's run measures
again. When the branch still stands at that parent, the run fails, naming the
refusal and the tip. A branch that cannot be read after the refusal fails the
run and names the read error.

## The key

`push-key` takes an SSH write deploy key from the environment secret
`MASTER_PUSH_DEPLOY_KEY` in the `<default branch>-push` environment, whose
deployments are limited to the default branch. The key is the default-branch
ruleset's bypass actor (`DeployKey`): the records commit carries no checks yet,
and the built-in token cannot be a bypass actor. Keep it out of repository
secrets, which any branch's workflow can read. The job's `environment:` binds
that environment only on a default-branch push, so a pull request run binds
none and never pushes. Only the push step receives the key, and none of its git
calls inherits it in the environment; ssh reads it from a temporary file.
GitHub's SSH host keys are pinned from its Meta endpoint.

## Without a key

With an empty `push-key`, a default-branch push whose count fell fails the run
before any git operation, naming `push-key` and the `MASTER_PUSH_DEPLOY_KEY`
secret of the `<default branch>-push` environment. A run whose count did not
fall passes, since there is nothing to commit.

## Local use

The action's ratchet is one script, `type_ratchet.py`, with this command line:

```sh
python3 type_ratchet.py [REPORT] [--baseline PATH] [--tighten]
```

REPORT is a pyright `--outputjson` document and defaults to stdin.
`--baseline` defaults to `pyright-baseline.json` in the current working
directory, so run it from the checkout root. It exits 0 within the baseline (or
when `--tighten` lowered it), 1 over the baseline, 2 on a broken report or
baseline, and 3 when `--tighten` had nothing to lower. To check a working tree
as CI does, fetch the script at the commit your `types.yml` pins (the
40-character SHA after `type-ratchet@`) and feed it pyright's report:

```sh
dir="$(mktemp -d)"
curl -fsSL --max-time 60 -o "$dir/type_ratchet.py" \
  "https://raw.githubusercontent.com/Nitjsefnie-Actions/type-ratchet/<sha>/type_ratchet.py"
python -m pip install --require-hashes --only-binary=:all: -r requirements-lint.txt
python -m pip install --require-hashes --only-binary=:all: -r requirements-test.txt
pyright --outputjson > "$dir/pyright-report.json"
python3 "$dir/type_ratchet.py" "$dir/pyright-report.json"
```

Add `--project <project>` to the pyright command when your workflow sets that
input. A pull request that fixes errors may lower `error_count` itself with
`python3 "$dir/type_ratchet.py" --tighten "$dir/pyright-report.json"`;
otherwise the default branch's push lowers it.

## License

Licensed under [MITNC-1.1](LICENSE) (MIT + No Capture). It gives the MIT permissions to everyone except the AI labs its section 2 excludes, and is source-available, not OSI open source. Versions published under MIT stay under [MIT](LICENSES/MIT.txt).
