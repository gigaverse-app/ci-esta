# Release Please without REST history reads

Runs [Release Please](https://github.com/googleapis/release-please) with the inputs and outputs of
[`googleapis/release-please-action`](https://github.com/googleapis/release-please-action), but reads
changed files, repository contents and tags from Git. The Git protocol uses no REST API quota.

Use it when Release Please takes a visible share of a token's hourly quota: a repository with many
commits between releases, a component without a release tag, or a token shared by several repositories.

## Adopt

Replace the action reference. Keep the step `id`, inputs, permissions and later jobs as they are.

```diff
       - id: release
-        uses: googleapis/release-please-action@v5
+        uses: gigaverse-app/ci-esta/actions/release-please@v1
         with:
           token: ${{ secrets.RELEASE_TOKEN }}
```

No checkout is needed. The action makes its own temporary clone. It needs `git` and `npm` on the runner;
GitHub-hosted runners have both. On other runners add `actions/setup-node` first.

To compare before switching, add a second step with `dry-run: 'true'`. It logs the releases, titles, bodies
and file changes it would write, and writes nothing.

## What uses which quota

| Read or write | Stock action | This action |
| --- | --- | --- |
| Files changed by a commit with no merged PR, or whose PR has more than 100 files | 1 REST request per commit | Git |
| Config, manifest, changelog and version files | 1 REST request per file | Git |
| Tags | 1 REST request per 30 tags | Git |
| Commit messages and PR text | 1 GraphQL request per 10 commits | 1 GraphQL request per 100 commits |
| Open, closed and merged PR lists | 1 REST request per 30 PRs | 1 REST request per 100 PRs |
| Existing releases | GraphQL | Unchanged |
| Creating or updating releases, release PRs and labels | REST | Unchanged |

A squash commit can change fewer files than its PR listed, when main already had one of the changes. Release Please
uses the PR's list, so this action reads it for those commits, in one GraphQL request per 100 commits.

PR text still comes from the API because Release Please honors `BEGIN_COMMIT_OVERRIDE` in a PR body, which Git
does not have. Each run logs what it spent:

```text
GitHub API requests: 7 REST, 3 GraphQL. REST quota left for this token's account: 4210.
```

## Components without a release tag

If a component has a version in the manifest but no matching release or tag, Release Please cannot tell where its
last release ended. It then reads back to `bootstrap-sha`, or `commit-search-depth` commits (500 by default),
**on every run**, and can list already released commits in that component's changelog.

This action keeps that result, because stopping earlier could drop a change from a release and failing would block
the other components. Reading the history from Git makes it cheap, and a warning names each such component. To fix it, tag
the commit that released the version. Version `0.0.0` means "not released yet" and gives no warning.

## Inputs and outputs

[`action.yml`](action.yml) lists the inputs. All inputs and defaults of `release-please-action` v5 work the same.
There are two more:

- `dry-run`: log the plan and write nothing.
- `additional-paths-file`: a workspace JSON file of repository paths outside a package that also release it, for
  example a service whose shared library lives elsewhere. This input needs a checkout.

  ```json
  { "services/billing": ["libraries/money/**", "docker/base.Dockerfile"] }
  ```

  A value is one exact file, or a directory written as `dir/` or `dir/**`.

Outputs are those of `release-please-action`: `releases_created`, `release_created`, `tag_name`, `version`,
`major`, `minor`, `patch`, `sha`, `body`, `html_url`, `upload_url`, `paths_released`, `prs_created`, `pr` and `prs`.
Outputs of a package outside the root are prefixed with its path, such as `services/billing--tag_name`.

## Design

`history.cjs` replaces read methods of Release Please's exported `GitHub` client, which `Manifest` accepts through its
`Scm` interface. The library is not forked, and still decides every version, changelog, PR and tag.

One library function is wrapped. Release Please reads the notes in a release PR as HTML twice without escaping them
in between. With several packages in one PR, a commit title such as `code=<CODE>` merged the notes of all later
packages into one release. The action escapes note text before each read. Retire this in `run.cjs` when a new Release
Please version passes the "look like HTML" test without it.

Release Please also ships a `LocalGitHub` client, used by its command line's `--local` option. This action uses it to
read files, but not for commits. In 17.13.1 it replaces PR text with the commit message, so commit overrides are
lost, and it reports no files for a merge commit, which Release Please then assigns to every package.

One difference remains. For a commit that stock would read over REST, Git and GitHub can disagree on whether a file
was renamed or was deleted and added. Release Please sees the new path in both cases, so this matters only when a file
moves out of a package and nothing else in that package changes.

The clone is a private temporary directory, fetched without file contents and only as deep as the walk needs. The
token reaches Git through its environment, never through arguments, the remote URL or the clone's config.

`package-lock.json` pins every dependency by hash. The action installs them with `npm ci --ignore-scripts`, so no
dependency runs code at install time, and npm does not receive the token.

## Upgrade Release Please

1. Change the exact version in `package.json`, then run `npm install --package-lock-only --ignore-scripts` here.
2. Run `npm ci --ignore-scripts` here, then `node --test tests/github_actions/release-please.test.cjs` from the root.
   The tests run the stock client and this one over the same Git repository and require the same plan.
