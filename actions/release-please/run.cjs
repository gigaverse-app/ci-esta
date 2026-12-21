// Same steps, inputs and outputs as googleapis/release-please-action (Apache-2.0), with a client
// that reads from Git. Release Please itself still decides versions, changelogs, PRs and tags.
const fs = require('node:fs');
const path = require('node:path');
const { History, gitEnvironment, readFromGit } = require('./history.cjs');

const RENAMED_OUTPUTS = { tagName: 'tag_name', uploadUrl: 'upload_url', notes: 'body', url: 'html_url' };

// Release Please keeps each package's notes in a <details> section, reads them as HTML, writes them back
// unescaped and reads them again. A commit title such as "code=<CODE>" then becomes an element that swallows
// the packages after it, and all their notes go into one release. So only the section lines stay markup.
function escapeNotes(body) {
  let inside = false;
  return body.split(/\r?\n/).map(line => {
    if (/^<details><summary>.*<\/summary>$/.test(line)) inside = true;
    else if (line === '</details>') inside = false;
    else if (inside) return line.replace(/</g, '&lt;').replace(/>/g, '&gt;');
    return line;
  }).join('\n');
}

function loadLibrary() {
  const { PullRequestBody } = require('release-please/build/src/util/pull-request-body');
  const parse = PullRequestBody.parse.bind(PullRequestBody);
  PullRequestBody.parse = (body, logger) => parse(escapeNotes(body), logger);
  return { ...require('release-please'), ...require('release-please/build/src/local-github') };
}

function parseInputs(core) {
  const flag = name => (core.getInput(name) ? core.getBooleanInput(name) : undefined);
  return {
    token: core.getInput('token', { required: true }),
    releaseType: core.getInput('release-type') || undefined,
    path: core.getInput('path') || undefined,
    targetBranch: core.getInput('target-branch') || undefined,
    configFile: core.getInput('config-file') || 'release-please-config.json',
    manifestFile: core.getInput('manifest-file') || '.release-please-manifest.json',
    repository: core.getInput('repo-url') || process.env.GITHUB_REPOSITORY,
    apiUrl: core.getInput('github-api-url') || 'https://api.github.com',
    graphqlUrl: (core.getInput('github-graphql-url') || 'https://api.github.com').replace(/\/graphql$/, ''),
    serverUrl: process.env.GITHUB_SERVER_URL || 'https://github.com',
    fork: flag('fork'),
    includeComponentInTag: flag('include-component-in-tag'),
    proxy: core.getInput('proxy-server') || undefined,
    skipRelease: flag('skip-github-release'),
    skipPullRequest: flag('skip-github-pull-request'),
    skipLabeling: flag('skip-labeling'),
    changelogHost: core.getInput('changelog-host') || 'https://github.com',
    versioning: core.getInput('versioning-strategy') || undefined,
    releaseAs: core.getInput('release-as') || undefined,
    additionalPathsFile: core.getInput('additional-paths-file') || undefined,
    dryRun: flag('dry-run'),
  };
}

// Counts what this run spends. The token's quota is usually shared, so the remaining figure is a
// reading of the whole account, not of this run.
function countRequests(send = fetch) {
  const usage = { rest: 0, graphql: 0, restRemaining: undefined };
  return {
    usage,
    async fetch(url, options) {
      const graphql = new URL(url).pathname.endsWith('/graphql');
      usage[graphql ? 'graphql' : 'rest'] += 1;
      const response = await send(url, options);
      if (!graphql) usage.restRemaining = response.headers.get('x-ratelimit-remaining') ?? usage.restRemaining;
      return response;
    },
  };
}

