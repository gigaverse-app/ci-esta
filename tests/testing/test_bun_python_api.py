"""Native Python consumers use the same Git admission and execution contracts."""

import fnmatch
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from ci_esta.testing.bun.execution import run_bun_tests
from ci_esta.testing.bun.models import RunRequest, SelectionRequest
from ci_esta.testing.bun.selection import plan_affected_tests, read_test_selection
from ci_esta.testing.junit import plan_failure_canary
from ci_esta.testing.report_dialects import DIALECTS


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "test@example.test")
    git("config", "user.name", "Test")
    (root / "src").mkdir()
    (root / "src/value.ts").write_text("export const value = 1;")
    (root / "src/value.test.ts").write_text(
        "import {test,expect} from 'bun:test'; import {value} from './value'; test('value',()=>expect(value).toBe(1));")
    (root / "policy.json").write_text(json.dumps({
        "schema_version": "ci-esta/bun-policy/v1", "scopedRoots": ["src/"], "runtimeRoots": ["src/"],
        "sourceExtensions": [".ts"], "unaffectedPaths": ["README.md"], "unaffectedRoots": ["docs/"],
        "reviewedReaders": {},
    }))
    git("add", ".")
    git("commit", "-qm", "initial")
    return root, git, git("rev-parse", "HEAD")


@pytest.mark.parametrize("path,content,mode", [
    ("README.md", "docs", "none"),
    ("src/value.ts", "export const value = 2;", "scoped"),
    ("package.json", "{}", "full"),
])
def test_python_api_selects_from_real_git_inputs(repository, tmp_path, path, content, mode):
    root, git, base = repository
    (root / path).write_text(content)
    git("add", ".")
    git("commit", "-qm", "change")
    request = SelectionRequest(cwd=root, base=base, policy_file="policy.json")
    plan = plan_affected_tests(request)
    assert plan.mode == mode
    assert not plan.fallback
    saved = tmp_path / "plan.json"
    saved.write_text(plan.model_dump_json(by_alias=True))
    assert read_test_selection(saved, request).mode == mode
    assert plan_affected_tests(request.model_copy(update={"full": True})).mode == "full"
    if mode != "full":
        (root / "src/value.ts").write_text("export const uncommitted = true;")
        assert read_test_selection(saved, request).fallback


