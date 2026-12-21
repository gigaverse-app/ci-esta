import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests.testing.git_repo import commit, git, merge_pr, write

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "actions/resolve-lane-evidence/release_version.py"
PYTHON = sys.executable


def _load_release_version_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_test_release_version", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RELEASE_VERSION = _load_release_version_module()

BASE_SERVICES_MANIFEST = {
    ".releases/alpha_service": "1.1.0",
    ".releases/beta-worker": "0.1.0",
    ".releases/gamma.api": "2.0.0",
}


def _init_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)


def _commit_tree_with_entry(repo: Path, path: str, mode: str, blob_bytes: bytes, parent: str) -> str:
    blob_sha = subprocess.check_output(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=blob_bytes,
    ).decode("utf-8").strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{blob_sha},{path}")
    tree = git(repo, "write-tree")
    new_head = git(repo, "commit-tree", tree, "-p", parent, "-m", f"update {path}")
    git(repo, "reset", "--hard", "-q", new_head)
    return new_head


def _run_classifier(repo: Path, base: str, head: str, *extra: str) -> dict:
    result = subprocess.run(
        [PYTHON, str(SCRIPT), base, head, *extra],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def _setup_services_repo(root: Path) -> tuple[str, dict[str, str]]:
    _init_repo(root)
    write(root, ".release-please-manifest.json", json.dumps(BASE_SERVICES_MANIFEST, indent=2) + "\n")
    write(root, "release-please-config.json", '{"packages": {}}\n')
    write(root, ".releases/alpha_service/version.txt", "1.1.0\n")
    write(root, ".releases/alpha_service/CHANGELOG.md", "# Changelog\n\n## 1.1.0\n")
    write(root, ".releases/beta-worker/version.txt", "0.1.0\n")
    write(root, ".releases/gamma.api/version.txt", "2.0.0\n")
    write(root, ".releases/gamma.api/CHANGELOG.md", "# Changelog\n\n## 2.0.0\n")
    base = commit(root, "base")
    head_manifest = dict(BASE_SERVICES_MANIFEST)
    head_manifest[".releases/alpha_service"] = "1.2.0"
    return base, head_manifest


def _write_alpha_bump(root: Path, head_manifest: dict[str, str]) -> None:
    write(root, ".release-please-manifest.json", json.dumps(head_manifest, indent=2) + "\n")
    write(root, ".releases/alpha_service/version.txt", "1.2.0\n")
    write(root, ".releases/alpha_service/CHANGELOG.md", "# Changelog\n\n## 1.2.0\n* feat: bump\n")


@pytest.mark.parametrize("root_source", ["editable", "virtual"])
@pytest.mark.parametrize(
    "change, expected",
    [
        ("version", True),
        ("dependency", False),
        ("lock-dependency", False),
        ("source", False),
        ("workflow", False),
        ("test", False),
        ("comment", False),
        ("inconsistent", False),
        ("decrease", False),
        ("missing", False),
        ("unchanged", False),
        ("root-kind", False),
        ("root-path", False),
        ("duplicate-name", False),
        ("different-name", False),
        ("invalid-name", False),
        ("lock-name-edit", False),
        ("leading-zero", False),
        ("prerelease", False),
        ("duplicate-version-line", False),
        ("manifest-array", False),
        ("manifest-duplicate-key", False),
    ],
)
def test_only_the_project_version_and_release_metadata_can_reuse_base_proof(tmp_path, change, expected, root_source):
    _init_repo(tmp_path)
    project = '[project]\nname = "Example__pkg.Tools"\nversion = "1.5.1"\ndependencies = ["thing==1.5.1"]\n'
    if change == "duplicate-version-line":
        project = (
            '[project]\nname = "Example__pkg.Tools"\n'
            'description = """\nversion = "1.5.1"\n"""\n'
            'version = "1.5.1"\ndependencies = ["thing==1.5.1"]\n'
        )
    lock = (
        'version = 1\n[[package]]\nname = "example-pkg-tools"\nversion = "1.5.1"\n'
        'source = { editable = "." }\n[[package]]\nname = "thing"\nversion = "1.5.1"\n'
    )
    lock = lock.replace('editable = "."', f'{root_source} = "."')
    if change == "invalid-name":
        project = project.replace("Example__pkg.Tools", ".Example__pkg.Tools")
        lock = lock.replace("example-pkg-tools", "-example-pkg-tools")
    if change == "duplicate-name":
        lock += '[[package]]\nname = "example.pkg_tools"\nversion = "1.5.1"\nsource = { editable = "." }\n'
    if change == "different-name":
        lock = lock.replace("example-pkg-tools", "example-pkg-tool")
    write(tmp_path, "pyproject.toml", project)
    write(tmp_path, "uv.lock", lock)
    write(tmp_path, ".release-please-manifest.json", '{".": "1.5.1"}\n')
    write(tmp_path, "CHANGELOG.md", "# Changelog\n")
    base = commit(tmp_path)

    version = {
        "decrease": "1.4.0",
        "leading-zero": "01.6.0",
        "prerelease": "1.6.0-rc.1",
    }.get(change, "1.6.0")

    if change != "unchanged":
        write(tmp_path, "pyproject.toml", project.replace('version = "1.5.1"', f'version = "{version}"'))
        write(tmp_path, "uv.lock", lock.replace('version = "1.5.1"', f'version = "{version}"', 1))
        write(tmp_path, ".release-please-manifest.json", json.dumps({".": version}) + "\n")
        write(tmp_path, "CHANGELOG.md", "# Changelog\n## 1.6.0\nFeature\n")
    if change == "lock-name-edit":
        locked = tmp_path / "uv.lock"
        write(tmp_path, "uv.lock", locked.read_text().replace("example-pkg-tools", "Example.Pkg.Tools"))
    if change == "dependency":
        write(
            tmp_path,
            "pyproject.toml",
            (tmp_path / "pyproject.toml").read_text().replace("thing==1.5.1", "thing==1.6.0"),
        )
    if change == "lock-dependency":
        write(
            tmp_path,
            "uv.lock",
            (tmp_path / "uv.lock").read_text().replace('version = "1.5.1"', 'version = "1.6.0"'),
        )
    if change in {"root-kind", "root-path"}:
        other = "virtual" if root_source == "editable" else "editable"
        replacement = f'{other} = "."' if change == "root-kind" else f'{root_source} = "packages/root"'
        locked = tmp_path / "uv.lock"
        write(tmp_path, "uv.lock", locked.read_text().replace(f'{root_source} = "."', replacement))
    if change == "comment":
        write(tmp_path, "pyproject.toml", (tmp_path / "pyproject.toml").read_text() + "# other change\n")
    if change == "inconsistent":
        write(tmp_path, ".release-please-manifest.json", '{".": "2.0.0"}\n')
    if change == "manifest-array":
        write(tmp_path, ".release-please-manifest.json", '["1.6.0"]\n')
    if change == "manifest-duplicate-key":
        write(tmp_path, ".release-please-manifest.json", '{".": "1.5.1", ".": "1.6.0"}\n')
    if change in {"source", "workflow", "test"}:
        write(
            tmp_path,
            {"source": "src/example.py", "workflow": ".github/workflows/ci.yml", "test": "tests/test_value.py"}[change],
            "changed\n",
        )
    if change == "missing":
        (tmp_path / "uv.lock").unlink()
    head = commit(tmp_path) if change != "unchanged" else base
    value = _run_classifier(tmp_path, base, head)
    assert value["version_only"] is expected


@pytest.mark.parametrize(
    "case",
    ["changelog-executable", "changelog-binary", "changelog-symlink", "pyproject-executable"],
)
def test_python_profile_rejects_file_mode_symlink_and_binary_changes(tmp_path, case):
    """INVARIANT: File mode, symlink, or binary payload edits in release files fail closed."""
    _init_repo(tmp_path)
    project = '[project]\nname = "example"\nversion = "1.5.1"\n'
    lock = 'version = 1\n[[package]]\nname = "example"\nversion = "1.5.1"\nsource = { editable = "." }\n'
    write(tmp_path, "pyproject.toml", project)
    write(tmp_path, "uv.lock", lock)
    write(tmp_path, ".release-please-manifest.json", '{".": "1.5.1"}\n')
    write(tmp_path, "CHANGELOG.md", "# Changelog\n")
    base = commit(tmp_path)

    write(tmp_path, "pyproject.toml", project.replace("1.5.1", "1.6.0"))
    write(tmp_path, "uv.lock", lock.replace("1.5.1", "1.6.0"))
    write(tmp_path, ".release-please-manifest.json", '{".": "1.6.0"}\n')
    write(tmp_path, "CHANGELOG.md", "# Changelog\n## 1.6.0\n")
    head = commit(tmp_path)
    assert _run_classifier(tmp_path, base, head)["version_only"] is True

    if case == "changelog-executable":
        head = _commit_tree_with_entry(tmp_path, "CHANGELOG.md", "100755", b"# Changelog\n## 1.6.0\n", base)
    elif case == "changelog-binary":
        head = _commit_tree_with_entry(tmp_path, "CHANGELOG.md", "100644", b"# Changelog\x00binary\n", base)
    elif case == "changelog-symlink":
        head = _commit_tree_with_entry(tmp_path, "CHANGELOG.md", "120000", b"README.md", base)
    elif case == "pyproject-executable":
        head = _commit_tree_with_entry(
            tmp_path,
            "pyproject.toml",
            "100755",
            project.replace("1.5.1", "1.6.0").encode("utf-8"),
            base,
        )
    assert _run_classifier(tmp_path, base, head)["version_only"] is False


def test_tracked_cache_mutation_breaks_classification_and_untracked_ignored_cache_preserves_it(tmp_path):
    """INVARIANT: Selector cache writes under .test-impact/ never dirty tracked checkout state."""
    _init_repo(tmp_path)
    project = '[project]\nname = "example"\nversion = "1.44.1"\n'
    lock = 'version = 1\n[[package]]\nname = "example"\nversion = "1.44.1"\nsource = { editable = "." }\n'
    write(tmp_path, ".gitignore", ".venv/\n")
    write(tmp_path, "pyproject.toml", project)
    write(tmp_path, "uv.lock", lock)
    write(tmp_path, ".release-please-manifest.json", '{".": "1.44.1"}\n')
    write(tmp_path, "CHANGELOG.md", "# Changelog\n")
    write(tmp_path, ".test-impact/cache.sqlite3", "initial-tracked-cache")
    base = commit(tmp_path)

    write(tmp_path, "pyproject.toml", project.replace("1.44.1", "1.45.0"))
    write(tmp_path, "uv.lock", lock.replace("1.44.1", "1.45.0"))
    write(tmp_path, ".release-please-manifest.json", '{".": "1.45.0"}\n')
    write(tmp_path, "CHANGELOG.md", "# Changelog\n## 1.45.0\n")
    head = commit(tmp_path)

    # Control before selector runs: clean tracked tree classifies true.
    assert _run_classifier(tmp_path, base, head) == {"version_only": True, "version": "1.45.0"}

    # Repro of #361: selector mutating tracked .test-impact/cache.sqlite3 flips true -> false.
    (tmp_path / ".test-impact/cache.sqlite3").write_bytes(b"SQLite format 3\x00mutated")
    assert _run_classifier(tmp_path, base, head) == {"version_only": False}

    # Fix: untrack .test-impact/cache.sqlite3 and ignore .test-impact/ in .gitignore.
    git(tmp_path, "checkout", "--", ".test-impact/cache.sqlite3")
    git(tmp_path, "rm", "--cached", "-q", ".test-impact/cache.sqlite3")
    write(tmp_path, ".gitignore", ".venv/\n.test-impact/\n")
    fixed_base = commit(tmp_path, "fix: untrack and ignore .test-impact cache")

    write(tmp_path, "pyproject.toml", project.replace("1.44.1", "1.46.0"))
    write(tmp_path, "uv.lock", lock.replace("1.44.1", "1.46.0"))
    write(tmp_path, ".release-please-manifest.json", '{".": "1.46.0"}\n')
    write(tmp_path, "CHANGELOG.md", "# Changelog\n## 1.46.0\n")
    fixed_head = commit(tmp_path, "chore(main): release 1.46.0")

    (tmp_path / ".test-impact/cache.sqlite3").write_bytes(b"SQLite format 3\x00mutated-again")
    assert git(tmp_path, "status", "--porcelain", "--untracked-files=no") == ""
    assert _run_classifier(tmp_path, fixed_base, fixed_head) == {"version_only": True, "version": "1.46.0"}


def test_repository_does_not_track_test_impact_cache():
    """INVARIANT: CI-esta itself never tracks .test-impact/cache.sqlite3 and ignores .test-impact/."""
    if not (ROOT / ".git").exists():
        pytest.skip("requires git checkout root")
    tracked = subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-files", ".test-impact/cache.sqlite3"],
        text=True,
    ).strip()
    assert tracked == ""
    ignored = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", ".test-impact/cache.sqlite3"],
        check=False,
    )
    assert ignored.returncode == 0