// Lets changes outside a package release it, by adding one path inside the package that exists only
// in memory. The commit's real files, SHA and message stay as they are.
function addAdditionalPaths(github, additionalPaths) {
  const matches = (file, pattern) => {
    const directory = pattern.replace(/\*\*$/, '');
    return directory.endsWith('/') ? file.startsWith(directory) : file === pattern;
  };
  for (const [packagePath, patterns] of Object.entries(additionalPaths)) {
    if (!Array.isArray(patterns) || !patterns.every(pattern => typeof pattern === 'string' && pattern !== '')) {
      throw new Error(`additional-paths-file: ${packagePath} needs a list of paths`);
    }
    const unsupported = patterns.find(pattern => pattern.replace(/\/\*\*$/, '').includes('*'));
    if (unsupported) throw new Error(`additional-paths-file: unsupported pattern ${unsupported} for ${packagePath}`);
  }
  const commits = github.mergeCommitIterator.bind(github);
  github.mergeCommitIterator = async function* mergeCommitIterator(branch, options) {
    for await (const commit of commits(branch, options)) {
      const routed = Object.keys(additionalPaths)
        .filter(packagePath => commit.files.some(file => additionalPaths[packagePath].some(p => matches(file, p))))
        .map(packagePath => `${packagePath}/additional-path-change`);
      yield { ...commit, files: [...commit.files, ...routed] };
    }
  };
}

// Records writes instead of sending them, and returns what the caller needs to carry on.
function withoutWrites(github, plan) {
  const files = async (updates, branch) => Object.fromEntries(
    [...await github.buildChangeSet(updates, branch)].map(([file, { content }]) => [file, content]));
  Object.assign(github, {
    async createRelease(release, options) {
      plan.releases.push({ tag: release.tag.toString(), sha: release.sha, name: release.name, notes: release.notes, ...options });
      return { id: 0, tagName: release.tag.toString(), sha: release.sha, notes: release.notes, url: '', draft: options?.draft };
    },
    async createPullRequest(pullRequest, branch, message, updates, options) {
      plan.pullRequests.push({ ...pullRequest, number: 'new', message, draft: options?.draft, changes: await files(updates, branch) });
      return { ...pullRequest, number: 0 };
    },
    async updatePullRequest(number, pullRequest, branch) {
      const { headRefName: headBranchName, labels, draft } = pullRequest;
      const text = { title: pullRequest.title.toString(), body: pullRequest.body.toString() };
      plan.pullRequests.push({ number, ...text, headBranchName, labels, draft, changes: await files(pullRequest.updates, branch) });
      return { number, ...text, headBranchName, baseBranchName: branch, labels, files: [] };
    },
    async commentOnIssue() { return ''; },
    async removeIssueLabels() {},
    async addIssueLabels() {},
    async createFileOnNewBranch() { return ''; },
  });
}

async function loadManifest(github, { Manifest }, inputs) {
  const branch = github.repository.defaultBranch;
  const { fork, skipLabeling, changelogHost } = inputs;
  if (inputs.releaseType) {
    const { releaseType, includeComponentInTag, versioning, releaseAs } = inputs;
    return Manifest.fromConfig(github, branch,
      { releaseType, includeComponentInTag, changelogHost, versioning, releaseAs }, { fork, skipLabeling }, inputs.path);
  }
  const overrides = fork || skipLabeling ? { fork, skipLabeling } : {};
  const manifest = await Manifest.fromManifest(github, branch, inputs.configFile, inputs.manifestFile, overrides);
  if (changelogHost !== 'https://github.com') {
    for (const config of Object.values(manifest.repositoryConfig)) config.changelogHost = changelogHost;
  }
  return manifest;
}

// Release Please cannot tell where an untagged release ended, so it walks to bootstrap-sha or
// commit-search-depth on every run. That stays as is, because stopping earlier could drop changes
// from a release. Walking Git makes it cheap; the missing tag still deserves a visible warning.
function warnAboutMissingTags(manifest, core) {
  const backfill = manifest.backfillReleasesFromTags.bind(manifest);
  manifest.backfillReleasesFromTags = async (paths, strategies) => {
    const found = await backfill(paths, strategies);
    const missing = paths
      .filter(packagePath => !found[packagePath])
      .map(packagePath => [packagePath, manifest.releasedVersions[packagePath]?.toString()])
      .filter(([, version]) => version && version !== '0.0.0') // Not released yet, so no tag is expected.
      .map(([packagePath, version]) => `${packagePath} (${version})`);
    if (missing.length > 0) {
      core.warning(`No release or tag matches the manifest version of: ${missing.join(', ')}. Until one does, a changelog `
        + 'can include commits it already released, and every run reads history back to bootstrap-sha or '
        + 'commit-search-depth. Tag the commit that released each version.', { title: 'Release tag missing' });
    }
    return found;
  };
}

