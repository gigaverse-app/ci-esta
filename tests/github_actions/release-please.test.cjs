// The action must reach the release decisions of the stock Release Please client, without its
// per-commit REST reads. Both clients run the real library over one real Git repository.
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { after, before, test } = require('node:test');
const { pathToFileURL } = require('node:url');
const { buildRepository, fakeGitHub, gitIn } = require('./release_please_fake.cjs');

const ACTION = path.resolve(__dirname, '../../actions/release-please');
const { countRequests, loadLibrary, release } = require(path.join(ACTION, 'run.cjs'));
const { History, gitEnvironment, readFromGit } = require(path.join(ACTION, 'history.cjs'));
// Installed by `npm ci --ignore-scripts --prefix actions/release-please`, as the action does itself.
const library = loadLibrary();
library.setLogger({ error() {}, warn() {}, info() {}, debug() {}, trace() {} });

const CONFIG = JSON.stringify({
  'separate-pull-requests': true,
  packages: { a: { 'release-type': 'simple', component: 'a' }, b: { 'release-type': 'simple', component: 'b' } },
});
const VERSIONS = JSON.stringify({ a: '1.0.0', b: '2.0.0' });
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'release-please-test-'));
let repositories = 0;
let baseline;

before(() => { baseline = { ...process.env }; Object.assign(process.env, gitEnvironment({ url: 'https://example.com' })); });
after(() => {
  for (const key of Object.keys(process.env)) if (!(key in baseline)) delete process.env[key];
  fs.rmSync(root, { recursive: true, force: true, maxRetries: 5 });
});

function repository(commits) {
  const directory = path.join(root, `${repositories += 1}`, 'org', 'project.git');
  fs.mkdirSync(directory, { recursive: true });
  const first = { message: 'chore: start', files: { 'release-please-config.json': CONFIG,
    '.release-please-manifest.json': VERSIONS, 'a/CHANGELOG.md': '# Changelog\n', 'b/lib.txt': 'one\ntwo\nthree\nfour\n' } };
  return { directory, shas: buildRepository(directory, [first, ...commits]) };
}

const squash = (number, mergeCommit, title, body = '') => ({ number, mergeCommit, title, body, headRefName: `pr-${number}` });

async function plan(client, directory, state, inputs = {}) {
  const api = fakeGitHub(directory, structuredClone(state));
  const { usage, fetch } = countRequests(api.fetch);
  const warnings = [];
  const core = { setOutput() {}, info() {}, warning: message => warnings.push(message) };
  const github = await library.GitHub.create({ owner: 'org', repo: 'project', token: 't', defaultBranch: 'main', fetch });
  const history = client === 'git' && await History.open({ url: pathToFileURL(directory).href });
  try {
    if (history) readFromGit(github, history, library);
    const result = await release(github, library, { configFile: 'release-please-config.json',
      manifestFile: '.release-please-manifest.json', changelogHost: 'https://github.com', dryRun: true, ...inputs }, core);
    return { plan: result, usage, warnings, commitReads: api.requests.filter(name => name.startsWith('GET /commits/')).length };
  } finally {
    if (history) await history.close();
  }
}

async function comparePlans(directory, state) {
  const [stock, git] = [await plan('stock', directory, state), await plan('git', directory, state)];
  assert.deepEqual(git.plan, stock.plan);
  assert.equal(git.commitReads, 0);
  return { stock, git };
}

const bodies = ({ plan: { pullRequests } }) => pullRequests.map(({ body }) => body).join('\n');