# gv:test-dependency: examples/bun-tests/workflow.yml
@pytest.mark.skipif(shutil.which("bun") is None, reason="native Bun execution runs in the required Runtime contracts job")
def test_python_executor_retains_a_real_bun_failure(repository, tmp_path):
    version = subprocess.run(["bun", "--version"], capture_output=True, text=True, check=True).stdout.strip()
    if tuple(map(int, version.split("."))) < (1, 4, 2):
        pytest.skip("requires Bun >=1.4.2; required Runtime contracts job installs it")
    root, git, base = repository
    (root / "src/value.ts").write_text("export const value = 2;")
    git("add", ".")
    git("commit", "-qm", "break")
    inventory = tmp_path / "inventory.json"
    inventory.write_text(json.dumps({"schema_version": "ci-esta/bun-inventory/v1",
                                     "files": ["src/value.test.ts"], "alwaysRunFiles": []}))
    result = run_bun_tests(RunRequest(cwd=root, base=base, inventory_file=str(inventory),
                                     policy_file="policy.json", output_directory=tmp_path / "bun-test-selection"))
    assert result.mode == "scoped"
    assert result.exit_code != 0
    assert result.executed_files == ["src/value.test.ts"]

    # Exercise the example's artifact boundary with the JUnit that Bun actually wrote.
    workflow = Path(__file__).resolve().parents[2] / "examples/bun-tests/workflow.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["tests"]["steps"]
    resolver = next(step for step in steps if "/resolve-previous-failures@" in step.get("uses", ""))
    upload = next(step["with"] for step in steps if "/upload-artifact@" in step.get("uses", "")
                  and fnmatch.fnmatchcase(step["with"]["name"], resolver["with"]["artifact-pattern"]))
    retained = [file for pattern in upload["path"].splitlines()
                for file in tmp_path.glob(pattern.removeprefix("${{ runner.temp }}/"))]
    assert plan_failure_canary([file for file in retained if file.suffix == ".xml"],
                               working_directory=root, dialect=DIALECTS["bun"]).selected_files == result.executed_files


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
def test_preloads_and_history_preserve_fresh_execution(repository, tmp_path):
    root, git, base = repository
    (root / 'setup.ts').write_text('globalThis.ready = 42;')
    (root / 'src/value.test.ts').write_text(
        "import {test,expect} from 'bun:test'; test('preload',()=>expect(globalThis.ready).toBe(42));")
    git('add', '.')
    git('commit', '-qm', 'preload fixture')
    inventory = tmp_path / 'inventory.json'
    inventory.write_text(json.dumps({'schema_version':'ci-esta/bun-inventory/v1',
                                    'files':['src/value.test.ts'], 'alwaysRunFiles':[]}))
    history = tmp_path / 'history.json'
    history.write_text(json.dumps({'files': {'src/value.test.ts': 100, 'src/old.test.ts': 500}}))
    result = run_bun_tests(RunRequest(cwd=root, base=base, full=True, inventory_file=str(inventory),
        policy_file='policy.json', output_directory=tmp_path / 'execution',
        preloads=['setup.ts'], timing_history=str(history)))
    assert result.exit_code == 0
    assert result.executed_files == ['src/value.test.ts']
    learned = json.loads(history.read_text())['files']
    assert set(learned) == {'src/value.test.ts'}
    assert learned['src/value.test.ts'] >= 0


def test_learned_batches_balance_whole_files():
    from ci_esta.testing.bun.execution import balanced_batches
    assert balanced_batches(['a', 'b', 'c', 'd'], 2, {'a': 9, 'b': 8, 'c': 2, 'd': 1}) == [['a', 'd'], ['b', 'c']]


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
@pytest.mark.parametrize('reader', [
    "import {readFileSync} from 'node:fs'; export const value = Number(readFileSync(new URL('./input.ts', import.meta.url), 'utf8'));",
    "const name = './input'; export const {value} = await import(name);",
])
@pytest.mark.parametrize('declared', [False, True])
def test_portable_readers_retain_source_only_regressions(repository, tmp_path, reader, declared):
    root, git, _ = repository
    content = "1" if 'readFileSync' in reader else 'export const value = 1;'
    (root / 'src/input.ts').write_text(content)
    (root / 'src/value.ts').write_text(reader)
    (root / 'src/unrelated.test.ts').write_text("import {test} from 'bun:test'; test('unrelated',()=>{});")
    if declared:
        kind = 'content' if 'readFileSync' in reader else 'import'
        (root / 'src/value.ts.gv-dependency.yaml').write_text(
            f'dependencies:\n  - inputs: [input.ts]\n    kind: {kind}\n')
    git('add', '.')
    git('commit', '-qm', 'reader')
    base = git('rev-parse', 'HEAD')
    (root / 'src/input.ts').write_text(content.replace('1', '0'))
    git('add', '.')
    git('commit', '-qm', 'break reader input')
    inventory = tmp_path / 'inventory.json'
    files = ['src/unrelated.test.ts', 'src/value.test.ts']
    inventory.write_text(json.dumps({'schema_version': 'ci-esta/bun-inventory/v1', 'files': files,
                                     'alwaysRunFiles': []}))
    result = run_bun_tests(RunRequest(cwd=root, base=base, inventory_file=str(inventory),
                                     output_directory=tmp_path / 'execution'))
    assert result.mode == ('scoped' if declared else 'full')
    assert result.fallback is not declared
    assert result.executed_files == (['src/value.test.ts'] if declared else files)
    assert result.exit_code != 0

