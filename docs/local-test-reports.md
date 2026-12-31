# Record a local test run for a commit

A person or a coding agent says "the tests passed". Which commit was that, and did a file
change afterwards? `ci-esta local-tests` answers both. It runs your test command, writes
down what happened and to which commit, and later says whether that still holds for the
last commit.

> **This is information for people, not proof.** The report is made on somebody's machine,
> and whoever can push can write a file. CI does not read it, and no check is skipped
> because of it. CI accepts only
> [completion receipts of its own successful jobs](evidence-reuse.md).

The reports live on a branch of their own, `local-test-reports`. The branch you work on
gets no extra commit, and its files stay as they are.

## Record a run

Commit your work first. Then put your test command after `--`:

```sh
uvx --from 'ci-esta>=1,<2' ci-esta local-tests run --push -- uv run pytest -q "--junitxml={junit}"
```

```text
ci-esta local-tests: testing 1a2b3c4d5e6f; recorded as: uv run pytest -q --junitxml={junit}
120 passed, 2 skipped in 71.80s
ci-esta local-tests: passed: exit code 0; 122 tests: 120 passed, 0 failed, 2 skipped
ci-esta local-tests: stored as reports/<commit>/<file> on the branch local-test-reports
ci-esta local-tests: pushed 1 report to origin
ci-esta local-tests: This is information for people, not proof. CI does not read it and skips nothing because of it.
```

- **`{junit}`** is where your test runner should write a JUnit report. CI-esta replaces it
  with a temporary path and reads the number of tests there. Keep the quotes: PowerShell
  needs them. For Bun, use `bun test --reporter=junit "--reporter-outfile={junit}"`.
  Without `{junit}` the number of tests is recorded as not known.
- **`--push`** sends the reports to `origin`, or to the remote named with `--remote`.
  Without it, the report stays in this clone.
- Under `uvx`, start your project's own runner, such as `uv run pytest`. A bare `python`
  may be the one that runs CI-esta, without your packages.

A failed run is recorded too. The command returns your test command's exit code, with one
exception: when the tests returned 0 but no `passed` report could be kept, or pushed if you
asked for that, it returns 125. It also returns 125 when it could not start the tests, and
130 when you interrupt them. An interrupted run leaves no report.

The checkout must be clean before the run, so that the commit describes what is tested.
CI-esta starts your command in the directory you are in. It starts no shell; for a pipe or
several commands, run a script.

## Check the last commit

```sh
uvx --from 'ci-esta>=1,<2' ci-esta local-tests check
```

```text
passed: 1a2b3c4d5e6f
- passed: uv run pytest -q --junitxml={junit}
  exit code 0; 122 tests: 120 passed, 0 failed, 2 skipped
  2026-12-31 10:02:05 UTC, 1m 12s, Linux x86_64; for this commit; on origin
Whether these commands run every test is not known.
This is information for people, not proof. CI does not read it and skips nothing because of it.
```

Add a commit, branch or tag to check another one. The command fetches the reports branch
from the remote and also reads the reports that are only in your clone.

A report counts for every commit with exactly the same files. Change only the commit
message, and it still counts. Change a file, and it does not.

| Exit code | Meaning |
| --- | --- |
| 0 | `passed`: the newest run of every recorded command passed |
| 1 | `not passed`: there are reports, but at least one command's newest run did not pass |
| 3 | `no report` for these files |
| 2 | It could not tell, for example because the remote did not answer and this clone has no report |

A small run that passes does not cover an earlier failure of the full one. Only the same
command, run again in the same directory, does.

## Look without CI-esta

```sh
git fetch origin local-test-reports
git grep -h . FETCH_HEAD -- ":/reports/$(git rev-parse HEAD)"        # reports for this commit
git grep -l "$(git rev-parse 'HEAD^{tree}')" FETCH_HEAD -- :/reports  # also for another commit with the same files
```

On GitHub, switch to the branch `local-test-reports`, open `reports`, then the folder with
the commit's id.

## What a result means

| Result | Meaning |
| --- | --- |
| `passed` | The command returned 0, no failed test is known, and the checkout did not change |
| `failed` | The command did not return 0, or the JUnit report has a failed test |
| `changed` | The checkout has another commit or changed files after the run |
| `no-tests` | The JUnit report has no test, or every test in it was skipped |

What a `passed` report does not tell you:

- **Files that Git ignores can change a result.** An `.env` file, a build folder and
  installed packages are not looked at. Neither are files outside the repository, services,
  and files that a sparse checkout leaves out.
- **A file changed and put back during the run is not noticed.** CI-esta looks before and
  after, not in between.
- **It cannot say "all tests".** It shows the command and, with `{junit}`, how many tests
  that command ran. A missing number is shown as not known, never as zero.
- **GitHub tests something else on a pull request.** It usually tests your commit merged
  with the base branch. A report says nothing about that merge.
- **Tests that read the commit message or the history** can end differently on another
  commit with the same files.
- **The time comes from the clock of the machine** that ran the tests. Which run is the
  newest depends on it.

## What is recorded

One JSON file per run: the commit and its tree, the command, the directory, start and end,
the exit code, whether the checkout changed, the number of tests, up to 20 names of failed
tests, the operating system and the processor type. The output of the tests, the
environment and the machine's name are not recorded.

**Secrets in the command.** CI-esta replaces with `***` what looks like one: the value of an
environment variable, option or header with a name such as `token`, `secret`, `password` or
`api-key`, and the user and password in a web address. The path of your checkout becomes `.`
and your home directory `~`. This helps, but it misses others: a secret with an ordinary
name, a header without a space after the colon, or an option inside a quoted script. Put
secrets in the environment, not in the command. The `recorded as` line shows what will be
kept, before the tests start. Two commands that differ only in a hidden part count as the
same command.

**Your name.** Each report is a Git commit with your Git name and email, like every commit
you make. If you have not set both, the tests do not start and Git says what is missing.

**Earlier reports.** `--push` sends the whole branch, so also the reports that you kept only
in your clone. The output says how many files went.

## The branch

- Never merge it. It shares no history with your code.
- It starts no GitHub workflow, because it holds none. If another service builds every
  branch, exclude `local-test-reports` there.
- Several people or agents can push at the same time. Their reports are joined; nothing is
  overwritten, and no push is forced. With more than about eight pushes at the same moment,
  some reports may stay in their clone; the output says so.
- If you sign your commits, these are signed too. The key is tried before the tests start.
- Your `pre-push` hook runs, and runs again when somebody else pushed first. If a push is
  refused, the report stays in your clone and the next `--push` sends it. If nobody else
  pushed since, `git push origin local-test-reports` sends it too.
- In a fork, `origin` is your fork, so readers of the main repository do not see the reports.

The command needs Git 2.29 or newer.