function setReleaseOutputs(core, created) {
  const releases = created.filter(Boolean);
  core.setOutput('releases_created', releases.length > 0);
  for (const release of releases) {
    const packagePath = release.path || '.';
    const prefix = packagePath === '.' ? '' : `${packagePath}--`;
    core.setOutput(`${prefix}release_created`, true);
    for (const [key, value] of Object.entries(release)) core.setOutput(`${prefix}${RENAMED_OUTPUTS[key] ?? key}`, value);
  }
  core.setOutput('paths_released', JSON.stringify(releases.map(release => release.path || '.')));
}

function setPullRequestOutputs(core, updated) {
  const pullRequests = updated.filter(Boolean);
  core.setOutput('prs_created', pullRequests.length > 0);
  if (pullRequests.length > 0) {
    core.setOutput('pr', pullRequests[0]);
    core.setOutput('prs', JSON.stringify(pullRequests));
  }
}

async function release(github, library, inputs, core) {
  const plan = { releases: [], pullRequests: [] };
  if (inputs.additionalPathsFile) {
    const file = path.resolve(process.env.GITHUB_WORKSPACE ?? '.', inputs.additionalPathsFile);
    addAdditionalPaths(github, JSON.parse(fs.readFileSync(file, 'utf8')));
  }
  if (inputs.dryRun) withoutWrites(github, plan);
  // Publish merged release PRs first: the next proposal starts from the releases this creates.
  if (!inputs.skipRelease) {
    const manifest = await loadManifest(github, library, inputs);
    setReleaseOutputs(core, await manifest.createReleases());
  }
  if (!inputs.skipPullRequest) {
    const manifest = await loadManifest(github, library, inputs);
    warnAboutMissingTags(manifest, core);
    setPullRequestOutputs(core, await manifest.createPullRequests());
  }
  return plan;
}

async function run(core) {
  const library = loadLibrary();
  const inputs = parseInputs(core);
  const [owner, repo] = inputs.repository.split('/');
  const url = `${inputs.serverUrl}/${owner}/${repo}.git`;
  Object.assign(process.env, gitEnvironment({ url, token: inputs.token, proxy: inputs.proxy }));
  const { usage, fetch } = countRequests();
  const history = await History.open({ url, branch: inputs.targetBranch });
  try {
    core.info(`Release Please ${library.VERSION} on ${history.branch} at ${history.head}`);
    const [host, port] = inputs.proxy?.split(':') ?? [];
    const github = await library.GitHub.create({
      owner, repo, token: inputs.token, defaultBranch: history.branch, apiUrl: inputs.apiUrl, graphqlUrl: inputs.graphqlUrl,
      proxy: host && { host, port: Number(port) }, fetch,
    });
    const plan = await release(readFromGit(github, history, library), library, inputs, core);
    if (inputs.dryRun) core.info(`Dry run, nothing was written. Plan:\n${JSON.stringify(plan, null, 2)}`);
  } finally {
    await history.close();
    core.info(`GitHub API requests: ${usage.rest} REST, ${usage.graphql} GraphQL. `
      + `REST quota left for this token's account: ${usage.restRemaining ?? 'not reported'}.`);
  }
}

async function main() {
  const core = await import('@actions/core');
  try {
    await run(core);
  } catch (error) {
    core.setFailed(`release-please failed: ${error.message}`);
  }
}

module.exports = { countRequests, loadLibrary, main, release, run };