def test_pr_merge_verification_requires_exact_two_parent_merge_and_supports_depth_2(tmp_path):
    """INVARIANT: --pr-head enforces exact (base, pr_head) merge parentage; depth-1 fails closed, depth-2 succeeds."""
    origin = tmp_path / "origin"
    _init_repo(origin)
    project = '[project]\nname = "example"\nversion = "1.0.0"\n'
    lock = 'version = 1\n[[package]]\nname = "example"\nversion = "1.0.0"\nsource = { editable = "." }\n'
    write(origin, "pyproject.toml", project)
    write(origin, "uv.lock", lock)
    write(origin, ".release-please-manifest.json", '{".": "1.0.0"}\n')
    write(origin, "CHANGELOG.md", "# Changelog\n")
    base = commit(origin, "base")

    def bump():
        write(origin, "pyproject.toml", project.replace("1.0.0", "1.1.0"))
        write(origin, "uv.lock", lock.replace("1.0.0", "1.1.0"))
        write(origin, ".release-please-manifest.json", '{".": "1.1.0"}\n')
        write(origin, "CHANGELOG.md", "# Changelog\n## 1.1.0\n")

    pr_head, merge_sha = merge_pr(origin, base=base, mutate=bump)

    assert _run_classifier(origin, base, merge_sha, "--profile", "python", "--pr-head", pr_head) == {
        "version_only": True,
        "version": "1.1.0",
    }
    assert _run_classifier(origin, base, merge_sha, "--profile", "python", "--pr-head", base) == {
        "version_only": False,
    }
    git(origin, "checkout", "-q", pr_head)
    assert _run_classifier(origin, base, pr_head, "--profile", "python", "--pr-head", pr_head) == {
        "version_only": False,
    }
    git(origin, "checkout", "-q", "main")

    depth1 = tmp_path / "depth1"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin.as_posix()}", str(depth1)], check=True)
    assert _run_classifier(depth1, base, merge_sha, "--profile", "python", "--pr-head", pr_head) == {
        "version_only": False,
    }

    depth2 = tmp_path / "depth2"
    subprocess.run(["git", "clone", "-q", "--depth", "2", f"file://{origin.as_posix()}", str(depth2)], check=True)
    assert _run_classifier(depth2, base, merge_sha, "--profile", "python", "--pr-head", pr_head) == {
        "version_only": True,
        "version": "1.1.0",
    }


@pytest.mark.parametrize(
    "case, expected_versions",
    [
        ("single-service", {".releases/alpha_service": "1.2.0"}),
        (
            "multi-service-with-first-changelog",
            {".releases/alpha_service": "1.2.0", ".releases/beta-worker": "0.2.0"},
        ),
        ("no-trailing-newline-version", {".releases/alpha_service": "1.2.0"}),
    ],
)
def test_services_profile_accepts_valid_service_release_transitions(tmp_path, case, expected_versions):
    """INVARIANT: services profile accepts manifest + version.txt + M/A CHANGELOG.md bumps for existing services."""
    base, head_manifest = _setup_services_repo(tmp_path)
    if case == "single-service":
        _write_alpha_bump(tmp_path, head_manifest)
    elif case == "multi-service-with-first-changelog":
        head_manifest[".releases/beta-worker"] = "0.2.0"
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, ".releases/beta-worker/version.txt", "0.2.0\n")
        write(tmp_path, ".releases/beta-worker/CHANGELOG.md", "# Changelog\n\n## 0.2.0\n* feat: initial\n")
    elif case == "no-trailing-newline-version":
        write(tmp_path, ".release-please-manifest.json", json.dumps(head_manifest, indent=2) + "\n")
        write(tmp_path, ".releases/alpha_service/version.txt", "1.2.0")
    head = commit(tmp_path, f"case {case}")
    value = _run_classifier(tmp_path, base, head, "--profile", "services")
    assert value == {"version_only": True, "versions": expected_versions}


