// A GitHub API over a real Git repository, for comparing Release Please clients. History, trees,
// files and tags come from Git, so both clients see one truth; only PRs and releases are declared.
const { execFileSync } = require('node:child_process');

const PAGE = 30;

function gitIn(directory) {
  return (...args) => execFileSync('git', args, { cwd: directory, encoding: 'utf8', maxBuffer: 2 ** 26 });
}

// Builds a bare repository from [{message, files: {path: content|null}, side}] with one fast-import.
// A `side` change set lands through a merge commit instead of directly.
function buildRepository(directory, commits) {
  const git = gitIn(directory);
  git('init', '--quiet', '--bare', '--initial-branch=main');
  git('config', 'uploadpack.allowFilter', 'true');
  git('config', 'uploadpack.allowAnySHA1InWant', 'true');
  let mark = 0;
  let time = 1700000000;
  const stream = [];
  const data = text => `data ${Buffer.byteLength(text)}\n${text}\n`;
  const write = (ref, message, files, parents = []) => {
    mark += 1;
    time += 60;
    stream.push(`commit ${ref}\nmark :${mark}\ncommitter Dev <dev@example.com> ${time} +0000\n${data(message)}`);
    if (parents.length > 0) stream.push(`from :${parents[0]}\n`);
    if (parents.length > 1) stream.push(`merge :${parents[1]}\n`);
    for (const [file, content] of Object.entries(files)) {
      stream.push(content === null ? `D ${file}\n` : `M 100644 inline ${file}\n${data(content)}`);
    }
    return mark;
  };
  let tip;
  for (const { message, files, side } of commits) {
    const base = tip ? [tip] : [];
    if (side) {
      const branch = write('refs/heads/side', 'work in progress', files, base);
      tip = write('refs/heads/main', message, files, [tip, branch]);
    } else {
      tip = write('refs/heads/main', message, files, base);
    }
  }
  // Windows Git refuses quotes in names by default; the test needs them.
  execFileSync('git', ['-c', 'core.protectNTFS=false', 'fast-import', '--quiet', '--force'], { cwd: directory, input: stream.join('') });
  git('update-ref', '-d', 'refs/heads/side');
  return git('log', '--first-parent', '--reverse', '--format=%H', 'main').trim().split('\n');
}

