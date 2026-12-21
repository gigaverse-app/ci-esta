const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const { execFile, spawn } = require('node:child_process');
const { promisify } = require('node:util');
const execute = promisify(execFile);

// Files the backend-common bump automation owns. A retag rewrites only the pin inside them.
const PIN_URL = 'github.com/gigaverse-app/backend-common.git';
const PIN_FILES = new Set(['uv.lock', 'pyproject.toml']);
const PIN_METADATA = 'backend-common-bump.json';
const SHA = /^[0-9a-f]{40}$/;

async function localObject(kind, sha) {
  if (!process.env.GITHUB_WORKSPACE || !SHA.test(sha)) return null;
  try {
    const { stdout } = await execute(process.platform === 'win32' ? 'python' : 'python3',
      ['-I', path.join(__dirname, 'local_git.py'), process.env.GITHUB_WORKSPACE, kind, sha],
      { timeout: 10000, maxBuffer: 16 * 1024 * 1024, windowsHide: true });
    return JSON.parse(stdout);
  } catch {
    // Optional transport: missing Python, shallow history and large objects keep the API path.
    return null;
  }
}

// Git objects are immutable. Keep promises only for this repository/client and
// this identity calculation, so concurrent readers share one request without
// carrying evidence or authentication across invocations.
function gitObjects(github, repo) {
  const pending = new Map();
  const read = (method, parameter, kind, sha) => {
    const key = `${method}:${sha}`;
    if (!pending.has(key)) {
      pending.set(key, localObject(kind, sha).then(async (local) =>
        local ?? (await github.rest.git[method]({ ...repo, [parameter]: sha })).data));
    }
    return pending.get(key);
  };
  return {
    commit: (sha) => read('getCommit', 'commit_sha', 'commit', sha),
    tree: (sha) => read('getTree', 'tree_sha', 'tree', sha),
    blob: async (sha) => {
      const data = await read('getBlob', 'file_sha', 'blob', sha);
      return Buffer.from(data.content, data.encoding === 'base64' ? 'base64' : 'utf8').toString('utf8');
    },
  };
}

