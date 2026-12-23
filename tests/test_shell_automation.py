"""End-to-end tests for the repository-maintenance shell scripts, run as
real bash subprocesses against temporary git repositories and directory
trees rather than mocked.

Developer: Manish Kumar <manish@omnibioai.org>
"""
import json
import os
import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def run_script(name, *args, input_text=None, cwd=None):
    """Run a repository shell script as a subprocess and capture its result."""
    return subprocess.run(["bash", str(ROOT / name), *map(str, args)], cwd=cwd, input=input_text, text=True, capture_output=True)


def test_check_unpushed_work_reports_clean_dirty_and_json(tmp_path):
    """Report one dirty repo with an untracked file in both the JSON
    output and the exit code."""
    repo = tmp_path / "omnibioai-demo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "--allow-empty", "-m", "init", "-q"], check=True)
    (repo / "dirty.txt").write_text("wip")
    output = tmp_path / "status.json"
    result = run_script("check_unpushed_work.sh", "--root", tmp_path, "--json", output, "--quiet")
    assert result.returncode == 0
    report = json.loads(output.read_text())
    assert report["total_repos"] == 1
    assert report["dirty_only"] == 1
    assert report["repos"][0]["untracked"] == 1


def test_check_unpushed_work_rejects_bad_root_and_unknown_option(tmp_path):
    """Exit with status 2 for a nonexistent --root and for an unrecognized
    CLI option."""
    assert run_script("check_unpushed_work.sh", "--root", tmp_path / "missing").returncode == 2
    assert run_script("check_unpushed_work.sh", "--not-an-option").returncode == 2


def test_update_ghcr_refs_dry_run_and_apply_are_isolated(tmp_path):
    """Leave the file untouched on a dry run, rewrite the GHCR namespace
    and create a .bak backup on --apply, and report no matches in a
    directory with nothing to rewrite."""
    target = tmp_path / "source.txt"
    target.write_text("ghcr.io/man4ish/tool\n")
    dry = run_script("update_ghcr_refs.sh", tmp_path, cwd=tmp_path)
    assert dry.returncode == 0
    assert "DRY RUN ONLY" in dry.stdout
    assert "ghcr.io/man4ish" in target.read_text()
    apply = run_script("update_ghcr_refs.sh", tmp_path, "--apply", input_text="YES\n", cwd=tmp_path)
    assert apply.returncode == 0
    assert "ghcr.io/omnibioai/tool" in target.read_text()
    assert (tmp_path / "source.txt.bak").exists()
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    (clean_dir / "source.txt").write_text("ghcr.io/omnibioai/tool\n")
    no_match = run_script("update_ghcr_refs.sh", clean_dir, cwd=clean_dir)
    assert no_match.returncode == 0
    assert "No references" in no_match.stdout


def test_update_ghcr_refs_generated_report_is_reprocessed_on_repeat_run(tmp_path):
    """Detect and reprocess the script's own previously generated matches
    report file on a second run instead of ignoring it."""
    target = tmp_path / "source.txt"
    target.write_text("ghcr.io/man4ish/tool\n")
    first = run_script("update_ghcr_refs.sh", tmp_path, cwd=tmp_path)
    assert first.returncode == 0
    repeated = run_script("update_ghcr_refs.sh", tmp_path, cwd=tmp_path)
    assert repeated.returncode == 0
    assert "ghcr_ref_matches.txt" in repeated.stdout