test('every kind of commit leads to the stock release PRs, with no REST read per commit', async () => {
  const many = Object.fromEntries(Array.from({ length: 101 }, (_, index) => [`b/generated/${index}.txt`, `${index}\n`]));
  const { directory, shas } = repository([
    { message: 'feat: direct push to a', files: { 'a/one.txt': '1\n' } },
    { message: 'Merge pull request #4 from org/side\n\nfix: merged into b', files: { 'b/side.txt': '1\n' }, side: true },
    { message: 'fix: move b/lib to a (#5)', files: { 'b/lib.txt': null, 'a/lib.txt': 'one\ntwo\nthree\nfour\n' } },
    { message: 'fix: rename in a (#6)', files: { 'a/שלום.txt': 'hello\n', 'a/"quoted" name.txt': 'hello\n' } },
    { message: 'feat: many generated files (#7)', files: many },
    { message: 'fix: wrong text (#8)', files: { 'a/two.txt': '2\n' } },
    { message: 'docs: outside every package (#9)', files: { 'README.md': 'hi\n' } },
    { message: 'fix: main already had this (#10)', files: {} },
    { message: 'fix: rebased into a', files: { 'a/three.txt': '3\n' } },
    { message: 'fix: rebased into b', files: { 'b/three.txt': '3\n' } },
  ]);
  const { stock, git } = await comparePlans(directory, {
    releases: [{ tag: 'a-v1.0.0', sha: shas[0] }, { tag: 'b-v2.0.0', sha: shas[0] }],
    pullRequests: [
      squash(5, shas[3], 'fix: move b/lib to a'),
      squash(7, shas[5], 'feat: many generated files'),
      squash(8, shas[6], 'fix: wrong text', 'BEGIN_COMMIT_OVERRIDE\nfeat!: corrected text\nEND_COMMIT_OVERRIDE'),
      { ...squash(10, shas[8], 'fix: main already had this'), files: ['a/one.txt'] },
      { ...squash(11, shas[10], 'fix: rebased'), commits: [shas[9], shas[10]] },
    ],
  });

  assert.equal(git.plan.pullRequests.length, 2);
  assert.ok(stock.commitReads >= 4, 'the scenario must exercise the stock per-commit reads');
  assert.match(bodies(git), /corrected text/);
  assert.doesNotMatch(bodies(git), /wrong text|outside every package/);
  const [b, a] = git.plan.pullRequests.map(({ body }) => body);
  assert.match(b, /2\.1\.0[^]*merged into b/);
  assert.match(a, /main already had this/); // credited to the files its PR listed,
  assert.doesNotMatch(b, /main already had this/); // not to every package, as an empty commit is
  assert.match(a, /rebased into a/);
  assert.doesNotMatch(a, /rebased into b/);
});

test('an untagged component keeps the stock result, is reported, and stays cheap', async () => {
  // The last commit of the first page changes a: read without its parent, it would seem to change b too.
  const commits = Array.from({ length: 131 }, (_, index) => ({
    message: `fix: change ${index}`, files: { [`${index % 2 ? 'a' : 'b'}/value.txt`]: `${index}\n` },
  }));
  const { directory, shas } = repository(commits);
  const { stock, git } = await comparePlans(directory, { releases: [{ tag: 'a-v1.0.0', sha: shas[100] }] });

  assert.ok(stock.commitReads > 100);
  assert.ok(git.usage.graphql <= 5, `${git.usage.graphql} GraphQL requests`);
  assert.equal(git.warnings.length, 1);
  assert.match(git.warnings[0], /manifest version of: b \(2\.0\.0\)\./);
  assert.match(bodies(git), /change 0\b/); // all of b's history: nothing is known to be released
  assert.doesNotMatch(bodies(git), /change 1\b/); // a stops at its release
});

test('a tag without a release still ends the walk', async () => {
  const { directory, shas } = repository([
    { message: 'fix: released', files: { 'b/a.txt': '1\n' } }, { message: 'fix: pending', files: { 'b/a.txt': '2\n' } },
  ]);
  const git = gitIn(directory);
  git('tag', 'a-v1.0.0', shas[1]);
  git('-c', 'user.name=Dev', '-c', 'user.email=dev@example.com', 'tag', '-a', '-m', 'annotated', 'b-v2.0.0', shas[1]);
  const result = await plan('git', directory, {});
  assert.deepEqual(result.warnings, []);
  assert.match(bodies(result), /pending/);
  assert.doesNotMatch(bodies(result), /released/);
});