@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
def test_history_never_proves_unchanged_files_or_learns_failures(repository, tmp_path):
    root, git, base = repository
    (root / 'src/other.test.ts').write_text("import {test} from 'bun:test'; test('other',()=>{});")
    git('add', '.')
    git('commit', '-qm', 'other test')
    base = git('rev-parse', 'HEAD')
    (root / 'src/value.ts').write_text('export const value = 2;')
    git('add', '.')
    git('commit', '-qm', 'failing affected test')
    inventory = tmp_path / 'inventory.json'
    inventory.write_text(json.dumps({'schema_version':'ci-esta/bun-inventory/v1',
        'files':['src/value.test.ts','src/other.test.ts'], 'alwaysRunFiles':[]}))
    history = tmp_path / 'history.json'
    original = json.dumps({'files':{'src/value.test.ts':9,'src/other.test.ts':99}})
    history.write_text(original)
    result = run_bun_tests(RunRequest(cwd=root, base=base, inventory_file=str(inventory),
        policy_file='policy.json', output_directory=tmp_path/'execution', timing_history=str(history), shards=2))
    assert result.mode == 'scoped'
    assert result.exit_code != 0
    assert result.executed_files == ['src/value.test.ts']
    assert history.read_text() == original


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
@pytest.mark.parametrize('directory_manifest', [False, True])
def test_shared_declarations_select_and_execute_only_the_bun_reader(repository, tmp_path, directory_manifest):
    """A non-import input reaches its reader through pytest-selective's real format."""
    from ci_esta.testing.bun.graph import test_inputs

    root, git, _ = repository
    (root / 'fixtures').mkdir()
    (root / 'fixtures/value.txt').write_text('one')
    (root / 'src/value.ts').write_text(
        "import {readFileSync} from 'node:fs'; "
        "export const value = readFileSync(new URL('../fixtures/value.txt', import.meta.url), 'utf8');")
    (root / 'src/value.test.ts').write_text(
        "import {test,expect} from 'bun:test'; import {value} from './value'; test('read',()=>expect(value).toBeTruthy());")
    (root / 'src/other.test.ts').write_text("import {test} from 'bun:test'; test('unrelated',()=>{});")
    manifest = 'src/.gv-dependencies.yaml' if directory_manifest else 'src/value.ts.gv-dependency.yaml'
    (root / manifest).write_text(
        'dependencies:\n  - inputs: ["//fixtures/*.txt"]\n    kind: content\n'
        + ('    readers: ["value.ts"]\n' if directory_manifest else ''))
    git('add', '.')
    git('commit', '-qm', 'declared reader')
    base = git('rev-parse', 'HEAD')
    (root / 'fixtures/value.txt').write_text('two')
    git('add', '.')
    git('commit', '-qm', 'change content')
    files = git('ls-files').splitlines()
    graph = test_inputs(root, ['src/value.test.ts', 'src/other.test.ts'], 'bun', set(files))
    assert 'fixtures/value.txt' in graph['src/value.test.ts']
    assert 'fixtures/value.txt' not in graph['src/other.test.ts']
    inventory = tmp_path / 'inventory.json'
    inventory.write_text(json.dumps({'schema_version': 'ci-esta/bun-inventory/v1',
                                    'files': ['src/value.test.ts', 'src/other.test.ts'], 'alwaysRunFiles': []}))
    result = run_bun_tests(RunRequest(cwd=root, base=base, inventory_file=str(inventory),
                                    output_directory=tmp_path / 'execution', args=['--isolate']))
    assert result.mode == 'scoped' and not result.fallback
    assert result.exit_code == 0 and result.complete
    assert result.executed_files == ['src/value.test.ts']


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
def test_invalid_shared_declaration_fails_instead_of_becoming_a_successful_fallback(repository):
    from selective_deps import DependencyDeclarationError

    root, git, base = repository
    (root / 'src/value.ts.gv-dependency.yaml').write_text('dependencies:\n  - inputs: ["//missing.txt"]\n')
    git('add', '.')
    git('commit', '-qm', 'invalid declaration')
    with pytest.raises(DependencyDeclarationError, match='matches no tracked files'):
        plan_affected_tests(SelectionRequest(cwd=root, base=base))


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
@pytest.mark.parametrize('kind,selected', [('content', []), ('import', ['src/reader.test.ts'])])
def test_portable_content_edges_do_not_follow_the_read_files_imports(repository, kind, selected):
    root, git, _ = repository
    (root / 'src/leaf.ts').write_text('export const leaf = 1;')
    (root / 'src/value.ts').write_text("export {leaf as value} from './leaf';")
    (root / 'src/reader.test.ts').write_text("import {test} from 'bun:test'; test('reader',()=>{});")
    (root / 'src/reader.test.ts.gv-dependency.yaml').write_text(
        f'dependencies:\n  - inputs: [value.ts]\n    kind: {kind}\n')
    git('add', '.')
    git('commit', '-qm', 'content and import fixture')
    base = git('rev-parse', 'HEAD')
    (root / 'src/leaf.ts').write_text('export const leaf = 2;')
    git('add', '.')
    git('commit', '-qm', 'change transitive import')
    plan = plan_affected_tests(SelectionRequest(cwd=root, base=base, test_files=['src/reader.test.ts']))
    assert not plan.fallback
    assert plan.selected_files == selected


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
def test_declared_preload_dependencies_expand_the_full_suite(repository):
    root, git, _ = repository
    (root / 'setup.ts').write_text("import './src/value';")
    git('add', '.')
    git('commit', '-qm', 'preload')
    base = git('rev-parse', 'HEAD')
    (root / 'src/value.ts').write_text('export const value = 2;')
    git('add', '.')
    git('commit', '-qm', 'change preload dependency')
    plan = plan_affected_tests(SelectionRequest(cwd=root, base=base, preloads=['setup.ts']))
    assert plan.mode == 'full' and 'preload' in plan.reason