@pytest.mark.parametrize(
    "case",
    [
        "add-new-service",
        "remove-service",
        "config-change",
        "extra-file-under-service",
        "delete-changelog",
        "unbumped-service-changelog",
        "unbumped-service-version",
        "missing-version-file-update",
        "mismatched-version-file",
        "version-file-extra-comment",
        "version-file-leading-space",
        "version-decrease",
        "mixed-increase-and-decrease",
        "unchanged-manifest",
        "prerelease-version",
        "leading-zero-version",
        "root-manifest-key",
        "nested-manifest-key",
        "duplicate-manifest-key",
        "source-change",
        "pyproject-change",
        "workflow-change",
    ],
)
def test_services_profile_rejects_structural_content_and_version_violations(tmp_path, case):
    """INVARIANT: Any structural, config, unbumped-service, non-semver, or extra-content edit fails closed."""
    base, head_manifest = _setup_services_repo(tmp_path)
    if case == "add-new-service":
        head_manifest[".releases/delta_service"] = "0.1.0"
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, ".releases/delta_service/version.txt", "0.1.0\n")
    elif case == "remove-service":
        del head_manifest[".releases/gamma.api"]
        _write_alpha_bump(tmp_path, head_manifest)
    elif case == "config-change":
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, "release-please-config.json", '{"packages": {".releases/alpha_service": {}}}\n')
    elif case == "extra-file-under-service":
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, ".releases/alpha_service/notes.md", "extra\n")
    elif case == "delete-changelog":
        _write_alpha_bump(tmp_path, head_manifest)
        (tmp_path / ".releases/alpha_service/CHANGELOG.md").unlink()
    elif case == "unbumped-service-changelog":
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, ".releases/gamma.api/CHANGELOG.md", "# Changelog\n## 2.0.0\nedit\n")
    elif case == "unbumped-service-version":
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, ".releases/gamma.api/version.txt", "2.0.1\n")
    elif case == "missing-version-file-update":
        write(tmp_path, ".release-please-manifest.json", json.dumps(head_manifest, indent=2) + "\n")
        write(tmp_path, ".releases/alpha_service/CHANGELOG.md", "# Changelog\n\n## 1.2.0\n")
    elif case == "mismatched-version-file":
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, ".releases/alpha_service/version.txt", "1.3.0\n")
    elif case == "version-file-extra-comment":
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, ".releases/alpha_service/version.txt", "1.2.0\n# extra\n")
    elif case == "version-file-leading-space":
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, ".releases/alpha_service/version.txt", " 1.2.0\n")
    elif case == "version-decrease":
        head_manifest[".releases/alpha_service"] = "1.0.0"
        write(tmp_path, ".release-please-manifest.json", json.dumps(head_manifest, indent=2) + "\n")
        write(tmp_path, ".releases/alpha_service/version.txt", "1.0.0\n")
    elif case == "mixed-increase-and-decrease":
        head_manifest[".releases/gamma.api"] = "1.9.0"
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, ".releases/gamma.api/version.txt", "1.9.0\n")
    elif case == "unchanged-manifest":
        write(tmp_path, ".releases/alpha_service/CHANGELOG.md", "# Changelog\n\n## 1.1.0\nedit\n")
    elif case == "prerelease-version":
        head_manifest[".releases/alpha_service"] = "1.2.0-rc.1"
        write(tmp_path, ".release-please-manifest.json", json.dumps(head_manifest, indent=2) + "\n")
        write(tmp_path, ".releases/alpha_service/version.txt", "1.2.0-rc.1\n")
    elif case == "leading-zero-version":
        head_manifest[".releases/alpha_service"] = "01.2.0"
        write(tmp_path, ".release-please-manifest.json", json.dumps(head_manifest, indent=2) + "\n")
        write(tmp_path, ".releases/alpha_service/version.txt", "01.2.0\n")
    elif case == "root-manifest-key":
        head_manifest["."] = "1.0.0"
        _write_alpha_bump(tmp_path, head_manifest)
    elif case == "nested-manifest-key":
        head_manifest[".releases/a/b"] = "1.0.0"
        _write_alpha_bump(tmp_path, head_manifest)
    elif case == "duplicate-manifest-key":
        _write_alpha_bump(tmp_path, head_manifest)
        write(
            tmp_path,
            ".release-please-manifest.json",
            '{\n  ".releases/alpha_service": "1.1.0",\n  ".releases/alpha_service": "1.2.0",\n'
            '  ".releases/beta-worker": "0.1.0",\n  ".releases/gamma.api": "2.0.0"\n}\n',
        )
    elif case == "source-change":
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, "src/app.py", "x = 1\n")
    elif case == "pyproject-change":
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, "pyproject.toml", '[project]\nname = "example"\nversion = "1.2.0"\n')
    elif case == "workflow-change":
        _write_alpha_bump(tmp_path, head_manifest)
        write(tmp_path, ".github/workflows/ci.yml", "name: CI\n")

    head = commit(tmp_path, f"case {case}")
    assert _run_classifier(tmp_path, base, head, "--profile", "services") == {"version_only": False}


@pytest.mark.parametrize(
    "case",
    [
        "executable-version-file",
        "executable-changelog",
        "symlink-changelog",
        "binary-modified-changelog",
        "binary-added-changelog",
    ],
)
def test_services_profile_rejects_file_mode_symlink_and_binary_changes(tmp_path, case):
    """INVARIANT: File mode, symlink, or binary edits in service release metadata fail closed."""
    base, head_manifest = _setup_services_repo(tmp_path)
    _write_alpha_bump(tmp_path, head_manifest)
    commit(tmp_path, "valid alpha bump")

    if case == "executable-version-file":
        head = _commit_tree_with_entry(tmp_path, ".releases/alpha_service/version.txt", "100755", b"1.2.0\n", base)
    elif case == "executable-changelog":
        head = _commit_tree_with_entry(
            tmp_path, ".releases/alpha_service/CHANGELOG.md", "100755", b"# Changelog\n## 1.2.0\n", base
        )
    elif case == "symlink-changelog":
        head = _commit_tree_with_entry(tmp_path, ".releases/alpha_service/CHANGELOG.md", "120000", b"version.txt", base)
    elif case == "binary-modified-changelog":
        head = _commit_tree_with_entry(
            tmp_path, ".releases/alpha_service/CHANGELOG.md", "100644", b"# Changelog\x00\n", base
        )
    else:
        head_manifest[".releases/beta-worker"] = "0.2.0"
        write(tmp_path, ".release-please-manifest.json", json.dumps(head_manifest, indent=2) + "\n")
        write(tmp_path, ".releases/beta-worker/version.txt", "0.2.0\n")
        git(tmp_path, "add", "-A")
        head = _commit_tree_with_entry(
            tmp_path, ".releases/beta-worker/CHANGELOG.md", "100644", b"# Changelog\x00\n", base
        )

    assert _run_classifier(tmp_path, base, head, "--profile", "services") == {"version_only": False}


def test_release_normalization_keeps_every_non_version_tool_input(tmp_path):
    project = '[project]\nname = "example"\nversion = "1.5.1"\n'
    lock = 'version = 1\n[[package]]\nname = "example"\nversion = "1.5.1"\nsource = {editable = "."}\n'
    action = tmp_path / "actions/resolve-lane-evidence"
    action.mkdir(parents=True)
    write(tmp_path, "actions/resolve-lane-evidence/helper.cjs", "original")
    write(tmp_path, "pyproject.toml", project)
    write(tmp_path, "uv.lock", lock)
    module = action / "inputs.cjs"
    module.write_text(SCRIPT.with_name("inputs.cjs").read_text(encoding="utf-8"), encoding="utf-8")
    script = "const m=require(process.argv[1]); console.log(m.validationReceipt('base-inputs', ''))"

    def receipt():
        return subprocess.check_output(["node", "-e", script, str(module)], text=True)

    # A lane receipt names the adopter's inputs, so CI-esta's own release (its version bump, or
    # any change to its files) leaves it alone; no manifest normalization is needed.
    before = receipt()
    write(tmp_path, "pyproject.toml", project.replace("1.5.1", "1.6.0"))
    write(tmp_path, "uv.lock", lock.replace("1.5.1", "1.6.0"))
    assert receipt() == before
    write(tmp_path, "actions/resolve-lane-evidence/helper.cjs", "changed")
    assert receipt() == before


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_release_pr_and_its_merge_resolve_the_validated_base(tmp_path, event):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for version in ["1.5.1", "1.6.0"]:
        write(tmp_path, "pyproject.toml", f'[project]\nname = "example"\nversion = "{version}"\n')
        write(
            tmp_path,
            "uv.lock",
            f'version = 1\n[[package]]\nname = "example"\nversion = "{version}"\nsource = {{editable = "."}}\n',
        )
        write(tmp_path, ".release-please-manifest.json", json.dumps({".": version}))
        sha = commit(tmp_path)
        if version == "1.5.1":
            base = sha
    script = r"""
const {proofTarget}=require(process.argv[1]);
const {strictGithub}=require(process.argv[2]);
const [event,base,head]=process.argv.slice(3);
const pr=(sha,number)=>({number,merged:true,merge_commit_sha:sha,
  base:{sha:base,ref:'main',repo:{full_name:'o/r'}},head:{sha,ref:'feature',repo:{full_name:'o/r'}}});
const github=strictGithub({
  repos:{listPullRequestsAssociatedWithCommit:async({commit_sha})=>({data:[pr(commit_sha,commit_sha===base?7:8)]})},
  pulls:{get:async({pull_number})=>({data:pr(pull_number===7?base:head,pull_number)})},
  actions:{getWorkflowRun:async()=>({data:{workflow_id:12}}),listWorkflowRuns:async()=>({data:{workflow_runs:[]}})},
});
proofTarget({github,context:{repo:{owner:'o',repo:'r'},runId:99,eventName:event,ref:'refs/heads/main',payload:{pull_request:event==='pull_request'?pr(head,8):undefined}},
  core:{warning:()=>{}},actionPath:require('path').dirname(process.argv[1]),paths:['src','pyproject.toml','uv.lock'],
  sha:head,attempt:1,afterMerge:true,releaseVersion:true}).then(value=>console.log(JSON.stringify(value)));
"""
    result = json.loads(
        subprocess.check_output(
            [
                "node",
                "-e",
                script,
                str(SCRIPT.with_name("merged.cjs")),
                str(ROOT / "tests/ci/github_rest_fake.cjs"),
                event,
                base,
                sha,
            ],
            cwd=tmp_path,
            text=True,
        )
    )
    assert result["releaseOnly"] is True
    assert result["sha"] == base
    assert result["pr"]["number"] == 7


def _setup_simple_repo(root: Path, *, initial_version: str = "0.15.0", with_changelog: bool = True) -> str:
    _init_repo(root)
    write(root, ".release-please-manifest.json", f'{{".":"{initial_version}"}}\n')
    if with_changelog:
        write(root, "CHANGELOG.md", f"# Changelog\n\n## {initial_version}\n")
    write(root, "release-please-config.json", '{"packages": {".": {"release-type": "simple"}}}\n')
    return commit(root, "base")


def _write_exact_bytes(root: Path, path: str, content: bytes) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)