test('additional paths release a package without changing which commits it reports', async () => {
  const { directory, shas } = repository([
    { message: 'fix: shared code', files: { 'src/shared/x.py': '1\n' } },
    { message: 'fix: lookalike directory', files: { 'src/shared-other/x.py': '1\n' } },
  ]);
  const releases = [{ tag: 'a-v1.0.0', sha: shas[0] }, { tag: 'b-v2.0.0', sha: shas[0] }];
  const file = path.join(root, 'paths.json');
  const planWith = async paths => {
    fs.writeFileSync(file, JSON.stringify(paths));
    return plan('git', directory, { releases }, { additionalPathsFile: file });
  };
  assert.deepEqual((await planWith({})).plan.pullRequests, []);
  const routed = await planWith({ a: ['src/shared/**'], b: ['src/shared'] });
  assert.deepEqual(routed.plan.pullRequests.map(({ title }) => title), ['chore(main): release a 1.0.1']);
  assert.match(bodies(routed), /shared code/);
  assert.doesNotMatch(bodies(routed), /lookalike/);
  await assert.rejects(planWith({ a: ['src/*/x.py'] }), /unsupported pattern/);
  await assert.rejects(planWith({ a: 'src' }), /needs a list/);
});

test('files on another branch are readable: long release notes are stored on their own branch', async () => {
  const { directory, shas } = repository(['long notes\n', 'on main\n'].map(content => (
    { message: 'docs: notes', files: { 'release-notes.md': content } })));
  const branch = 'release-please--branches--main--release-notes';
  gitIn(directory)('update-ref', `refs/heads/${branch}`, shas[1]);
  const { fetch } = fakeGitHub(directory);
  const github = await library.GitHub.create({ owner: 'org', repo: 'project', token: 't', defaultBranch: 'main', fetch });
  const history = await History.open({ url: pathToFileURL(directory).href });
  try {
    readFromGit(github, history, library);
    assert.equal((await github.getFileContents('release-notes.md')).parsedContent, 'on main\n');
    assert.equal((await github.getFileContentsOnBranch('release-notes.md', branch)).parsedContent, 'long notes\n');
  } finally {
    await history.close();
  }
});

test('commit titles that look like HTML do not merge the notes of several packages', async () => {
  const titles = ['set code=&lt;CODE&gt; here', 'render `<code>` and `</details>` as text', 'plain R&D'];
  const changes = titles.map(title => `* ${title}\n`).join('');
  const section = (name, version) => `<details><summary>${name}: ${version}</summary>\n\n## ${version}\n\n${changes}* only ${name}\n</details>`;
  const body = `Release\n---\n\n\n${section('a', '1.1.0')}\n\n${section('b', '2.1.0')}\n\n---\nend`;
  const { directory, shas } = repository([
    { message: 'docs: notes', files: { 'release-notes.md': body } },
    { message: 'chore: release main (#3)', files: { 'release-please-config.json': JSON.stringify({ ...JSON.parse(CONFIG), 'separate-pull-requests': false }) } },
  ]);
  const branch = 'release-please--branches--main';
  gitIn(directory)('update-ref', `refs/heads/${branch}--release-notes`, shas[1]);
  const link = `https://github.com/org/project/blob/${branch}--release-notes/release-notes.md`;
  for (const text of [body, `This release is too large to preview in the pull request body. View the full release notes here: ${link}`]) {
    const { plan: { releases } } = await plan('git', directory, { pullRequests: [
      { ...squash(3, shas[2], 'chore: release main', text), headRefName: branch, labels: ['autorelease: pending'] }] });
    assert.deepEqual(releases.map(({ tag, notes }) => [tag, notes]), [['a-v1.1.0', 'a', '1.1.0'], ['b-v2.1.0', 'b', '2.1.0']]
      .map(([tag, name, version]) => [tag, `## ${version}\n\n* set code=<CODE> here\n${changes.split('\n').slice(1).join('\n')}* only ${name}`]));
  }
});