@pytest.mark.parametrize('source,opaque', [
    ("import {mkdtempSync, writeFileSync, rmSync} from 'node:fs'; writeFileSync('out.json', '{}');", False),
    ("import * as fs from 'node:fs/promises'; await fs.appendFile(process.env.GITHUB_OUTPUT, 'x');", False),
    ("import {readFileSync} from 'node:fs'; readFileSync('data.json');", True),
    ("import {existsSync} from 'node:fs'; existsSync('data.json');", True),
    ("import {copyFileSync} from 'node:fs'; copyFileSync('a', 'b');", True),
    ("import {stat} from 'node:fs/promises'; await stat('data.json');", True),
    ("import fs from 'node:fs'; await fs.promises.access('data.json');", True),
    ("const token = session.access; watch(signal, onChange); if (flags.exists) stat(value);", False),
    ("const files = new Bun.Glob('*.json').scanSync('.');", True),
    ("import {spawnSync} from 'node:child_process'; spawnSync('node', [new URL('./run.mjs', import.meta.url)]);", True),
    ("const script = fileURLToPath(new URL('run.sh', import.meta.url));", True),
    ("if (process.argv[1] === fileURLToPath(import.meta.url)) main();", False),
    ("import {join} from 'node:path'; Bun.spawn(['bun', join(import.meta.dir, 'run.ts')]);", True),
    ("const run = require('path').join(__dirname, 'run.js');", True),
    ("import * as files from 'node:fs/promises'; await files.stat('data.json');", True),
    ("import nodeFs from 'node:fs'; nodeFs.promises.access('data.json');", True),
    ("const { access } = require('node:fs/promises'); await access('data.json');", True),
    ("const { stat: inspect } = await import('node:fs/promises'); await inspect('data.json');", True),
    ("import {promises as disk} from 'node:fs'; await disk.open('data.json');", True),
    ("import * as files from 'node:fs/promises'; await files.writeFile('out.json', '{}');", False),
    ("const handle = openSync('data.json', 'r');", True),
    ("const path = import.meta.resolve('./fixture.json');", True),
    ("const path = require.resolve('./fixture.json');", True),
    ("const worker = new Worker('./detector.worker.ts');", True),
    ("const socket = server.open(); dialog.open('x');", False),
    ("// Direct import (not the barrel) keeps the chunk small.\nimport {a} from './a';", False),
    ("/* A library declares it at import (through codegen) */ export const view = 1;", False),
    ("const retries = 2; // readFileSync('data.json') was removed", False),
    ("Bun/* rationale */.file('data.json')", True),
    ("const text = `line one\n// still quoted`; readFileSync('data.json')", True),
    (r"""const text = 'escaped\'// marker'; Bun.file('data.json')""", True),
    ("/* unfinished comment with readFileSync('data.json')", False),
    ("const url = 'https://example.test'; readFileSync('data.json');", True),
    ("const text = `// not a comment ${1}`; const { value } = await import(name);", True),
    ("const pattern = /\"/; readFileSync('data.json');", True),
])
def test_only_reads_and_module_relative_paths_need_a_declaration(source, opaque):
    from ci_esta.testing.bun.readers import names_untracked_inputs
    assert names_untracked_inputs(source) is opaque


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
def test_a_write_only_helper_keeps_selection_without_a_declaration(repository):
    root, git, _ = repository
    (root / 'src/report.ts').write_text(
        "import {writeFileSync} from 'node:fs'; export const report = (v: number) => writeFileSync('out.json', String(v));")
    (root / 'src/report.test.ts').write_text(
        "import {test} from 'bun:test'; import {report} from './report'; test('report',()=>report(1));")
    git('add', '.')
    git('commit', '-qm', 'write-only helper')
    base = git('rev-parse', 'HEAD')
    (root / 'src/report.ts').write_text((root / 'src/report.ts').read_text() + '\n')
    git('add', '.')
    git('commit', '-qm', 'touch helper')
    plan = plan_affected_tests(SelectionRequest(cwd=root, base=base,
                                                test_files=['src/report.test.ts', 'src/value.test.ts']))
    assert not plan.fallback
    assert plan.selected_files == ['src/report.test.ts']


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
@pytest.mark.parametrize('declared', [False, True])
def test_a_test_running_its_sibling_script_needs_an_import_declaration(repository, declared):
    root, git, _ = repository
    (root / 'src/leaf.ts').write_text('export const leaf = 1;')
    (root / 'src/run.ts').write_text("import {leaf} from './leaf'; console.log(leaf);")
    (root / 'src/run.test.ts').write_text(
        "import {test} from 'bun:test'; "
        "test('run',()=>{Bun.spawnSync(['bun', new URL('./run.ts', import.meta.url).pathname]);});")
    if declared:
        (root / 'src/run.test.ts.gv-dependency.yaml').write_text(
            'dependencies:\n  - inputs: ["run.ts"]\n    kind: import\n')
    git('add', '.')
    git('commit', '-qm', 'subprocess test')
    base = git('rev-parse', 'HEAD')
    (root / 'src/leaf.ts').write_text('export const leaf = 2;')
    git('add', '.')
    git('commit', '-qm', 'change what the script imports')
    plan = plan_affected_tests(SelectionRequest(cwd=root, base=base,
                                                test_files=['src/run.test.ts', 'src/value.test.ts']))
    assert plan.fallback is not declared
    if declared:
        assert plan.selected_files == ['src/run.test.ts']