def _setup_python_module_repo(
    root: Path,
    *,
    package_name: str = "example-tool",
    module_dir: str = "example_tool",
    version: str = "1.25.0",
    root_source: str = "editable",
    init_body: str | None = None,
    with_changelog: bool = True,
) -> tuple[str, str, str, str]:
    _init_repo(root)
    git(root, "config", "core.autocrlf", "false")
    project = f'[project]\nname = "{package_name}"\nversion = "{version}"\n'
    lock_name = RELEASE_VERSION.normalized_name(package_name)
    lock = (
        f'version = 1\n[[package]]\nname = "{lock_name}"\nversion = "{version}"\n'
        f'source = {{ {root_source} = "." }}\n'
    )
    init_content = init_body if init_body is not None else f'"""Example package."""\n\n__version__ = "{version}"\n'
    write(root, "pyproject.toml", project)
    write(root, "uv.lock", lock)
    write(root, ".release-please-manifest.json", json.dumps({".": version}, indent=2) + "\n")
    _write_exact_bytes(root, f"src/{module_dir}/__init__.py", init_content.encode("utf-8"))
    if with_changelog:
        write(root, "CHANGELOG.md", f"# Changelog\n\n## {version}\n")
    return commit(root, "base"), project, lock, init_content


def _write_python_module_bump(
    root: Path,
    *,
    project: str,
    lock: str,
    init_content: str,
    module_dir: str = "example_tool",
    old_version: str = "1.25.0",
    new_version: str = "1.25.1",
    update_changelog: bool = True,
) -> None:
    write(root, "pyproject.toml", project.replace(old_version, new_version))
    write(root, "uv.lock", lock.replace(old_version, new_version, 1))
    write(root, ".release-please-manifest.json", json.dumps({".": new_version}, indent=2) + "\n")
    _write_exact_bytes(
        root,
        f"src/{module_dir}/__init__.py",
        init_content.replace(old_version, new_version).encode("utf-8"),
    )
    if update_changelog:
        write(root, "CHANGELOG.md", f"# Changelog\n\n## {new_version}\n* fix: release\n")


@pytest.mark.parametrize(
    "case, with_changelog, expected_version",
    [
        ("manifest-and-modified-changelog", True, "1.0.0"),
        ("manifest-and-added-changelog", False, "0.26.1"),
        ("manifest-only", True, "0.26.1"),
    ],
)
def test_simple_profile_accepts_valid_root_release_transitions(tmp_path, case, with_changelog, expected_version):
    """INVARIANT: simple profile accepts only root '.' manifest semver increase plus optional M/A UTF-8 CHANGELOG.md."""
    base = _setup_simple_repo(tmp_path, initial_version="0.15.0", with_changelog=with_changelog)
    write(tmp_path, ".release-please-manifest.json", f'{{".":"{expected_version}"}}\n')
    if case != "manifest-only":
        write(tmp_path, "CHANGELOG.md", f"# Changelog\n\n## {expected_version}\n* feat: release\n")
    head = commit(tmp_path, f"chore(main): release {expected_version}")
    assert _run_classifier(tmp_path, base, head, "--profile", "simple") == {
        "version_only": True,
        "version": expected_version,
    }


def test_simple_profile_verifies_pr_head_merge_commit(tmp_path):
    """INVARIANT: simple profile enforces exact (base, pr_head) merge parentage when --pr-head is supplied."""
    base = _setup_simple_repo(tmp_path, initial_version="0.26.0")

    def bump():
        write(tmp_path, ".release-please-manifest.json", '{".":"0.26.1"}\n')
        write(tmp_path, "CHANGELOG.md", "# Changelog\n\n## 0.26.1\n* fix: bug\n")

    pr_head, merge_sha = merge_pr(tmp_path, base=base, mutate=bump)
    assert _run_classifier(tmp_path, base, merge_sha, "--profile", "simple", "--pr-head", pr_head) == {
        "version_only": True,
        "version": "0.26.1",
    }
    assert _run_classifier(tmp_path, base, merge_sha, "--profile", "simple", "--pr-head", base) == {
        "version_only": False,
    }


@pytest.mark.parametrize(
    "case",
    [
        "extra-manifest-key-head",
        "extra-manifest-key-both",
        "missing-root-key",
        "manifest-duplicate-key",
        "manifest-array",
        "manifest-added",
        "manifest-deleted",
        "changelog-only",
        "delete-changelog",
        "downgrade",
        "unchanged",
        "prerelease",
        "leading-zero",
        "code-edit",
        "pyproject-edit",
        "config-edit",
    ],
)
def test_simple_profile_rejects_structural_content_and_version_violations(tmp_path, case):
    """INVARIANT: simple profile fails closed on extra keys, non-semver, downgrades, or any file outside manifest/changelog."""
    if case == "manifest-added":
        _init_repo(tmp_path)
        write(tmp_path, "CHANGELOG.md", "# Changelog\n")
        base = commit(tmp_path, "base")
        write(tmp_path, ".release-please-manifest.json", '{".":"1.0.0"}\n')
        write(tmp_path, "CHANGELOG.md", "# Changelog\n\n## 1.0.0\n")
        head = commit(tmp_path, "add manifest")
        assert _run_classifier(tmp_path, base, head, "--profile", "simple") == {"version_only": False}
        return

    if case == "extra-manifest-key-both":
        _init_repo(tmp_path)
        write(tmp_path, ".release-please-manifest.json", '{".": "0.15.0", "packages/a": "0.1.0"}\n')
        write(tmp_path, "CHANGELOG.md", "# Changelog\n")
        base = commit(tmp_path, "base")
        write(tmp_path, ".release-please-manifest.json", '{".": "1.0.0", "packages/a": "0.1.0"}\n')
        write(tmp_path, "CHANGELOG.md", "# Changelog\n\n## 1.0.0\n")
        head = commit(tmp_path, "multi-key bump")
        assert _run_classifier(tmp_path, base, head, "--profile", "simple") == {"version_only": False}
        return

    base = _setup_simple_repo(tmp_path, initial_version="1.0.0")
    write(tmp_path, ".release-please-manifest.json", '{".":"1.1.0"}\n')
    write(tmp_path, "CHANGELOG.md", "# Changelog\n\n## 1.1.0\n")
    if case == "extra-manifest-key-head":
        write(tmp_path, ".release-please-manifest.json", '{".": "1.1.0", "packages/a": "0.1.0"}\n')
    elif case == "missing-root-key":
        write(tmp_path, ".release-please-manifest.json", '{".releases/svc": "1.1.0"}\n')
    elif case == "manifest-duplicate-key":
        write(tmp_path, ".release-please-manifest.json", '{".": "1.0.0", ".": "1.1.0"}\n')
    elif case == "manifest-array":
        write(tmp_path, ".release-please-manifest.json", '["1.1.0"]\n')
    elif case == "manifest-deleted":
        (tmp_path / ".release-please-manifest.json").unlink()
    elif case == "changelog-only":
        write(tmp_path, ".release-please-manifest.json", '{".":"1.0.0"}\n')
    elif case == "delete-changelog":
        (tmp_path / "CHANGELOG.md").unlink()
    elif case == "downgrade":
        write(tmp_path, ".release-please-manifest.json", '{".":"0.9.0"}\n')
    elif case == "unchanged":
        write(tmp_path, ".release-please-manifest.json", '{".":"1.0.0"}\n')
        write(tmp_path, "CHANGELOG.md", "# Changelog\n\n## 1.0.0\n")
    elif case == "prerelease":
        write(tmp_path, ".release-please-manifest.json", '{".":"1.1.0-rc.1"}\n')
    elif case == "leading-zero":
        write(tmp_path, ".release-please-manifest.json", '{".":"01.1.0"}\n')
    elif case == "code-edit":
        write(tmp_path, "src/example/app.py", "x = 1\n")
    elif case == "pyproject-edit":
        write(tmp_path, "pyproject.toml", '[project]\nname = "example"\nversion = "1.1.0"\n')
    elif case == "config-edit":
        write(tmp_path, "release-please-config.json", '{"packages": {".": {"release-type": "python"}}}\n')

    head = commit(tmp_path, f"case {case}")
    assert _run_classifier(tmp_path, base, head, "--profile", "simple") == {"version_only": False}


@pytest.mark.parametrize(
    "case",
    [
        "manifest-executable",
        "manifest-symlink",
        "manifest-binary",
        "manifest-invalid-utf8",
        "changelog-executable",
        "changelog-symlink",
        "changelog-binary-modified",
        "changelog-binary-added",
        "changelog-invalid-utf8",
    ],
)
def test_simple_profile_rejects_file_mode_symlink_and_binary_changes(tmp_path, case):
    """INVARIANT: File mode, symlink, or binary edits in simple release files fail closed."""
    with_changelog = case != "changelog-binary-added"
    base = _setup_simple_repo(tmp_path, initial_version="0.15.0", with_changelog=with_changelog)
    write(tmp_path, ".release-please-manifest.json", '{".":"1.0.0"}\n')
    if with_changelog:
        write(tmp_path, "CHANGELOG.md", "# Changelog\n\n## 1.0.0\n")
    git(tmp_path, "add", "-A")

    if case == "manifest-executable":
        head = _commit_tree_with_entry(tmp_path, ".release-please-manifest.json", "100755", b'{".":"1.0.0"}\n', base)
    elif case == "manifest-symlink":
        head = _commit_tree_with_entry(tmp_path, ".release-please-manifest.json", "120000", b"CHANGELOG.md", base)
    elif case == "manifest-binary":
        head = _commit_tree_with_entry(
            tmp_path, ".release-please-manifest.json", "100644", b'{".":"1.0.0"}\x00\n', base
        )
    elif case == "manifest-invalid-utf8":
        head = _commit_tree_with_entry(
            tmp_path, ".release-please-manifest.json", "100644", b'{".":"1.0.0"}\xff\n', base
        )
    elif case == "changelog-executable":
        head = _commit_tree_with_entry(tmp_path, "CHANGELOG.md", "100755", b"# Changelog\n## 1.0.0\n", base)
    elif case == "changelog-symlink":
        head = _commit_tree_with_entry(tmp_path, "CHANGELOG.md", "120000", b"README.md", base)
    elif case == "changelog-invalid-utf8":
        head = _commit_tree_with_entry(tmp_path, "CHANGELOG.md", "100644", b"# Changelog\xff\n", base)
    else:
        head = _commit_tree_with_entry(tmp_path, "CHANGELOG.md", "100644", b"# Changelog\x00\n", base)

    assert _run_classifier(tmp_path, base, head, "--profile", "simple") == {"version_only": False}