test('the clone is private to the run: no credential on disk, nothing left behind', async () => {
  const { directory } = repository([]);
  const history = await History.open({ url: pathToFileURL(directory).href });
  assert.equal(history.branch, 'main'); // the default branch, read without the API
  assert.doesNotMatch(fs.readFileSync(path.join(history.directory, 'config'), 'utf8'), /extraheader|authorization/i);
  await history.close();
  assert.equal(fs.existsSync(history.directory), false);
  await assert.rejects(History.open({ url: pathToFileURL(directory).href, branch: 'missing' }), /Branch missing does not exist/);
});

test('publishing a merged release PR sets the outputs later jobs read, per path', async () => {
  const { directory, shas } = repository([
    { message: 'chore(main): release b 2.0.0 (#3)', files: { 'b/version.txt': '2.0.0\n' } },
  ]);
  const { fetch } = fakeGitHub(directory, {
    releases: [{ tag: 'a-v1.0.0', sha: shas[0] }],
    pullRequests: [{ ...squash(3, shas[1], 'chore(main): release b 2.0.0',
      ':robot: I have created a release\n---\n\n\n## 2.0.0\n\n### Features\n\n* released text\n\n---\nend'),
    labels: ['autorelease: pending'], headRefName: 'release-please--branches--main--components--b' }],
  });
  const server = http.createServer(async (request, response) => {
    const body = Buffer.concat(await request.toArray()).toString();
    const { method, url } = request;
    try {
      const reply = await fetch(`http://localhost${url}`, { method, body: body || undefined });
      response.writeHead(reply.status, Object.fromEntries(reply.headers)).end(await reply.text());
    } catch (error) {
      response.writeHead(500).end(JSON.stringify({ message: error.message }));
    }
  });
  await new Promise(resolve => { server.listen(0, '127.0.0.1', resolve); });
  const outputs = path.join(root, 'outputs');
  fs.writeFileSync(outputs, '');
  const address = `http://127.0.0.1:${server.address().port}`;
  const child = spawn(process.execPath, ['-e', `require(${JSON.stringify(path.join(ACTION, 'run.cjs'))}).main()`], {
    env: { ...process.env, GITHUB_OUTPUT: outputs, GITHUB_SERVER_URL: pathToFileURL(path.resolve(directory, '../..')).href, INPUT_TOKEN: 'secret-token',
      'INPUT_REPO-URL': 'org/project', 'INPUT_GITHUB-API-URL': address, 'INPUT_GITHUB-GRAPHQL-URL': `${address}/graphql` },
  });
  let log = '';
  child.stdout.on('data', chunk => { log += chunk; });
  child.stderr.on('data', chunk => { log += chunk; });
  const status = await new Promise(resolve => { child.on('close', resolve); });
  server.close();
  assert.equal(status, 0, log);
  const written = fs.readFileSync(outputs, 'utf8');
  const value = name => new RegExp(`^${name}<<(ghadelimiter_\\S+)\\r?\\n([\\s\\S]*?)\\r?\\n\\1`, 'm').exec(written)?.[2];
  assert.equal(value('releases_created'), 'true');
  assert.equal(value('release_created'), undefined); // only a root package sets the plain name
  assert.equal(value('b--release_created'), 'true');
  assert.equal(value('b--tag_name'), 'b-v2.0.0');
  assert.equal(value('b--major'), '2');
  assert.equal(value('b--sha'), shas[1]);
  assert.match(value('b--body'), /released text/);
  assert.equal(value('paths_released'), '["b"]');
  assert.match(log, /GitHub API requests: \d+ REST, \d+ GraphQL\. REST quota left for this token's account: 4999/);
  assert.doesNotMatch(log, /secret-token/);
});