def test_split_general_corpus_in_temp_copy(tmp_path):
    """Split source files into fixed-size chunk directories, remove them
    from the source directory, and use the portable find/path idioms
    (no -printf, PWD-relative paths stripped) rather than GNU-only ones."""
    source = ROOT / "pubmed" / "split_general_corpus.sh"
    # The script sources ../ecosystem_path.sh, so copy it next to a pubmed/ dir,
    # and pin OMNIBIOAI_ROOT to a temp root: without it the copy would resolve
    # the real ecosystem root and move the real _general_corpus.
    utils = tmp_path / "utils"
    (utils / "pubmed").mkdir(parents=True)
    shutil.copy(ROOT / "ecosystem_path.sh", utils / "ecosystem_path.sh")
    script = utils / "pubmed" / "split.sh"
    text = source.read_text()
    for old, new in [
        ("CHUNK_SIZE=500000", "CHUNK_SIZE=2"),
        ("/tmp/gc_filelist.txt", f'"{tmp_path / "filelist.txt"}"'),
        ("/tmp/gc_chunk_", f'"{tmp_path / "gc_chunk_"}"'),
    ]:
        assert old in text
        text = text.replace(old, new)
    script.write_text(text)
    root = tmp_path / "root"
    src_dir = root / "data" / "PubMed" / "Abstracts" / "_general_corpus"
    src_dir.mkdir(parents=True)
    for number in range(5):
        (src_dir / f"{number}.json").write_text("{}")
    result = subprocess.run(["bash", str(script)], text=True, capture_output=True,
                            env={**os.environ, "OMNIBIOAI_ROOT": str(root)})
    assert result.returncode == 0, result.stderr
    assert len(list(src_dir.parent.glob("_general_corpus_chunk*/*.json"))) == 5
    assert not list(src_dir.glob("*.json"))
    assert "-printf" not in text
    assert '"${path#./}"' in text


def _plugin_sync_env(tmp_path, packages_page1, versions):
    """Fake curl/docker on PATH for check_plugin_image_sync.sh; curl logs every URL it is asked for."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "packages1.json").write_text(packages_page1)
    (tmp_path / "versions.json").write_text(versions)
    (bin_dir / "curl").write_text(f"""#!/bin/bash
url="${{@: -1}}"
echo "$url" >> {tmp_path}/curl.log
case "$url" in
  */rate_limit) echo '{{"resources":{{"core":{{"remaining":4000,"reset":0}}}}}}' ;;
  */versions*) cat {tmp_path}/versions.json ;;
  *page=1) cat {tmp_path}/packages1.json ;;
  *page=*) echo '[]' ;;
esac
""")
    (bin_dir / "docker").write_text("""#!/bin/bash
[ "$1" = images ] && echo "ghcr.io/omnibioai/omnibioai-plugin-demo:1.0.0"
[ "$1" = inspect ] && echo "2026-01-01T00:00:00Z"
""")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "GH_TOKEN": "test"}


def _run_plugin_sync(tmp_path, env):
    return subprocess.run(["bash", str(ROOT / "check_plugin_image_sync.sh")], cwd=tmp_path, env=env, text=True, capture_output=True, timeout=60)


def test_plugin_sync_stops_on_a_github_error_object(tmp_path):
    """A rate-limit error object on the package list ends the run with one [ERROR] line instead of paging forever."""
    env = _plugin_sync_env(tmp_path, '{"message": "API rate limit exceeded", "documentation_url": "x", "status": "403"}', "[]")
    result = _run_plugin_sync(tmp_path, env)
    assert result.returncode == 1
    assert "[ERROR] registry package list, page 1: API rate limit exceeded" in result.stdout
    assert "Cannot index" not in result.stderr
    assert len((tmp_path / "curl.log").read_text().splitlines()) == 1


def test_plugin_sync_reports_a_failed_version_lookup(tmp_path):
    """An error object from a version lookup is an unchecked image and a failed run, not "zero versions"."""
    env = _plugin_sync_env(tmp_path, '[{"name": "omnibioai-plugin-demo"}]', '{"message": "Not Found"}')
    result = _run_plugin_sync(tmp_path, env)
    assert result.returncode == 1
    assert "version lookup failed: Not Found" in result.stdout
    assert "SWEEP_COMPLETE: NO" in result.stdout
    assert "GAP-MISSING" not in result.stdout


def test_plugin_sync_happy_path(tmp_path):
    """A package on the registry pushed after the local build is OK and the run exits 0 with no error text."""
    env = _plugin_sync_env(tmp_path, '[{"name": "omnibioai-plugin-demo"}]', '[{"created_at": "2026-06-01T00:00:00Z"}]')
    result = _run_plugin_sync(tmp_path, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK (on registry, not stale): 1" in result.stdout
    assert "SWEEP_COMPLETE: yes" in result.stdout
    assert "error" not in result.stdout.lower()