@pytest.mark.parametrize(
    "case, package_name, module_dir, root_source, init_body, update_changelog",
    [
        (
            "double-quoted-normalized-name",
            "Example__pkg.Tools",
            "example_pkg_tools",
            "editable",
            '"""Package docstring."""\n\n__all__ = ["__version__"]\n__version__ = "1.25.0"\n',
            True,
        ),
        (
            "single-quoted-virtual-crlf",
            "example-tool",
            "example_tool",
            "virtual",
            '"""Package."""\r\n\r\n__version__ = \'1.25.0\'\r\n',
            True,
        ),
        (
            "annotated-version-no-changelog",
            "example-tool",
            "example_tool",
            "editable",
            '__version__: str = "1.25.0"\n',
            False,
        ),
    ],
)
def test_python_module_profile_accepts_valid_module_version_transitions(
    tmp_path, case, package_name, module_dir, root_source, init_body, update_changelog
):
    """INVARIANT: python-module accepts strict python release plus required src/<normalized_pkg>/__init__.py __version__ literal edit."""
    base, project, lock, init_content = _setup_python_module_repo(
        tmp_path,
        package_name=package_name,
        module_dir=module_dir,
        version="1.25.0",
        root_source=root_source,
        init_body=init_body,
        with_changelog=update_changelog,
    )
    _write_python_module_bump(
        tmp_path,
        project=project,
        lock=lock,
        init_content=init_content,
        module_dir=module_dir,
        old_version="1.25.0",
        new_version="1.25.1",
        update_changelog=update_changelog,
    )
    head = commit(tmp_path, f"case {case}")
    if case == "single-quoted-virtual-crlf":
        blob = subprocess.check_output(["git", "-C", str(tmp_path), "show", f"{head}:src/{module_dir}/__init__.py"])
        assert b"\r\n" in blob
    assert _run_classifier(tmp_path, base, head, "--profile", "python-module") == {
        "version_only": True,
        "version": "1.25.1",
    }


def test_python_module_profile_verifies_pr_head_merge_commit(tmp_path):
    """INVARIANT: python-module enforces exact (base, pr_head) merge parentage when --pr-head is supplied."""
    base, project, lock, init_content = _setup_python_module_repo(tmp_path)

    def bump():
        _write_python_module_bump(tmp_path, project=project, lock=lock, init_content=init_content)

    pr_head, merge_sha = merge_pr(tmp_path, base=base, mutate=bump)
    assert _run_classifier(tmp_path, base, merge_sha, "--profile", "python-module", "--pr-head", pr_head) == {
        "version_only": True,
        "version": "1.25.1",
    }
    assert _run_classifier(tmp_path, base, merge_sha, "--profile", "python-module", "--pr-head", base) == {
        "version_only": False,
    }


@pytest.mark.parametrize(
    "case",
    [
        "missing-module-init",
        "wrong-module-path",
        "unnormalized-hyphen-path",
        "nested-init-path",
        "extra-source-file",
        "added-module-init",
        "deleted-module-init",
        "injected-statement-same-line",
        "injected-statement-new-line",
        "unrelated-comment-edit",
        "whitespace-edit",
        "line-ending-edit",
        "version-mismatch-head",
        "version-mismatch-base",
        "downgrade",
        "dependency-edit",
        "syntax-error",
    ],
)
def test_python_module_profile_rejects_code_mismatch_and_structural_violations(tmp_path, case):
    """INVARIANT: python-module fails closed on missing/wrong __init__.py, code edits, injected statements, mismatches, or downgrades."""
    init_body = '"""Example package."""\n\n__version__ = "1.25.0"\n'
    if case == "version-mismatch-base":
        init_body = '"""Example package."""\n\n__version__ = "1.24.0"\n'

    if case == "added-module-init":
        _init_repo(tmp_path)
        project = '[project]\nname = "example-tool"\nversion = "1.25.0"\n'
        lock = 'version = 1\n[[package]]\nname = "example-tool"\nversion = "1.25.0"\nsource = { editable = "." }\n'
        write(tmp_path, "pyproject.toml", project)
        write(tmp_path, "uv.lock", lock)
        write(tmp_path, ".release-please-manifest.json", '{".": "1.25.0"}\n')
        base = commit(tmp_path, "base")
        _write_python_module_bump(
            tmp_path,
            project=project,
            lock=lock,
            init_content=init_body,
            update_changelog=False,
        )
        head = commit(tmp_path, "add init")
        assert _run_classifier(tmp_path, base, head, "--profile", "python-module") == {"version_only": False}
        return

    module_dir = {
        "wrong-module-path": "other_tool",
        "unnormalized-hyphen-path": "example-tool",
        "nested-init-path": "example_tool/sub",
    }.get(case, "example_tool")

    base, project, lock, init_content = _setup_python_module_repo(
        tmp_path,
        package_name="example-tool",
        module_dir=module_dir,
        version="1.25.0",
        init_body=init_body,
    )
    new_version = "1.24.0" if case == "downgrade" else "1.25.1"
    _write_python_module_bump(
        tmp_path,
        project=project,
        lock=lock,
        init_content=init_content,
        module_dir=module_dir,
        old_version="1.25.0",
        new_version=new_version,
    )

    init_rel = f"src/{module_dir}/__init__.py"
    init_path = tmp_path / init_rel
    if case == "missing-module-init":
        _write_exact_bytes(tmp_path, init_rel, init_content.encode("utf-8"))
    elif case == "extra-source-file":
        write(tmp_path, "src/example_tool/cli.py", "def main(): pass\n")
    elif case == "deleted-module-init":
        init_path.unlink()
    elif case == "injected-statement-same-line":
        _write_exact_bytes(tmp_path, init_rel, b'"""Example package."""\n\n__version__ = "1.25.1"; import os\n')
    elif case == "injected-statement-new-line":
        _write_exact_bytes(tmp_path, init_rel, b'"""Example package."""\n\n__version__ = "1.25.1"\nprint(1)\n')
    elif case == "unrelated-comment-edit":
        _write_exact_bytes(tmp_path, init_rel, b'"""Edited package."""\n\n__version__ = "1.25.1"\n')
    elif case == "whitespace-edit":
        _write_exact_bytes(tmp_path, init_rel, b'"""Example package."""\n\n__version__  = "1.25.1"\n')
    elif case == "line-ending-edit":
        _write_exact_bytes(tmp_path, init_rel, b'"""Example package."""\r\n\r\n__version__ = "1.25.1"\r\n')
    elif case == "version-mismatch-head":
        _write_exact_bytes(tmp_path, init_rel, b'"""Example package."""\n\n__version__ = "1.25.2"\n')
    elif case == "version-mismatch-base":
        _write_exact_bytes(tmp_path, init_rel, b'"""Example package."""\n\n__version__ = "1.25.1"\n')
    elif case == "dependency-edit":
        write(tmp_path, "pyproject.toml", project.replace("1.25.0", "1.25.1") + 'dependencies = ["httpx"]\n')
    elif case == "syntax-error":
        _write_exact_bytes(tmp_path, init_rel, b'def (:\n__version__ = "1.25.1"\n')

    head = commit(tmp_path, f"case {case}")
    if case == "missing-module-init":
        assert init_rel not in git(tmp_path, "diff", "--name-only", base, head).splitlines()
    elif case not in {"deleted-module-init", "line-ending-edit"}:
        blob = subprocess.check_output(["git", "-C", str(tmp_path), "show", f"{head}:{init_rel}"])
        assert b"\r\n" not in blob
    assert _run_classifier(tmp_path, base, head, "--profile", "python-module") == {"version_only": False}


@pytest.mark.parametrize(
    "case",
    ["init-executable", "init-symlink", "init-binary", "init-invalid-utf8"],
)
def test_python_module_profile_rejects_file_mode_symlink_and_binary_changes(tmp_path, case):
    """INVARIANT: File mode, symlink, or binary edits on src/<pkg>/__init__.py fail closed."""
    base, project, lock, init_content = _setup_python_module_repo(tmp_path)
    _write_python_module_bump(tmp_path, project=project, lock=lock, init_content=init_content)
    git(tmp_path, "add", "-A")

    target = "src/example_tool/__init__.py"
    if case == "init-executable":
        head = _commit_tree_with_entry(
            tmp_path, target, "100755", init_content.replace("1.25.0", "1.25.1").encode("utf-8"), base
        )
    elif case == "init-symlink":
        head = _commit_tree_with_entry(tmp_path, target, "120000", b"../../pyproject.toml", base)
    elif case == "init-binary":
        head = _commit_tree_with_entry(tmp_path, target, "100644", b'__version__ = "1.25.1"\x00\n', base)
    else:
        head = _commit_tree_with_entry(tmp_path, target, "100644", b'__version__ = "1.25.1"\xff\n', base)

    assert _run_classifier(tmp_path, base, head, "--profile", "python-module") == {"version_only": False}