// `pullRequests` hold {number, title, body, labels, headRefName, mergeCommit, state}, and optionally
// `commits` for a rebase merge of several, or `files` when the PR listed more than its commit changed.
function fakeGitHub(directory, { pullRequests = [], releases = [] } = {}) {
  const git = gitIn(directory);
  const requests = [];
  const changed = sha => git('-c', 'core.quotePath=false', 'show', '--diff-merges=first-parent', '--find-renames',
    '--name-only', '--format=', sha).trim().split('\n').filter(Boolean);
  const restPull = pull => ({
    number: pull.number, title: pull.title, body: pull.body, labels: (pull.labels ?? []).map(name => ({ name })),
    head: { ref: pull.headRefName }, base: { ref: 'main' }, merged_at: pull.mergeCommit ? '2026-01-01T00:00:00Z' : null,
    merge_commit_sha: pull.mergeCommit, html_url: `https://github.com/org/project/pull/${pull.number}`,
  });

  const filesOf = pull => pull.files ?? (pull.commits ?? [pull.mergeCommit]).flatMap(changed);

  function graphql({ query, variables: { num, cursor } }) {
    if (query.includes('pullRequestFiles')) {
      const numbers = [...query.matchAll(/pullRequest\(number: (\d+)\)/g)].map(match => Number(match[1]));
      return { repository: Object.fromEntries(numbers.map(number => [`pr${number}`, {
        files: { nodes: filesOf(pullRequests.find(pull => pull.number === number)).map(path => ({ path })) },
      }])) };
    }
    if (query.includes('releases(')) {
      const nodes = releases.map(({ tag, sha }) => ({
        name: tag, tag: { name: tag }, tagCommit: { oid: sha }, url: '', description: '', isDraft: false,
      }));
      return { repository: { releases: { nodes, pageInfo: { hasNextPage: false } } } };
    }
    const shas = git('log', '--format=%H', 'main').trim().split('\n');
    const start = Number(cursor ?? 0);
    const nodes = shas.slice(start, start + num).map(sha => ({
      sha,
      message: git('log', '-1', '--format=%B', sha).trim(),
      author: { name: 'Dev', email: 'dev@example.com', user: { login: 'dev' } },
      associatedPullRequests: {
        nodes: pullRequests.filter(({ mergeCommit, commits = [mergeCommit] }) => commits.includes(sha)).map(pull => {
          const files = filesOf(pull);
          return {
            number: pull.number, title: pull.title, body: pull.body, baseRefName: 'main', headRefName: pull.headRefName,
            labels: { nodes: (pull.labels ?? []).map(name => ({ name })) }, mergeCommit: { oid: pull.mergeCommit },
            changedFiles: files.length,
            files: { nodes: files.slice(0, 100).map(path => ({ path })), pageInfo: { hasNextPage: files.length > 100 } },
          };
        }),
      },
    }));
    const history = { nodes, pageInfo: { hasNextPage: start + num < shas.length, endCursor: String(start + num) } };
    return { repository: { ref: { target: { history } }, object: { history } } };
  }

  function rest(method, url, body) {
    const route = url.pathname.replace('/repos/org/project', '');
    const [, kind, value] = /^\/(git\/trees|git\/blobs|commits)\/(.+)$/.exec(route) ?? [];
    if (method === 'POST' && route === '/releases') {
      releases.push({ tag: body.tag_name, sha: body.target_commitish });
      return { id: releases.length, tag_name: body.tag_name, target_commitish: body.target_commitish, name: body.name,
        body: body.body, draft: body.draft, html_url: `https://github.com/org/project/releases/${body.tag_name}`, upload_url: 'upload' };
    }
    if (method === 'POST' && /^\/issues\/\d+\/(comments|labels)$/.test(route)) return { html_url: '' };
    if (method === 'DELETE' && /^\/issues\/\d+\/labels\//.test(route)) return [];
    if (method !== 'GET') throw new Error(`Unexpected write: ${method} ${route}`);
    if (kind === 'git/trees') {
      const tree = git('ls-tree', '-r', '-t', '-z', value).split('\0').filter(Boolean).map(line => {
        const [info, path] = line.split('\t');
        const [mode, type, sha] = info.split(' ');
        return { mode, type, sha, path };
      });
      return { sha: value, tree, truncated: false };
    }
    if (kind === 'git/blobs') {
      return { sha: value, encoding: 'base64', content: Buffer.from(git('cat-file', 'blob', value)).toString('base64') };
    }
    if (kind === 'commits') return { sha: value, files: changed(value).map(filename => ({ filename })) };
    if (route === '/tags') {
      return git('for-each-ref', 'refs/tags', '--format=%(refname:short) %(objectname)').trim().split('\n').filter(Boolean)
        .map(line => ({ name: line.split(' ')[0], commit: { sha: line.split(' ')[1] } }));
    }
    if (route === '/pulls') {
      const size = Number(url.searchParams.get('per_page') ?? PAGE);
      return pullRequests.filter(({ state = 'closed' }) => state === url.searchParams.get('state')).slice(0, size).map(restPull);
    }
    throw new Error(`Unexpected request: ${method} ${route}`);
  }

  async function respond(address, { method = 'GET', body } = {}) {
    const url = new URL(address);
    const payload = body && JSON.parse(body);
    const isGraphql = url.pathname.endsWith('/graphql');
    requests.push(isGraphql ? 'graphql' : `${method} ${url.pathname.replace('/repos/org/project', '')}`);
    const result = isGraphql ? { data: graphql(payload) } : rest(method, url, payload);
    return new Response(JSON.stringify(result), {
      headers: { 'content-type': 'application/json; charset=utf-8', 'x-ratelimit-remaining': '4999' },
    });
  }

  return { requests, releases, fetch: respond };
}

module.exports = { buildRepository, fakeGitHub, gitIn };