// The one backend-common commit a consumer lock installs, or null when it pins none or several.
function pinnedCommit(lock) {
  const commits = new Set();
  for (const match of lock.matchAll(/backend-common\.git\?rev=[^"#\s]+#([0-9a-f]{40})/g)) commits.add(match[1]);
  return commits.size === 1 ? [...commits][0] : null;
}

// Spell every backend-common pin as the tree it installs. Only the rev name and commit, which
// a retag changes, are rewritten; any other byte stays and still distinguishes the tree.
function normalizePin(text, commit, pinnedTree) {
  return text
    .replace(/(backend-common\.git)\?rev=[^"#\s]+(?:#[0-9a-f]{40})?/g, `$1?tree=${pinnedTree}`)
    .replace(/(backend-common\.git"\s*,\s*)rev\s*=\s*"[^"]*"/g, `$1tree = "${pinnedTree}"`)
    .split(commit).join(pinnedTree);
}

function digest(lines) {
  return crypto.createHash('sha256').update(lines.join('\n')).digest('hex');
}

// A tree's content address with its pin files normalized: every other entry keeps its Git
// object id, so any change outside the pin's spelling changes the result.
async function normalizedTree(objects, treeSha, pin) {
  const listing = async (sha, rewrite) => {
    const data = await objects.tree(sha);
    if (data.truncated) throw new Error(`tree ${sha} is truncated`);
    // Promise.all preserves Git's listing order even when requests finish out of order.
    const lines = await Promise.all(data.tree.map(async (entry) =>
      `${entry.mode} ${entry.type} ${await rewrite(entry)} ${entry.path}`));
    return digest(lines);
  };
  const normalizedBlob = async (entry) =>
    digest([normalizePin(await objects.blob(entry.sha), pin.commit, pin.tree)]);
  return listing(treeSha, async (entry) => {
    if (entry.type === 'blob' && PIN_FILES.has(entry.path)) return normalizedBlob(entry);
    if (entry.type === 'tree' && entry.path === '.github') {
      return listing(entry.sha, async (child) =>
        child.type === 'blob' && child.path === PIN_METADATA ? normalizedBlob(child) : child.sha);
    }
    return entry.sha;
  });
}

// The pin a tree's lock installs, resolved to backend-common's tree through the shared client.
async function resolvePin(objects, sharedObjects, treeSha) {
  const data = await objects.tree(treeSha);
  const lock = data.tree.find((entry) => entry.path === 'uv.lock' && entry.type === 'blob');
  const commit = lock && pinnedCommit(await objects.blob(lock.sha));
  if (!commit) return null;
  const pinned = await sharedObjects.commit(commit);
  if (!SHA.test(pinned.tree?.sha || '')) throw new Error(`backend-common ${commit} has no tree`);
  return { commit, tree: pinned.tree.sha };
}

// What a lane tested: the merged tree, the base it merged into, and the head's tree. The head
// commit's own SHA is not an input to any verdict; its tree is (some jobs test the head).
// GitHub re-creates a PR's test-merge commit with a new SHA (gigaverse-backend#4957), and a
// retag moves only the backend-common pin between commits of one tree (#217's PR217 -> v217);
// neither changes a receipt. With `shared`, pins are spelled as the tree they install.
async function testedIdentity(github, shared, repo, mergeSha, core) {
  const objects = gitObjects(github, repo);
  const merge = await objects.commit(mergeSha);
  if (merge.parents?.length !== 2 || !merge.tree?.sha) throw new Error('Expected a two-parent PR merge');
  const [base, head] = merge.parents.map((parent) => parent.sha);
  const headCommit = await objects.commit(head);
  const exact = `tree ${merge.tree.sha} base ${base} head-tree ${headCommit.tree.sha}`;
  if (!shared) {
    core.warning('No dependency token: backend-common pins are compared exactly, so a retag re-runs every lane.');
    return exact;
  }
  try {
    const sharedObjects = gitObjects(shared, { owner: 'gigaverse-app', repo: 'backend-common' });
    const identity = await Promise.all(
      [['tree', merge.tree.sha], ['head-tree', headCommit.tree.sha]].map(async ([role, treeSha]) => {
        const pin = await resolvePin(objects, sharedObjects, treeSha);
        return `${role} ${pin ? `pin-normalized ${await normalizedTree(objects, treeSha, pin)}` : treeSha}`;
      }),
    );
    return `${identity[0]} base ${base} ${identity[1]}`;
  } catch (error) {
    core.warning(`Could not normalize backend-common pins (${error.message}); pins are compared exactly.`);
    return exact;
  }
}

// Inventory evidence deliberately excludes application code and the PR merge SHA.
// The consumer declares its build/scan inputs; shared tool bytes are added by validationReceipt.
async function inventoryIdentity(github, shared, repo, ref, paths) {
  if (!Array.isArray(paths) || !paths.length || paths.some((p) => typeof p !== 'string' || /[\\*?]/.test(p) || p.replace(/\/$/, '').split('/').some((part) => ['', '.', '..'].includes(part)))) {
    throw new Error('Inventory inputs must be nonempty repository-relative file or directory paths');
  }
  const objects = gitObjects(github, repo);
  const commit = await objects.commit(ref);
  const treeSha = commit.tree.sha;
  const cache = new Map();
  const listing = (sha) => {
    if (!cache.has(sha)) {
      cache.set(sha, Promise.resolve().then(async () => {
        const data = await objects.tree(sha);
        if (data.truncated) throw new Error(`tree ${sha} is truncated`);
        return data.tree;
      }));
    }
    return cache.get(sha);
  };
  const pinPromise = shared
    ? resolvePin(objects, gitObjects(shared, { owner: 'gigaverse-app', repo: 'backend-common' }), treeSha)
    : Promise.resolve(null);
  const uniquePaths = [...new Set(paths.map((p) => p.replace(/\/$/, '')))].sort();
  // Promise.all preserves sorted path order while fetching independent subtrees concurrently.
  const [pin, lines] = await Promise.all([
    pinPromise,
    Promise.all(uniquePaths.map(async (input) => {
      let tree = treeSha;
      let entry;
      const parts = input.split('/');
      for (let i = 0; i < parts.length; i++) {
        entry = (await listing(tree)).find((e) => e.path === parts[i]);
        if (!entry || (i < parts.length - 1 && entry.type !== 'tree')) { entry = null; break; }
        tree = entry.sha;
      }
      let value = entry?.sha || 'missing';
      if (entry?.type === 'blob' && PIN_FILES.has(input)) {
        const resolvedPin = await pinPromise;
        if (resolvedPin) {
          value = digest([normalizePin(await objects.blob(entry.sha), resolvedPin.commit, resolvedPin.tree)]);
        }
      }
      return `${input} ${entry?.mode || '-'} ${value}`;
    })),
  ]);
  void pin;
  return `inventory-v1 ${digest(lines)}`;
}

// Regular files under `directory`, relative and sorted, never opening a `__pycache__`. Python
// writes bytecode to a temporary name and renames it, so a concurrent import can remove an
// entry between listing it and reading it; a cache must not be listed, let alone read.
function sourceFiles(directory) {
  const files = [];
  const walk = (relative) => {
    for (const entry of fs.readdirSync(path.join(directory, relative), {withFileTypes: true})) {
      const child = path.join(relative, entry.name);
      if (entry.isDirectory() && entry.name !== '__pycache__') walk(child);
      else if (entry.isFile()) files.push(child);
    }
  };
  walk('');
  return files.sort();
}

// What a receipt claims: these consumer inputs, with this execution context, passed. Bump it
// whenever that meaning changes (what is hashed, or how proof is admitted), so receipts written
// under the old meaning stop matching. CI-esta's own files are deliberately not hashed: a CI-esta
// release does not make an earlier pass of the consumer's inputs untrue, and binding them threw
// away every adopter's proof each time `v1` moved, several times a day. What a run selected is
// already bound through the execution context.
const RECEIPT_FORMAT = 'ci-esta-receipt-v2';

function validationReceipt(testedIdentity, executionContext = '') {
  const hash = crypto.createHash('sha256').update(RECEIPT_FORMAT).update('\0').update(testedIdentity);
  if (executionContext !== '') {
    hash.update('\0execution-context-v1\0').update(JSON.stringify(executionContext)).update('\0');
  }
  return `Validated inputs ${hash.digest('hex')}`;
}

// A scan's proof does depend on CI-esta's own code: a new scanner or rule set must rescan
// unchanged inputs. Bind it to the downloaded shared implementation, not the spelling of the
// shared ref, which moves (PR<N>, v1).
function implementationReceipt(actionPath, testedIdentity) {
  const root = path.resolve(actionPath, '../..');
  const hash = crypto.createHash('sha256').update(testedIdentity);
  for (const directory of ['actions', '.github/workflows', 'scripts', 'src/ci_esta']) {
    if (!fs.existsSync(path.join(root, directory))) continue;
    for (const entry of sourceFiles(path.join(root, directory))) {
      const relative = `${directory}/${entry.split(path.sep).join('/')}`;
      hash.update(relative).update('\0').update(fs.readFileSync(path.join(root, relative))).update('\0');
    }
  }
  for (const manifest of ['pyproject.toml', 'uv.lock']) {
    const full = path.join(root, manifest);
    if (fs.existsSync(full)) hash.update(manifest).update('\0').update(fs.readFileSync(full)).update('\0');
  }
  return `Validated inputs ${hash.digest('hex')}`;
}

async function localInventoryMatches(targetSha, paths, candidateShas, { ignorePinFiles = false } = {}) {
  if (!process.env.GITHUB_WORKSPACE || !SHA.test(targetSha || '') || !Array.isArray(paths) || !paths.length) {
    return null;
  }
  const uniqueCandidates = [...new Set((candidateShas || []).filter((sha) => SHA.test(sha || '')))];
  if (!uniqueCandidates.length) return new Map();
  const payload = JSON.stringify({
    target_sha: targetSha,
    paths,
    ignore_paths: ignorePinFiles ? [...PIN_FILES] : [],
    candidates: uniqueCandidates,
  });
  return new Promise((resolve) => {
    let stdout = '';
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    const child = spawn(
      process.platform === 'win32' ? 'python' : 'python3',
      ['-I', path.join(__dirname, 'local_git.py'), process.env.GITHUB_WORKSPACE, 'match-inventory'],
      { stdio: ['pipe', 'pipe', 'ignore'], windowsHide: true },
    );
    const timer = setTimeout(() => {
      child.kill();
      finish(null);
    }, 10000);
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    child.on('error', () => { clearTimeout(timer); finish(null); });
    child.on('close', (code) => {
      clearTimeout(timer);
      if (code !== 0) return finish(null);
      try {
        const parsed = JSON.parse(stdout);
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return finish(null);
        return finish(new Map(Object.entries(parsed)));
      } catch {
        return finish(null);
      }
    });
    child.stdin.on('error', () => {});
    child.stdin.end(payload);
  });
}

module.exports = {
  testedIdentity,
  inventoryIdentity,
  validationReceipt,
  implementationReceipt,
  localInventoryMatches,
  RECEIPT_FORMAT,
};