@pytest.mark.parametrize(
    "raw",
    [
        b'if True:\n    __version__ = "1.25.0"\n',
        b'def f():\n    __version__ = "1.25.0"\n',
        b'class C:\n    __version__ = "1.25.0"\n',
        b'__version__ = "1.25.0"\n__version__ = "1.25.0"\n',
        b'__version__ = "1.25.0"\ndef f():\n    __version__ = "0.0.0"\n',
        b'other = __version__ = "1.25.0"\n',
        b'(__version__,) = ("1.25.0",)\n',
        b'(__version__ := "1.25.0")\n',
        b'__version__ = f"1.25.0"\n',
        b'__version__ = "1.25." "0"\n',
        b'__version__ = """1.25.0"""\n',
        b'__version__ = r"1.25.0"\n',
        b'__version__ = "\\x31.25.0"\n',
        b'__version__ = "1.25.0"\nfrom ._v import __version__\n',
        b'__version__ = "1.25.0"\ndel __version__\n',
        b'# -*- coding: latin-1 -*-\n__version__ = "1.25.0"\n',
        b'\xef\xbb\xbf__version__ = "1.25.0"\n',
        b'"""\n__version__ = "1.25.0"\n"""\n',
    ],
)
def test_module_init_parser_rejects_non_plain_or_non_unique_version_bindings(raw):
    """INVARIANT: _module_init_bytes accepts only plain UTF-8 with one unique top-level plain string __version__ literal."""
    with pytest.raises(ValueError):
        RELEASE_VERSION._module_init_bytes(raw, "1.25.0")


def _setup_python_workspace_repo(
    root: Path,
    *,
    root_name: str = "pytest-selective",
    members: tuple[tuple[str, str, str], ...] = (("declarations", "selective-deps", "editable"),),
    version: str = "1.11.1",
    root_source: str = "editable",
    include_lock_manifest: bool = True,
    with_changelog: bool = True,
    workspace_extra_toml: str = "",
) -> tuple[str, str, str, dict[str, str]]:
    _init_repo(root)
    members_toml = ", ".join(f'"{member_path}"' for member_path, _, _ in members)
    root_project = (
        f'[project]\nname = "{root_name}"\nversion = "{version}"\n'
        f'dependencies = ["thing==1.0.0"]\n\n'
        f"[tool.uv.workspace]\nmembers = [{members_toml}]\n{workspace_extra_toml}"
    )
    lock_parts = ["version = 1\n"]
    if include_lock_manifest:
        all_names = [RELEASE_VERSION.normalized_name(root_name)] + [
            RELEASE_VERSION.normalized_name(pkg_name) for _, pkg_name, _ in members
        ]
        manifest_entries = ", ".join(f'"{n}"' for n in all_names)
        lock_parts.append(f"[manifest]\nmembers = [{manifest_entries}]\n")
    lock_parts.append(
        f'[[package]]\nname = "{RELEASE_VERSION.normalized_name(root_name)}"\n'
        f'version = "{version}"\nsource = {{ {root_source} = "." }}\n'
    )
    member_projects: dict[str, str] = {}
    for member_path, pkg_name, member_source in members:
        member_project = f'[project]\nname = "{pkg_name}"\nversion = "{version}"\ndependencies = ["pydantic>=2"]\n'
        member_projects[member_path] = member_project
        write(root, f"{member_path}/pyproject.toml", member_project)
        lock_parts.append(
            f'[[package]]\nname = "{RELEASE_VERSION.normalized_name(pkg_name)}"\n'
            f'version = "{version}"\nsource = {{ {member_source} = "{member_path}" }}\n'
        )
    lock_parts.append(
        '[[package]]\nname = "thing"\nversion = "1.0.0"\nsource = { registry = "https://pypi.org/simple" }\n'
    )
    lock = "".join(lock_parts)
    write(root, "pyproject.toml", root_project)
    write(root, "uv.lock", lock)
    write(root, ".release-please-manifest.json", json.dumps({".": version}, indent=2) + "\n")
    if with_changelog:
        write(root, "CHANGELOG.md", f"# Changelog\n\n## {version}\n")
    return commit(root, "base"), root_project, lock, member_projects


def _write_python_workspace_bump(
    root: Path,
    *,
    root_project: str,
    lock: str,
    member_projects: dict[str, str],
    old_version: str = "1.11.1",
    new_version: str = "1.11.2",
    update_changelog: bool = True,
) -> None:
    write(root, "pyproject.toml", root_project.replace(f'version = "{old_version}"', f'version = "{new_version}"'))
    for member_path, member_project in member_projects.items():
        write(
            root,
            f"{member_path}/pyproject.toml",
            member_project.replace(f'version = "{old_version}"', f'version = "{new_version}"'),
        )
    write(root, "uv.lock", lock.replace(f'version = "{old_version}"', f'version = "{new_version}"'))
    write(root, ".release-please-manifest.json", json.dumps({".": new_version}, indent=2) + "\n")
    if update_changelog:
        write(root, "CHANGELOG.md", f"# Changelog\n\n## {new_version}\n* perf: release\n")


@pytest.mark.parametrize(
    "case, root_name, members, root_source, include_lock_manifest, update_changelog",
    [
        (
            "single-editable-member-with-manifest",
            "Pytest_Selective",
            (("declarations", "Selective.Deps", "editable"),),
            "editable",
            True,
            True,
        ),
        (
            "multi-nested-mixed-sources-no-changelog",
            "workspace-root",
            (
                ("packages/core_lib", "core-lib", "editable"),
                ("libs/cli-tools", "cli_tools", "virtual"),
            ),
            "virtual",
            True,
            False,
        ),
        (
            "single-member-without-lock-manifest",
            "workspace-root",
            (("_internal/sub.pkg", "sub-pkg", "editable"),),
            "editable",
            False,
            True,
        ),
    ],
)
def test_python_workspace_profile_accepts_valid_workspace_release_transitions(
    tmp_path, case, root_name, members, root_source, include_lock_manifest, update_changelog
):
    """INVARIANT: python-workspace accepts synchronized stable increases across root and all explicit relative members."""
    base, root_project, lock, member_projects = _setup_python_workspace_repo(
        tmp_path,
        root_name=root_name,
        members=members,
        version="1.11.1",
        root_source=root_source,
        include_lock_manifest=include_lock_manifest,
        with_changelog=update_changelog,
    )
    _write_python_workspace_bump(
        tmp_path,
        root_project=root_project,
        lock=lock,
        member_projects=member_projects,
        old_version="1.11.1",
        new_version="1.11.2",
        update_changelog=update_changelog,
    )
    head = commit(tmp_path, f"case {case}")
    assert _run_classifier(tmp_path, base, head, "--profile", "python-workspace") == {
        "version_only": True,
        "version": "1.11.2",
    }


def test_python_workspace_profile_verifies_pr_head_merge_commit_and_shallow_depth(tmp_path):
    """INVARIANT: python-workspace enforces exact (base, pr_head) merge parentage; depth-1 fails closed, depth-2 succeeds."""
    origin = tmp_path / "origin"
    base, root_project, lock, member_projects = _setup_python_workspace_repo(origin)

    def bump():
        _write_python_workspace_bump(origin, root_project=root_project, lock=lock, member_projects=member_projects)

    pr_head, merge_sha = merge_pr(origin, base=base, mutate=bump)
    assert _run_classifier(origin, base, merge_sha, "--profile", "python-workspace", "--pr-head", pr_head) == {
        "version_only": True,
        "version": "1.11.2",
    }
    assert _run_classifier(origin, base, merge_sha, "--profile", "python-workspace", "--pr-head", base) == {
        "version_only": False,
    }

    depth1 = tmp_path / "depth1"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin.as_posix()}", str(depth1)], check=True)
    assert _run_classifier(depth1, base, merge_sha, "--profile", "python-workspace", "--pr-head", pr_head) == {
        "version_only": False,
    }

    depth2 = tmp_path / "depth2"
    subprocess.run(["git", "clone", "-q", "--depth", "2", f"file://{origin.as_posix()}", str(depth2)], check=True)
    assert _run_classifier(depth2, base, merge_sha, "--profile", "python-workspace", "--pr-head", pr_head) == {
        "version_only": True,
        "version": "1.11.2",
    }


