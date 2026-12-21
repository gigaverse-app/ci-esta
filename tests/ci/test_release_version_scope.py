import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.testing.git_repo import commit, git, merge_pr, write

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "actions/resolve-lane-evidence/release_version.py"
PYTHON = sys.executable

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
