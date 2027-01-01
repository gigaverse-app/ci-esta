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
130 when you interrupt them. An interrupted run leaves no report, but its
[claim](#say-what-a-change-can-affect) stays.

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

## Say what a change can affect

The author of a change often says which tests it can affect. `run` can keep that before the
tests start, and show later which failures it held and which it missed.

```sh
uvx --from 'ci-esta>=1,<2' ci-esta local-tests run --push --affects tests/cart --why "Only the rounding changed" -- uv run pytest -q "--junitxml={junit}"
```

Use `--affects-nothing` when no test can be affected, and `--not-sure` when you do not know.
These are different answers, and both are different from saying nothing. All three need a
reason of at most 500 characters after `--why`.

**Paths.** Give files and folders of the commit, relative to the directory you are in, like
those of the test command. Name the tests, not the code that you changed: CI-esta does not
notice a path without tests. A single test or a pattern such as `tests/*.py` is refused, if
your shell did not expand it. A wrong path stops the command with code 125 before the tests.

**State it once**, on the first run of a commit. Later runs on the same files are compared
with it, also without these options. New files need a new claim. A claim cannot be changed; a
second one stands beside the first.

`run` shows the claim before the tests, and the comparison after them. `check` shows both:

```text
not passed: 1a2b3c4d5e6f
claim 1: can affect tests/cart
  why: Only the rounding changed
  made when its clone held no result for these files
  2026-12-31 10:02:05 UTC; for this commit; on origin
- failed: uv run pytest -q --junitxml={junit}
  exit code 1; 120 tests: 115 passed, 3 failed, 2 skipped
  failed: tests.cart.test_total::test_sum
  failed: tests.test_login::test_timeout
  failed: tests.test_config::test_x
  claim 1: of the failed tests 1 inside (tests/cart/test_total.py), 1 outside (tests/test_login.py), 1 can't be placed
  2026-12-31 10:02:05 UTC, 1m 12s, Linux x86_64; for this commit; on origin
A claim is what the author said. It changes no result, and a test outside it can fail for another reason than the change.
Whether these commands run every test is not known.
This is information for people, not proof. CI does not read it and skips nothing because of it.
```

| Words | Meaning |
| --- | --- |
| `inside`, `outside` | The failed test is in a file that the claim holds, or in another one. All failures count, not only the names shown |
| `can't be placed` | CI-esta does not know which file the failed test is in |
| `not put to the test` | No failed test is known. This does not say that the claim was right |
| `not compared` | The author was not sure, it is not known which tests failed, or nothing shows that the claim was saved before this run |
| `already held a result` | The clone of the author held a result for the same files before the claim was made |

**A claim chooses nothing and proves nothing.** The whole command runs. `passed`, `not passed`
and the exit codes do not depend on the claim. CI does not read it.

What a claim does not tell you:

- **An author can know more than CI-esta.** They can run the tests with another tool first and
  claim afterwards. A failure on an earlier commit, or an interrupted run, may have told them
  too. CI-esta knows only the results in the clone. In a clone of a single branch,
  `git fetch origin local-test-reports` does not add any; `ci-esta local-tests check` does.
- **The time is the clock of that machine**, and whoever can push can write a file.
- **A test outside the claim can fail for another reason than the change.** It fails without
  the change too, or only now and then. Look before you call the claim wrong.
- **pytest does not name the file of a failed test in its report.** CI-esta looks for the one
  file of the commit that fits. If several fit, or none, the test can't be placed. This happens
  with `tests/test_a.py` beside `tools/tests/test_a.py`, or a doctest in a text file. Bun names
  the file, from the directory it runs in.
- **Only files of the commit are searched.** A failed test in a submodule or an ignored folder
  can't be placed, or is put in a file of the commit with the same name.

## Look without CI-esta

```sh
git fetch origin local-test-reports
git grep -h . FETCH_HEAD -- ":/reports/$(git rev-parse HEAD)"        # reports for this commit
git grep -l "$(git rev-parse 'HEAD^{tree}')" FETCH_HEAD -- :/reports  # also for another commit with the same files
git grep -h . FETCH_HEAD -- ":/reports/claims/$(git rev-parse 'HEAD^{tree}')"  # claims for these files
```

`git log --stat FETCH_HEAD` lists the newest commit first, so the commit of a claim stands below
the commit of its report.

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
tests, the files of the failed tests with their number, the operating system and the
processor type. The output of the tests, the environment and the machine's name are not
recorded.

One JSON file per claim: the commit, the time, the paths, the reason, and whether the clone
already held a result for the same files. The report lists the claims that were stored before
its tests started.

**Secrets in the command.** CI-esta replaces with `***` what looks like one: the value of an
environment variable, option or header with a name such as `token`, `secret`, `password` or
`api-key`, and the user and password in a web address. The path of your checkout becomes `.`
and your home directory `~`. This helps, but it misses others: a secret with an ordinary
name, a header without a space after the colon, or an option inside a quoted script. Put
secrets in the environment, not in the command. The `recorded as` line shows what will be
kept, before the tests start. Two commands that differ only in a hidden part count as the
same command. The reason of a claim is cleaned in the same way, so a word such as `token:`
hides the rest of the sentence. The paths of a claim are kept as they are.

**Your name.** Each report is a Git commit with your Git name and email, like every commit
you make. If you have not set both, the tests do not start and Git says what is missing.

**Earlier reports.** `--push` sends the whole branch, so also the reports and claims that you
kept only in your clone. The output says how many files went.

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
