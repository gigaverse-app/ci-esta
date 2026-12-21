// The parts of Release Please's repository client that Git can answer. Reading one commit's files
// over REST costs one request per commit; a partial fetch over the Git protocol costs none.
const { execFile, spawn } = require('node:child_process');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { promisify } = require('node:util');

const PAGE_SIZE = 100; // GraphQL's maximum page

// Credentials travel in the environment: never in arguments, the remote URL or the config on disk.
function gitEnvironment({ url, token, proxy }) {
  const settings = [['credential.helper', ''], ['gc.auto', '0']];
  if (token) {
    const credentials = Buffer.from(`x-access-token:${token}`).toString('base64');
    settings.push([`http.${new URL(url).origin}/.extraheader`, `AUTHORIZATION: basic ${credentials}`]);
  }
  if (proxy) settings.push(['http.proxy', `http://${proxy}`]);
  const env = { GIT_TERMINAL_PROMPT: '0', GIT_CONFIG_COUNT: String(settings.length) };
  settings.forEach(([key, value], index) => {
    env[`GIT_CONFIG_KEY_${index}`] = key;
    env[`GIT_CONFIG_VALUE_${index}`] = value;
  });
  return env;
}

class History {
  constructor(directory, url) {
    this.directory = directory;
    this.url = url;
    this.depth = 0;
  }

  // Creates a private partial clone of one branch: commits and trees, with file contents on demand.
  // `head` pins an exact commit; by default the branch tip at the time of the call is used.
  static async open({ url, branch, head }) {
    const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'release-please-'));
    const history = new History(directory, url);
    try {
      await history.git('init', '--quiet', '--bare');
      await history.git('remote', 'add', 'origin', url);
      history.branch = branch ?? await history.defaultBranch();
      history.head = head ?? (await history.git('ls-remote', 'origin', `refs/heads/${history.branch}`)).split('\t')[0];
      if (!history.head) throw new Error(`Branch ${history.branch} does not exist in ${url}`);
      await history.deepen(1);
      await history.git('update-ref', `refs/heads/${history.branch}`, history.head);
      await history.git('symbolic-ref', 'HEAD', `refs/heads/${history.branch}`); // git log needs a HEAD that exists
      return history;
    } catch (error) {
      await history.close();
      throw error;
    }
  }

  async git(...args) {
    const { stdout } = await promisify(execFile)('git', args, { cwd: this.directory, maxBuffer: 2 ** 28 });
    return stdout;
  }

  async defaultBranch() {
    const match = /^ref: refs\/heads\/(\S+)\tHEAD$/m.exec(await this.git('ls-remote', '--symref', 'origin', 'HEAD'));
    if (!match) throw new Error(`Could not read the default branch of ${this.url}`);
    return match[1];
  }

  async deepen(depth) {
    if (depth <= this.depth) return;
    await this.git('fetch', '--quiet', '--no-tags', '--filter=blob:none', `--depth=${depth}`, 'origin', this.head);
    this.depth = depth;
  }

  // Files each commit changed against its first parent, as the REST commit endpoint reports them.
  // A merge must list its files: Release Please assigns a commit without files to every package.
  async changedFiles(shas) {
    const output = await new Promise((resolve, reject) => {
      const child = spawn('git', ['log', '--no-walk=unsorted', '--stdin', '--diff-merges=first-parent',
        '--find-renames', '--name-only', '-z', '--format=%x01%H'], { cwd: this.directory });
      const chunks = [];
      let errors = '';
      child.stdout.on('data', chunk => chunks.push(chunk));
      child.stderr.on('data', chunk => { errors += chunk; });
      child.on('error', reject);
      child.on('close', code => (code === 0
        ? resolve(Buffer.concat(chunks).toString('utf8'))
        : reject(new Error(`Could not list changed files: ${errors.trim()}`))));
      child.stdin.end(`${shas.join('\n')}\n`);
    });
    const changed = new Map(output.split('\x01').slice(1).map(record => {
      const [sha, ...files] = record.split('\0'); // Git puts a newline before the first name.
      return [sha, files.map((file, index) => (index === 0 ? file.replace(/^\n/, '') : file)).filter(Boolean)];
    }));
    const missing = shas.find(sha => !changed.has(sha));
    if (missing) throw new Error(`Git returned no file list for commit ${missing}`);
    return changed;
  }

  // Read when asked, not at startup: publishing a release earlier in the run can create a tag.
  async tags() {
    const tags = new Map();
    for (const line of (await this.git('ls-remote', '--tags', 'origin')).split('\n').filter(Boolean)) {
      const [sha, ref] = line.split('\t');
      // An annotated tag is followed by its commit as `<tag>^{}`.
      tags.set(ref.replace('refs/tags/', '').replace(/\^\{\}$/, ''), sha);
    }
    return [...tags].map(([name, sha]) => ({ name, sha }));
  }

  async close() {
    await fs.rm(this.directory, { recursive: true, force: true, maxRetries: 3 });
  }
}