@pytest.mark.parametrize(
    "case, workspace_toml",
    [
        ("missing-workspace-table", ""),
        ("empty-members", "[tool.uv.workspace]\nmembers = []\n"),
        ("non-list-members", '[tool.uv.workspace]\nmembers = "declarations"\n'),
        ("duplicate-member", '[tool.uv.workspace]\nmembers = ["declarations", "declarations"]\n'),
        ("case-colliding-member", '[tool.uv.workspace]\nmembers = ["Declarations", "declarations"]\n'),
        ("glob-star", '[tool.uv.workspace]\nmembers = ["packages/*"]\n'),
        ("glob-question", '[tool.uv.workspace]\nmembers = ["packages/?"]\n'),
        ("glob-brackets", '[tool.uv.workspace]\nmembers = ["packages/[a]"]\n'),
        ("glob-braces", '[tool.uv.workspace]\nmembers = ["packages/{a,b}"]\n'),
        ("parent-traversal", '[tool.uv.workspace]\nmembers = ["../declarations"]\n'),
        ("nested-traversal", '[tool.uv.workspace]\nmembers = ["packages/../declarations"]\n'),
        ("dot-relative-prefix", '[tool.uv.workspace]\nmembers = ["./declarations"]\n'),
        ("dot-root-member", '[tool.uv.workspace]\nmembers = ["."]\n'),
        ("leading-slash", '[tool.uv.workspace]\nmembers = ["/declarations"]\n'),
        ("trailing-slash", '[tool.uv.workspace]\nmembers = ["declarations/"]\n'),
        ("double-slash", '[tool.uv.workspace]\nmembers = ["packages//core"]\n'),
        ("backslash-separator", '[tool.uv.workspace]\nmembers = ["packages\\\\core"]\n'),
        ("windows-drive", '[tool.uv.workspace]\nmembers = ["C:/declarations"]\n'),
        ("hidden-dir-member", '[tool.uv.workspace]\nmembers = [".hidden"]\n'),
        ("double-dot-in-name", '[tool.uv.workspace]\nmembers = ["foo..bar"]\n'),
        ("workspace-exclude-nonempty", '[tool.uv.workspace]\nmembers = ["declarations"]\nexclude = ["scratch"]\n'),
    ],
)
def test_python_workspace_profile_rejects_invalid_workspace_member_declarations(tmp_path, case, workspace_toml):
    """INVARIANT: python-workspace rejects missing, empty, duplicate, glob, traversal, non-canonical, or excluded member declarations."""
    _init_repo(tmp_path)
    root_project = f'[project]\nname = "pytest-selective"\nversion = "1.11.1"\n\n{workspace_toml}'
    member_project = '[project]\nname = "selective-deps"\nversion = "1.11.1"\n'
    lock = (
        'version = 1\n'
        '[[package]]\nname = "pytest-selective"\nversion = "1.11.1"\nsource = { editable = "." }\n'
        '[[package]]\nname = "selective-deps"\nversion = "1.11.1"\nsource = { editable = "declarations" }\n'
    )
    write(tmp_path, "pyproject.toml", root_project)
    write(tmp_path, "declarations/pyproject.toml", member_project)
    write(tmp_path, "uv.lock", lock)
    write(tmp_path, ".release-please-manifest.json", '{".": "1.11.1"}\n')
    base = commit(tmp_path, "base")

    write(tmp_path, "pyproject.toml", root_project.replace("1.11.1", "1.11.2"))
    write(tmp_path, "declarations/pyproject.toml", member_project.replace("1.11.1", "1.11.2"))
    write(tmp_path, "uv.lock", lock.replace("1.11.1", "1.11.2"))
    write(tmp_path, ".release-please-manifest.json", '{".": "1.11.2"}\n')
    head = commit(tmp_path, f"case {case}")
    assert _run_classifier(tmp_path, base, head, "--profile", "python-workspace") == {"version_only": False}


@pytest.mark.parametrize(
    "case",
    [
        "missing-member-bump",
        "partial-multi-member-bump",
        "extra-undeclared-member-pyproject",
        "extra-source-file",
        "member-changelog-modified",
        "members-list-changed",
        "nested-member-workspace",
        "member-version-mismatch-head",
        "member-version-mismatch-base",
        "member-dependency-edit",
        "member-comment-edit",
        "member-name-edit",
        "duplicate-package-name-with-root",
        "duplicate-package-name-between-members",
        "downgrade",
        "unchanged",
        "prerelease",
        "leading-zero",
        "extra-manifest-key",
        "lock-member-version-mismatch",
        "lock-member-source-kind-flip",
        "lock-member-wrong-source-path",
        "lock-member-registry-source",
        "lock-swapped-root-and-member-sources",
        "lock-duplicate-member-package",
        "lock-leading-alternate-header",
        "lock-unexpected-package-at-member-source",
        "lock-unexpected-directory-source-at-member",
        "lock-manifest-members-extra",
        "lock-manifest-members-missing",
        "lock-trailing-manifest-members-extra",
        "lock-unrelated-dependency-edit",
        "added-member-pyproject",
        "deleted-member-pyproject",
        "root-dependency-edit",
    ],
)
def test_python_workspace_profile_rejects_version_lock_and_content_violations(tmp_path, case):
    """INVARIANT: python-workspace fails closed on unsynchronized bumps, lock/source ambiguity, member drift, or extra edits."""
    if case == "added-member-pyproject":
        _init_repo(tmp_path)
        root_project = '[project]\nname = "root-pkg"\nversion = "1.11.1"\n[tool.uv.workspace]\nmembers = ["declarations"]\n'
        lock = (
            'version = 1\n[[package]]\nname = "root-pkg"\nversion = "1.11.1"\nsource = { editable = "." }\n'
            '[[package]]\nname = "selective-deps"\nversion = "1.11.1"\nsource = { editable = "declarations" }\n'
        )
        write(tmp_path, "pyproject.toml", root_project)
        write(tmp_path, "uv.lock", lock)
        write(tmp_path, ".release-please-manifest.json", '{".": "1.11.1"}\n')
        base = commit(tmp_path, "base")
        write(tmp_path, "pyproject.toml", root_project.replace("1.11.1", "1.11.2"))
        write(tmp_path, "declarations/pyproject.toml", '[project]\nname = "selective-deps"\nversion = "1.11.2"\n')
        write(tmp_path, "uv.lock", lock.replace("1.11.1", "1.11.2"))
        write(tmp_path, ".release-please-manifest.json", '{".": "1.11.2"}\n')
        head = commit(tmp_path, "add member")
        assert _run_classifier(tmp_path, base, head, "--profile", "python-workspace") == {"version_only": False}
        return

    members: tuple[tuple[str, str, str], ...] = (("declarations", "selective-deps", "editable"),)
    if case in {"partial-multi-member-bump", "duplicate-package-name-between-members"}:
        second_name = "Selective_Deps" if case == "duplicate-package-name-between-members" else "extra-deps"
        members = (("declarations", "selective-deps", "editable"), ("extra", second_name, "editable"))
    elif case == "duplicate-package-name-with-root":
        members = (("declarations", "Pytest_Selective", "editable"),)

    base, root_project, lock, member_projects = _setup_python_workspace_repo(tmp_path, members=members)

    if case == "member-version-mismatch-base":
        write(tmp_path, "declarations/pyproject.toml", member_projects["declarations"].replace("1.11.1", "1.11.0"))
        base = commit(tmp_path, "desynced base")
    elif case == "nested-member-workspace":
        nested = member_projects["declarations"] + '[tool.uv.workspace]\nmembers = ["sub"]\n'
        member_projects["declarations"] = nested
        write(tmp_path, "declarations/pyproject.toml", nested)
        base = commit(tmp_path, "nested workspace base")
    elif case == "extra-manifest-key":
        write(tmp_path, ".release-please-manifest.json", '{".": "1.11.1", "declarations": "1.11.1"}\n')
        base = commit(tmp_path, "multi-key manifest base")
    elif case == "lock-member-wrong-source-path":
        lock = lock.replace('editable = "declarations"', 'editable = "other"')
        write(tmp_path, "uv.lock", lock)
        base = commit(tmp_path, "wrong member source base")
    elif case == "lock-member-registry-source":
        lock = lock.replace('editable = "declarations"', 'registry = "https://pypi.org/simple"')
        write(tmp_path, "uv.lock", lock)
        base = commit(tmp_path, "registry member base")
    elif case == "lock-swapped-root-and-member-sources":
        lock = (
            lock.replace('editable = "."', 'editable = "__TEMP__"', 1)
            .replace('editable = "declarations"', 'editable = "."', 1)
            .replace('editable = "__TEMP__"', 'editable = "declarations"', 1)
        )
        write(tmp_path, "uv.lock", lock)
        base = commit(tmp_path, "swapped sources base")
    elif case == "lock-leading-alternate-header":
        # TOML accepts whitespace here. A line-based split alone misses this duplicate.
        hidden = '[[ package ]]\nname = "selective-deps"\nversion = "0.9.0"\nsource = { editable = "declarations" }\n'
        lock = lock.replace("[[package]]", hidden + "[[package]]", 1)
        write(tmp_path, "uv.lock", lock)
        base = commit(tmp_path, "leading package with noncanonical header")
    elif case == "lock-duplicate-member-package":
        lock += '[[package]]\nname = "selective-deps"\nversion = "1.11.1"\nsource = { editable = "declarations" }\n'
        write(tmp_path, "uv.lock", lock)
        base = commit(tmp_path, "dup member lock base")
    elif case == "lock-unexpected-package-at-member-source":
        lock += '[[package]]\nname = "shadow-pkg"\nversion = "1.0.0"\nsource = { editable = "declarations" }\n'
        write(tmp_path, "uv.lock", lock)
        base = commit(tmp_path, "shadow source base")
    elif case == "lock-unexpected-directory-source-at-member":
        lock += '[[package]]\nname = "shadow-pkg"\nversion = "1.0.0"\nsource = { directory = "declarations" }\n'
        write(tmp_path, "uv.lock", lock)
        base = commit(tmp_path, "shadow directory source base")
    elif case == "lock-manifest-members-extra":
        lock = lock.replace(
            'members = ["pytest-selective", "selective-deps"]',
            'members = ["pytest-selective", "selective-deps", "ghost-pkg"]',
        )
        write(tmp_path, "uv.lock", lock)
        base = commit(tmp_path, "extra lock manifest base")
    elif case == "lock-manifest-members-missing":
        lock = lock.replace(
            'members = ["pytest-selective", "selective-deps"]',
            'members = ["pytest-selective"]',
        )
        write(tmp_path, "uv.lock", lock)
        base = commit(tmp_path, "missing lock manifest base")
    elif case == "lock-trailing-manifest-members-extra":
        lock = lock.replace('[manifest]\nmembers = ["pytest-selective", "selective-deps"]\n', "")
        lock += '\n[manifest]\nmembers = ["pytest-selective", "selective-deps", "ghost-pkg"]\n'
        write(tmp_path, "uv.lock", lock)
        base = commit(tmp_path, "trailing lock manifest base")

    new_version = {
        "downgrade": "1.11.0",
        "unchanged": "1.11.1",
        "prerelease": "1.11.2-rc.1",
        "leading-zero": "01.11.2",
    }.get(case, "1.11.2")

    _write_python_workspace_bump(
        tmp_path,
        root_project=root_project,
        lock=lock,
        member_projects=member_projects,
        old_version="1.11.1",
        new_version=new_version,
    )

    if case == "missing-member-bump":
        write(tmp_path, "declarations/pyproject.toml", member_projects["declarations"])
    elif case == "partial-multi-member-bump":
        write(tmp_path, "extra/pyproject.toml", member_projects["extra"])
    elif case == "extra-undeclared-member-pyproject":
        write(tmp_path, "other/pyproject.toml", '[project]\nname = "other"\nversion = "1.11.2"\n')
    elif case == "extra-source-file":
        write(tmp_path, "declarations/src/selective_deps/__init__.py", '__version__ = "1.11.2"\n')
    elif case == "member-changelog-modified":
        write(tmp_path, "declarations/CHANGELOG.md", "# Changelog\n## 1.11.2\n")
    elif case == "members-list-changed":
        write(
            tmp_path,
            "pyproject.toml",
            (tmp_path / "pyproject.toml").read_text(encoding="utf-8").replace('["declarations"]', '["declarations", "extra"]'),
        )
    elif case == "member-version-mismatch-head":
        write(tmp_path, "declarations/pyproject.toml", member_projects["declarations"].replace("1.11.1", "1.11.3"))
    elif case == "member-dependency-edit":
        write(
            tmp_path,
            "declarations/pyproject.toml",
            (tmp_path / "declarations/pyproject.toml").read_text(encoding="utf-8").replace("pydantic>=2", "pydantic>=2.12"),
        )
    elif case == "member-comment-edit":
        write(
            tmp_path,
            "declarations/pyproject.toml",
            (tmp_path / "declarations/pyproject.toml").read_text(encoding="utf-8") + "# extra comment\n",
        )
    elif case == "member-name-edit":
        write(
            tmp_path,
            "declarations/pyproject.toml",
            (tmp_path / "declarations/pyproject.toml").read_text(encoding="utf-8").replace("selective-deps", "Selective_Deps"),
        )
    elif case == "extra-manifest-key":
        write(tmp_path, ".release-please-manifest.json", '{".": "1.11.2", "declarations": "1.11.1"}\n')
    elif case == "lock-member-version-mismatch":
        write(
            tmp_path,
            "uv.lock",
            lock.replace('version = "1.11.1"', 'version = "1.11.2"', 1),
        )
    elif case == "lock-member-source-kind-flip":
        write(
            tmp_path,
            "uv.lock",
            (tmp_path / "uv.lock").read_text(encoding="utf-8").replace('editable = "declarations"', 'virtual = "declarations"'),
        )
    elif case == "lock-unrelated-dependency-edit":
        write(
            tmp_path,
            "uv.lock",
            (tmp_path / "uv.lock").read_text(encoding="utf-8").replace('version = "1.0.0"', 'version = "1.0.1"'),
        )
    elif case == "deleted-member-pyproject":
        (tmp_path / "declarations/pyproject.toml").unlink()
    elif case == "root-dependency-edit":
        write(
            tmp_path,
            "pyproject.toml",
            (tmp_path / "pyproject.toml").read_text(encoding="utf-8").replace("thing==1.0.0", "thing==1.0.1"),
        )

    head = commit(tmp_path, f"case {case}")
    assert _run_classifier(tmp_path, base, head, "--profile", "python-workspace") == {"version_only": False}