def _commit_readers(root, git):
    (root / 'src/data.json').write_text('1')
    for name in ('left', 'right'):
        (root / f'src/{name}.ts').write_text(
            "import {readFileSync} from 'node:fs'; export const v = readFileSync(new URL('./data.json', import.meta.url));")
        (root / f'src/{name}.test.ts').write_text(
            f"import {{test}} from 'bun:test'; import {{v}} from './{name}'; test('{name}',()=>{{v;}});")
    git('add', '.')
    git('commit', '-qm', 'two undeclared readers')


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
def test_every_undeclared_reader_is_reported_in_one_error(repository):
    from ci_esta.testing.bun.graph import test_inputs

    root, git, _ = repository
    _commit_readers(root, git)
    files = set(git('ls-files').splitlines())
    with pytest.raises(ValueError, match=r'Undeclared non-import dependencies in src/left\.ts, src/right\.ts;'):
        test_inputs(root, ['src/left.test.ts', 'src/right.test.ts'], 'bun', files)


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
def test_declaration_audit_lists_what_to_declare_delete_and_merge(repository, capsys):
    from ci_esta.cli import main

    root, git, _ = repository
    _commit_readers(root, git)
    reviewed = 'dependencies: []'
    (root / 'src/value.ts.gv-dependency.yaml').write_text(reviewed)
    (root / 'tools').mkdir()
    (root / 'tools/unused.ts').write_text("import {readFileSync} from 'node:fs'; readFileSync('x');")
    (root / 'tools/unused.ts.gv-dependency.yaml').write_text(reviewed)
    (root / 'src/left.ts.gv-dependency.yaml').write_text('dependencies: [{inputs: [data.json], kind: content}]')
    git('add', '.')
    git('commit', '-qm', 'some declarations')

    assert main(['bun-declarations', '--repo', str(root), '--json']) == 2
    audit = json.loads(capsys.readouterr().out)
    assert main(['bun-declarations', '--repo', str(root), '--strict']) == 2
    capsys.readouterr()
    assert audit == {
        'undeclared': ['src/right.ts'],
        'unreached': ['tools/unused.ts'],
        'crowded': {'src': ['src/left.ts.gv-dependency.yaml', 'src/value.ts.gv-dependency.yaml']},
    }

    (root / 'src/right.ts.gv-dependency.yaml').write_text('dependencies: [{inputs: [data.json], kind: content}]')
    git('add', '.')
    git('commit', '-qm', 'declare the last reader')
    assert main(['bun-declarations', '--repo', str(root)]) == 0
    assert main(['bun-declarations', '--repo', str(root), '--strict']) == 1
    capsys.readouterr()
    (root / 'src/right.ts.gv-dependency.yaml').unlink()
    for sidecar in ('src/left.ts', 'src/value.ts', 'tools/unused.ts'):
        (root / f'{sidecar}.gv-dependency.yaml').unlink()
    (root / 'src/.gv-dependencies.yaml').write_text(
        'dependencies: [{readers: [left.ts, right.ts], inputs: [data.json], kind: content}]')
    git('add', '-A')
    git('commit', '-qm', 'one manifest')
    assert main(['bun-declarations', '--repo', str(root), '--strict']) == 0
    assert 'Declarations are complete' in capsys.readouterr().out


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
@pytest.mark.parametrize('changed,mode,selected', [
    ('docs/guide.md', 'none', ['src/contract.test.ts']),
    ('src/value.ts', 'scoped', ['src/contract.test.ts', 'src/value.test.ts']),
])
def test_always_run_tests_alone_report_no_affected_work(repository, changed, mode, selected):
    root, git, _ = repository
    (root / 'src/contract.test.ts').write_text("import {test} from 'bun:test'; test('contract',()=>{});")
    git('add', '.')
    git('commit', '-qm', 'contract')
    base = git('rev-parse', 'HEAD')
    (root / changed).parent.mkdir(exist_ok=True)
    (root / changed).write_text('changed' if changed.endswith('.md') else 'export const value = 2;')
    git('add', '.')
    git('commit', '-qm', 'change')
    plan = plan_affected_tests(SelectionRequest(
        cwd=root, base=base, test_files=['src/contract.test.ts', 'src/value.test.ts'],
        always_run_files=['src/contract.test.ts']))
    assert (plan.mode, plan.selected_files) == (mode, selected)