// Release Please's own query, without its two costly connections (PR files and labels). PR text
// stays: BEGIN_COMMIT_OVERRIDE in a PR body replaces the commit message.
const COMMITS_QUERY = `query commitsWithPullRequests($owner: String!, $repo: String!, $head: GitObjectID!, $num: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    object(oid: $head) {
      ... on Commit {
        history(first: $num, after: $cursor) {
          nodes {
            sha: oid
            message
            author { name email user { login } }
            associatedPullRequests(first: 10) {
              nodes { number title body changedFiles baseRefName headRefName mergeCommit { oid } }
            }
          }
          pageInfo { hasNextPage endCursor }
        }
      }
    }
  }
}`;

// The pull request whose merge created this commit. A rebase merge of several commits points at the
// last of them only, so there each commit has to speak for itself.
function mergedPullRequest({ sha, associatedPullRequests }, page) {
  const merged = ({ mergeCommit }) => mergeCommit?.oid === sha;
  const commits = page.filter(node => node.associatedPullRequests.nodes.some(merged)).length;
  return commits === 1 ? associatedPullRequests.nodes.find(merged) : undefined;
}

// Release Please credits a merged PR with up to 100 files from the PR, not from its commit. The two
// differ when main already had one of the changes. An empty commit would even count for every package.
async function readPullRequestFiles(github, pullRequests) {
  if (pullRequests.length === 0) return new Map();
  const fields = pullRequests.map(({ number }) => `pr${number}: pullRequest(number: ${number}) { files(first: 100) { nodes { path } } }`);
  const { repository } = await github.graphqlRequest({
    query: `query pullRequestFiles($owner: String!, $repo: String!) { repository(owner: $owner, name: $repo) { ${fields.join(' ')} } }`,
    owner: github.repository.owner,
    repo: github.repository.repo,
  });
  return new Map(pullRequests.map(({ number }) => [number, repository[`pr${number}`].files.nodes.map(({ path: file }) => file)]));
}

function toCommit({ sha, message, author, associatedPullRequests }, merged, files) {
  const pullRequest = merged ?? associatedPullRequests.nodes[0];
  return {
    sha,
    message,
    files,
    author: author ? { name: author.name || 'Unknown', email: author.email, username: author.user?.login } : undefined,
    ...(pullRequest && {
      pullRequest: {
        sha,
        number: pullRequest.number,
        title: pullRequest.title,
        body: pullRequest.body,
        baseBranchName: pullRequest.baseRefName,
        headBranchName: pullRequest.headRefName,
        mergeCommitOid: pullRequest.mergeCommit?.oid,
        labels: [],
        files,
      },
    }),
  };
}

// Answers the read half of Release Please's Scm interface from Git. Every write, and every read of
// releases, pull requests and labels, remains the stock client's.
function readFromGit(github, history, { LocalGitHub }) {
  // Release Please scans up to 200 closed pull requests three times a run, 30 per request.
  github.getGitHubApi().octokit.hook.before('request', options => {
    if (options.method === 'GET' && /\/pulls\?(?!.*per_page)/.test(options.url)) options.url += '&per_page=100';
  });
  const local = new LocalGitHub(github.repository, github.getGitHubApi(), history.directory);
  for (const method of ['getFileContentsOnBranch', 'findFilesByFilenameAndRef', 'findFilesByGlobAndRef',
    'findFilesByExtensionAndRef']) {
    github[method] = local[method].bind(local);
  }
  github.tagIterator = async function* tagIterator({ maxResults = Infinity } = {}) {
    yield* (await history.tags()).slice(0, maxResults);
  };
  github.mergeCommitIterator = async function* mergeCommitIterator(branch, { maxResults = Infinity } = {}) {
    if (branch !== history.branch) throw new Error(`History of ${branch} was not fetched; only ${history.branch} was`);
    let cursor;
    for (let seen = 0; seen < maxResults;) {
      const response = await github.graphqlRequest({
        query: COMMITS_QUERY,
        owner: github.repository.owner,
        repo: github.repository.repo,
        head: history.head,
        cursor,
        num: Math.min(PAGE_SIZE, maxResults - seen),
      });
      const { nodes, pageInfo } = response.repository.object.history;
      // A commit cannot be further from the tip than its position in the log. Its parent is one more.
      await history.deepen(seen + nodes.length + 1);
      const files = await history.changedFiles(nodes.map(({ sha }) => sha));
      const merged = new Map(nodes.map(node => [node.sha, mergedPullRequest(node, nodes)]));
      const differing = [...merged].filter(([sha, pull]) => pull?.changedFiles <= 100 && pull.changedFiles !== files.get(sha).length);
      const pullRequestFiles = await readPullRequestFiles(github, differing.map(([, pull]) => pull));
      for (const node of nodes) {
        const pullRequest = merged.get(node.sha);
        yield toCommit(node, pullRequest, pullRequestFiles.get(pullRequest?.number) ?? files.get(node.sha));
      }
      seen += nodes.length;
      if (!pageInfo.hasNextPage) return;
      cursor = pageInfo.endCursor;
    }
  };
  return github;
}

module.exports = { History, gitEnvironment, readFromGit };