@pytest.mark.parametrize(
    "case",
    ["member-executable", "member-symlink", "member-binary", "member-invalid-utf8"],
)
def test_python_workspace_profile_rejects_file_mode_symlink_and_binary_changes(tmp_path, case):
    """INVARIANT: File mode, symlink, or binary edits on <member>/pyproject.toml fail closed."""
    base, root_project, lock, member_projects = _setup_python_workspace_repo(tmp_path)
    _write_python_workspace_bump(tmp_path, root_project=root_project, lock=lock, member_projects=member_projects)
    git(tmp_path, "add", "-A")

    target = "declarations/pyproject.toml"
    bumped_bytes = member_projects["declarations"].replace("1.11.1", "1.11.2").encode("utf-8")
    if case == "member-executable":
        head = _commit_tree_with_entry(tmp_path, target, "100755", bumped_bytes, base)
    elif case == "member-symlink":
        head = _commit_tree_with_entry(tmp_path, target, "120000", b"../pyproject.toml", base)
    elif case == "member-binary":
        head = _commit_tree_with_entry(tmp_path, target, "100644", bumped_bytes + b"\x00", base)
    else:
        head = _commit_tree_with_entry(tmp_path, target, "100644", bumped_bytes + b"\xff", base)

    assert _run_classifier(tmp_path, base, head, "--profile", "python-workspace") == {"version_only": False}


def test_profiles_are_strictly_isolated_and_legacy_default_is_unchanged(tmp_path):
    """INVARIANT: Each profile accepts only its own release shape, legacy 2-arg remains python, and unknown profiles fail closed."""
    repos: dict[str, tuple[Path, str, str, str]] = {}

    py_repo = tmp_path / "python"
    _init_repo(py_repo)
    project = '[project]\nname = "example"\nversion = "1.0.0"\n'
    lock = 'version = 1\n[[package]]\nname = "example"\nversion = "1.0.0"\nsource = { editable = "." }\n'
    write(py_repo, "pyproject.toml", project)
    write(py_repo, "uv.lock", lock)
    write(py_repo, ".release-please-manifest.json", '{".": "1.0.0"}\n')
    write(py_repo, "CHANGELOG.md", "# Changelog\n")
    py_base = commit(py_repo, "base")
    write(py_repo, "pyproject.toml", project.replace("1.0.0", "1.1.0"))
    write(py_repo, "uv.lock", lock.replace("1.0.0", "1.1.0"))
    write(py_repo, ".release-please-manifest.json", '{".": "1.1.0"}\n')
    write(py_repo, "CHANGELOG.md", "# Changelog\n## 1.1.0\n")
    repos["python"] = (py_repo, py_base, commit(py_repo, "release"), "python")

    pm_repo = tmp_path / "python-module"
    pm_base, pm_proj, pm_lock, pm_init = _setup_python_module_repo(pm_repo)
    _write_python_module_bump(pm_repo, project=pm_proj, lock=pm_lock, init_content=pm_init)
    repos["python-module"] = (pm_repo, pm_base, commit(pm_repo, "release"), "python-module")

    pw_repo = tmp_path / "python-workspace"
    pw_base, pw_proj, pw_lock, pw_members = _setup_python_workspace_repo(pw_repo)
    _write_python_workspace_bump(pw_repo, root_project=pw_proj, lock=pw_lock, member_projects=pw_members)
    repos["python-workspace"] = (pw_repo, pw_base, commit(pw_repo, "release"), "python-workspace")

    simple_repo = tmp_path / "simple"
    simple_base = _setup_simple_repo(simple_repo)
    write(simple_repo, ".release-please-manifest.json", '{".":"1.0.0"}\n')
    write(simple_repo, "CHANGELOG.md", "# Changelog\n\n## 1.0.0\n")
    repos["simple"] = (simple_repo, simple_base, commit(simple_repo, "release"), "simple")

    svc_repo = tmp_path / "services"
    svc_base, svc_manifest = _setup_services_repo(svc_repo)
    _write_alpha_bump(svc_repo, svc_manifest)
    repos["services"] = (svc_repo, svc_base, commit(svc_repo, "release"), "services")

    for name, (repo, base, head, expected_profile) in repos.items():
        legacy = _run_classifier(repo, base, head)
        assert legacy["version_only"] is (expected_profile == "python"), f"legacy mismatch for {name}"
        assert _run_classifier(repo, base, head, "--profile", "unknown") == {"version_only": False}
        for profile in ("python", "python-module", "python-workspace", "simple", "services"):
            actual = _run_classifier(repo, base, head, "--profile", profile)
            assert actual["version_only"] is (profile == expected_profile), (
                f"{name} repo under --profile {profile} returned {actual}"
            )