def _bun_at_least_142():
    version = subprocess.run(["bun", "--version"], capture_output=True, text=True, check=True).stdout.strip()
    if tuple(map(int, version.split("."))) < (1, 4, 2):
        pytest.skip("requires Bun >=1.4.2; required Runtime contracts job installs it")


def _failing_fixture(root, git, tmp_path):
    (root / "src/other.test.ts").write_text(
        "import {test,expect} from 'bun:test'; test('still red',()=>expect(1).toBe(2));")
    (root / "src/third.test.ts").write_text(
        "import {test,expect} from 'bun:test'; test('green',()=>expect(1).toBe(1));")
    git("add", ".")
    git("commit", "-qm", "tests")
    base = git("rev-parse", "HEAD")
    (root / "README.md").write_text("docs")
    git("add", ".")
    git("commit", "-qm", "docs only")
    inventory = tmp_path / "inventory.json"
    inventory.write_text(json.dumps({"schema_version": "ci-esta/bun-inventory/v1", "alwaysRunFiles": [],
                                     "files": ["src/other.test.ts", "src/third.test.ts", "src/value.test.ts"]}))
    return base, inventory


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
@pytest.mark.parametrize("stop", [True, False])
def test_previous_failures_run_first_even_when_unaffected_and_stop_by_default(repository, tmp_path, stop):
    _bun_at_least_142()
    root, git, _ = repository
    base, inventory = _failing_fixture(root, git, tmp_path)
    (root / "src/value.ts").write_text("export const value = 1; // touched")
    git("add", ".")
    git("commit", "-qm", "touch value")
    result = run_bun_tests(RunRequest(
        cwd=root, base=base, inventory_file=str(inventory), output_directory=tmp_path / "output", shards=2,
        previous_failures=["src/other.test.ts", "src/deleted.test.ts"], stop_on_previous_failure=stop))
    # The change does not reach the previous failure, yet it is re-run first (a deleted path is dropped).
    assert result.previous_failures == ["src/other.test.ts"]
    assert result.executions[0].kind == "previous-failures"
    assert result.executions[0].executed_files == ["src/other.test.ts"]
    assert result.executions[0].failed_files == ["src/other.test.ts"]
    assert result.exit_code != 0
    assert result.previous_failures_outcome == ("stopped" if stop else "failed")
    executed = sorted(file for batch in result.executions for file in batch.executed_files)
    if stop:
        # The fast answer skips the change's own test, so the run can never count as a pass.
        assert executed == ["src/other.test.ts"] and not result.complete
    else:
        assert executed == ["src/other.test.ts", "src/value.test.ts"] and result.complete
    assert (tmp_path / "output/junit-previous-failures.xml").is_file()


@pytest.mark.skipif(shutil.which('bun') is None, reason='Bun required')
def test_a_fixed_previous_failure_passes_first_and_selection_continues(repository, tmp_path):
    _bun_at_least_142()
    root, git, _ = repository
    base, inventory = _failing_fixture(root, git, tmp_path)
    (root / "src/other.test.ts").write_text(
        "import {test,expect} from 'bun:test'; test('fixed',()=>expect(1).toBe(1));")
    (root / "src/value.ts").write_text("export const value = 1; // touched")
    git("add", ".")
    git("commit", "-qm", "fix and touch value")
    result = run_bun_tests(RunRequest(cwd=root, base=base, inventory_file=str(inventory),
                                      output_directory=tmp_path / "output", shards=2,
                                      previous_failures=["src/other.test.ts"]))
    assert result.previous_failures_outcome == "passed"
    assert result.exit_code == 0 and result.complete
    assert result.executions[0].kind == "previous-failures"
    # The fix is not run twice; the change still selects its own test.
    assert sorted(file for batch in result.executions for file in batch.executed_files) == [
        "src/other.test.ts", "src/value.test.ts"]
    assert result.failed_files == []
