"""Tests for push_sifs.sh: the SIF filename -> package/tag mapping, the
local sha256 lookup, and dry-run/real runs against a fake oras on PATH
that keeps registry state as one manifest file per ref.

Developer: Manish Kumar <manish@omnibioai.org>
"""
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "push_sifs.sh"
REPO = "ghcr.io/omnibioai/omnibioai-sif"
SIF_LAYER = "application/vnd.sylabs.sif.layer.v1.sif"
TAR_LAYER = "application/vnd.oci.image.layer.v1.tar"
PUSH_OPTS = "push --config /dev/null:application/vnd.sylabs.sif.config.v1+json"


def call(function, *args, cwd=None):
    """Source push_sifs.sh without running main and call one function."""
    return subprocess.run(["bash", "-c", 'source "$1"; shift; "$@"', "bash", str(SCRIPT), function, *args], cwd=cwd, text=True, capture_output=True)


@pytest.mark.parametrize("arch, base, name", [
    ("arm64", "InterProScan_arm64.sif", "interproscan"),
    ("arm64", "bwa-mem2_arm64.sif", "bwa-mem2"),
    ("amd64", "fastp_x86_x86_64.sif", "fastp_x86"),
    ("amd64", "snp_dists_x86_x86_64.sif", "snp_dists_x86"),
])
def test_sif_name_maps_each_arch(arch, base, name):
    result = call("sif_name", arch, base)
    assert result.returncode == 0
    assert result.stdout.strip() == name


@pytest.mark.parametrize("arch, base", [
    ("amd64", "fastp_arm64.sif"),
    ("arm64", "fastp_x86_64.sif"),
    ("amd64", "_x86_64.sif"),
    ("arm64", "bad name_arm64.sif"),
    ("arm64", "trailing-_arm64.sif"),
    ("x86_64", "fastp_x86_64.sif"),
])
def test_sif_name_rejects_other_arch_and_invalid_names(arch, base):
    assert call("sif_name", arch, base).returncode != 0


def test_tag_suffix_and_immutable_tag():
    assert call("sif_suffix", "arm64").stdout.strip() == "_arm64.sif"
    assert call("sif_suffix", "amd64").stdout.strip() == "_x86_64.sif"
    assert call("immutable_tag", "amd64", "033b0682629ff21ab9c5").stdout.strip() == "amd64-033b0682629f"


def test_local_sha256_prefers_manifest_then_sums_then_computes(tmp_path):
    (tmp_path / "a_x86_64.sif").write_bytes(b"a")
    (tmp_path / "b_x86_64.sif").write_bytes(b"b")
    (tmp_path / "c_x86_64.sif").write_bytes(b"c")
    (tmp_path / "MANIFEST.tsv").write_text("tool_id\tsif\tsif_sha256\na\ta_x86_64.sif\t" + "1" * 64 + "\n")
    (tmp_path / "SHA256SUMS").write_text("1" * 64 + "  a_x86_64.sif\n" + "2" * 64 + " *b_x86_64.sif\n")
    assert call("local_sha256", "a_x86_64.sif", cwd=tmp_path).stdout == "1" * 64 + "\tMANIFEST.tsv\n"
    assert call("local_sha256", "b_x86_64.sif", cwd=tmp_path).stdout == "2" * 64 + "\tSHA256SUMS\n"
    assert call("local_sha256", "c_x86_64.sif", cwd=tmp_path).stdout == hashlib.sha256(b"c").hexdigest() + "\tcomputed\n"
    (tmp_path / "SHA256SUMS").write_text("3" * 64 + "  a_x86_64.sif\n")
    conflict = call("local_sha256", "a_x86_64.sif", cwd=tmp_path)
    assert conflict.returncode != 0
    assert "disagree" in conflict.stderr


FAKE_ORAS = r"""#!/bin/bash
state="$FAKE_ORAS_STATE"
echo "$*" >> "$state/calls.log"
echo "$1 ${DOCKER_CONFIG:-<unset>}" >> "$state/docker_config.log"
key() { echo "$1" | tr '/:' '__'; }
# Fault injection: a file $state/<name> holding N makes the next N calls misbehave.
fault() { local f="$state/$1" n; [ -s "$f" ] || return 1; n=$(cat "$f"); [ "$n" -gt 0 ] || return 1; echo $((n - 1)) > "$f"; }
case "$1" in
  login) fault hang-login && exec sleep 30
    # like the real oras: the login is stored in $DOCKER_CONFIG/config.json, else ~/.docker
    d="${DOCKER_CONFIG:-$HOME/.docker}"; mkdir -p "$d"; echo '{"auths":{"ghcr.io":{"auth":"dTp0"}}}' > "$d/config.json"; exit 0 ;;
  logout) exit 0 ;;
  manifest)
    ref="$3"
    fault reset-fetch && { echo "Error: read: connection reset by peer" >&2; exit 1; }
    [[ "$ref" == *broken* ]] && { echo "Error: unauthorized: denied" >&2; exit 1; }
    [ -f "$state/$(key "$ref")" ] || { echo "Error: $ref: not found" >&2; exit 1; }
    cat "$state/$(key "$ref")" ;;
  push)
    fault hang-push && exec sleep 30
    shift
    [[ "$1" == --config ]] && shift 2
    target="$1"; file="${2%%:*}"; mt="${2#*:}"
    [[ "$2" == *:* ]] || mt=application/vnd.oci.image.layer.v1.tar
    [[ "$file" == */* ]] && { echo "path validation: $file" >&2; exit 1; }
    sha=$(sha256sum "$file" | cut -d' ' -f1)
    repo="${target%:*}"; tags="${target##*:}"
    for t in ${tags//,/ }; do
      printf '{"config":{"digest":"sha256:e3b0c442","size":0},"layers":[{"digest":"sha256:%s","mediaType":"%s","size":%s}],"pushed":"%s"}' "$sha" "$mt" "$(stat -c %s "$file")" "$RANDOM" > "$state/$(key "$repo:$t")"
    done ;;
  cp)
    shift; [[ "$1" == -d ]] && shift
    src="$1"; dst="$2"; repo="${dst%:*}"; tags="${dst##*:}"
    fault hang-cp && exec sleep 30
    [ -f "$state/$(key "$src")" ] || { echo "Error: $src: not found" >&2; exit 1; }
    # debug-style output; the header line must never reach the kept evidence log
    echo '> Request URL: "https://ghcr.io/v2/omnibioai/x/blobs/uploads/?mount=sha256:aa&from=omnibioai/y"'
    echo '> Request method: "POST"'
    echo '   "Authorization": "Bearer SECRET-TOKEN"'
    d12=$(jq -r '.layers[0].digest' "$state/$(key "$src")" | cut -c8-19)
    if fault upload-cp; then
      echo '> Request URL: "https://ghcr.io/v2/omnibioai/x/blobs/uploads/0f1e-77?_state=abc"'
      echo '> Request method: "PUT"'
      echo "Copied  $d12 blob.sif"
    else
      echo "Mounted $d12 blob.sif"
    fi
    for t in ${tags//,/ }; do cp "$state/$(key "$src")" "$state/$(key "$repo:$t")"; done ;;
  tag)
    src="$2"; repo="${src%:*}"
    cp "$state/$(key "$src")" "$state/$(key "$repo:$3")" ;;
  resolve)
    echo "sha256:$(sha256sum "$state/$(key "$2")" | cut -d' ' -f1)" ;;
esac
"""


@pytest.fixture
def registry(tmp_path):
    """A fake oras/registry plus a SIF dir; returns a helper namespace."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "oras").write_text(FAKE_ORAS)
    (bin_dir / "oras").chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    sifs = tmp_path / "sifs"
    sifs.mkdir()

    class Registry:
        dir = sifs
        log = tmp_path / "notes" / "ghcr" / "push.tsv"
        home = tmp_path / "home"
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_ORAS_STATE": str(state), "GH_USER": "u", "GH_TOKEN": "t",
               "RETRY_DELAY": "0", "HOME": str(home)}
        env.pop("DOCKER_CONFIG", None)

        @staticmethod
        def put(ref, content, media_type=SIF_LAYER):
            """Seed a remote ref whose single layer is the sha256 of content."""
            sha = hashlib.sha256(content).hexdigest()
            (state / ref.replace("/", "_").replace(":", "_")).write_text(json.dumps({"layers": [{"digest": f"sha256:{sha}", "mediaType": media_type}]}))

        @staticmethod
        def has(ref):
            return (state / ref.replace("/", "_").replace(":", "_")).exists()

        @staticmethod
        def fault(name, count):
            """Make the fake oras misbehave on its next `count` calls of one kind."""
            (state / name).write_text(str(count))

        @staticmethod
        def env_home():
            return Path(Registry.env["HOME"])

        @staticmethod
        def state_file(name):
            return state / name

        @staticmethod
        def calls():
            path = state / "calls.log"
            return path.read_text().splitlines() if path.exists() else []

        @staticmethod
        def run(*args, cwd=None):
            return subprocess.run(["bash", str(SCRIPT), *map(str, args)], cwd=cwd or tmp_path, env=Registry.env, text=True, capture_output=True, timeout=60)

    return Registry


def _seed_amd64_dir(reg):
    """new / updated / up-to-date / immutable-missing / excluded / wrong-arch SIFs."""
    for stem in ("fresh", "changed", "current", "legacy", "licensed"):
        (reg.dir / f"{stem}_x86_x86_64.sif").write_bytes(stem.encode())
    (reg.dir / "other_arm64.sif").write_bytes(b"arm")
    sha = {stem: hashlib.sha256(stem.encode()).hexdigest()[:12] for stem in ("current", "legacy")}
    reg.put(f"{REPO}/changed_x86:amd64", b"old build")
    reg.put(f"{REPO}/current_x86:amd64", b"current")
    reg.put(f"{REPO}/current_x86:amd64-{sha['current']}", b"current")
    reg.put(f"{REPO}/legacy_x86:amd64", b"legacy")
    exclude = reg.dir.parent / "exclude.txt"
    exclude.write_text("# licence: no redistribution\nlicensed_x86   # by package name\n")
    return exclude, sha


def test_dry_run_lists_actions_and_pushes_nothing(registry):
    exclude, sha = _seed_amd64_dir(registry)
    result = registry.run("--arch", "amd64", "--dry-run", "--exclude-file", exclude, "--log", registry.log, registry.dir)
    assert result.returncode == 0, result.stdout + result.stderr
    out = result.stdout
    assert "[would-new] fresh_x86_x86_64.sif" in out and ":amd64 does not exist" in out
    assert "[would-updated] changed_x86_x86_64.sif" in out
    assert "[up-to-date] current_x86_x86_64.sif" in out
    assert f"[would-immutable-added] legacy_x86_x86_64.sif" in out and f"adding missing :amd64-{sha['legacy']}" in out
    assert "[excluded] licensed_x86_x86_64.sif" in out
    assert "[no-match] other_arm64.sif" in out
    assert f"oras {PUSH_OPTS} {REPO}/fresh_x86:amd64,amd64-" in out
    assert f"fresh_x86_x86_64.sif:{SIF_LAYER}" in out
    calls = registry.calls()
    assert not [c for c in calls if c.split()[0] in ("push", "tag")]
    assert calls[0].startswith("login") and not [c for c in calls if c.startswith("logout")]
    assert not registry.log.exists()


def test_real_run_pushes_bare_filenames_and_records_digests(registry):
    exclude, sha = _seed_amd64_dir(registry)
    result = registry.run("--arch", "amd64", "--exclude-file", exclude, "--log", registry.log, registry.dir)
    assert result.returncode == 0, result.stdout + result.stderr
    fresh_sha = hashlib.sha256(b"fresh").hexdigest()
    assert f"{PUSH_OPTS} {REPO}/fresh_x86:amd64,amd64-{fresh_sha[:12]} fresh_x86_x86_64.sif:{SIF_LAYER}" in registry.calls()
    assert f"tag {REPO}/legacy_x86:amd64 amd64-{sha['legacy']}" in registry.calls()
    assert registry.has(f"{REPO}/changed_x86:amd64-{hashlib.sha256(b'changed').hexdigest()[:12]}")
    assert not [c for c in registry.calls() if c.startswith("logout")]
    rows = [line.split("\t") for line in registry.log.read_text().splitlines()]
    header = rows[0]
    assert header == ["utc_time", "arch", "sif", "name", "tag", "immutable_tag", "local_sha256", "sha_source", "action", "remote_digest"]
    by_name = {row[3]: dict(zip(header, row)) for row in rows[1:]}
    assert set(by_name) == {"fresh_x86", "changed_x86", "legacy_x86"}
    assert by_name["fresh_x86"]["action"] == "new"
    assert by_name["fresh_x86"]["local_sha256"] == fresh_sha
    assert by_name["fresh_x86"]["sha_source"] == "computed"
    assert by_name["changed_x86"]["action"] == "updated"
    assert by_name["legacy_x86"]["action"] == "immutable-added"
    assert all(row["remote_digest"].startswith("sha256:") for row in by_name.values())
    assert (registry.log.parent / "push.skipped.txt").read_text().split() == ["licensed_x86_x86_64.sif", "other_arm64.sif"]
    assert not list(registry.dir.glob("*.tsv")) and not list(registry.dir.glob("*.txt"))

    again = registry.run("--arch", "amd64", "--exclude-file", exclude, "--log", registry.log, registry.dir)
    assert again.returncode == 0
    assert "Already up to date:           4" in again.stdout


def test_arm64_default_keeps_existing_tag_convention(registry):
    (registry.dir / "InterProScan_arm64.sif").write_bytes(b"ips")
    (registry.dir / "fastp_x86_x86_64.sif").write_bytes(b"x86")
    result = registry.run("--log", registry.log, registry.dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert registry.has(f"{REPO}/interproscan:arm64")
    assert registry.has(f"{REPO}/interproscan:arm64-{hashlib.sha256(b'ips').hexdigest()[:12]}")
    assert "[no-match] fastp_x86_x86_64.sif" in result.stdout


def test_registry_error_and_immutable_conflict_fail_the_run(registry):
    (registry.dir / "broken_arm64.sif").write_bytes(b"b")
    (registry.dir / "clash_arm64.sif").write_bytes(b"c")
    registry.put(f"{REPO}/clash:arm64-{hashlib.sha256(b'c').hexdigest()[:12]}", b"something else")
    result = registry.run("--log", registry.log, registry.dir)
    assert result.returncode == 1
    assert "!! broken_arm64.sif: could not inspect" in result.stdout
    assert "!! clash_arm64.sif:" in result.stdout and "does not contain" in result.stdout
    assert not [c for c in registry.calls() if c.split()[0] in ("push", "tag")]
    assert not [c for c in registry.calls() if c.startswith("logout")]


def test_rejects_log_inside_sif_dir_bad_arch_and_missing_exclude_file(registry):
    inside = registry.run("--log", registry.dir / "sub" / "push.tsv", registry.dir)
    assert inside.returncode == 2 and "inside SIF_DIR" in inside.stderr
    assert registry.run("--arch", "x86_64", registry.dir).returncode == 2
    assert registry.run("--exclude-file", registry.dir / "nope", "--log", registry.log, registry.dir).returncode == 2
    assert registry.calls() == []


def test_same_blob_with_another_media_type_is_retyped(registry):
    """A tag holding this file as a generic tar layer (how earlier pushes
    were made) is re-pushed as "retyped"; an immutable tag that is already
    a SIF layer is reused with oras tag instead of a new push."""
    (registry.dir / "old_arm64.sif").write_bytes(b"old")
    (registry.dir / "half_arm64.sif").write_bytes(b"half")
    (registry.dir / "good_arm64.sif").write_bytes(b"good")
    sha = {stem: hashlib.sha256(stem.encode()).hexdigest()[:12] for stem in ("old", "half", "good")}
    registry.put(f"{REPO}/old:arm64", b"old", TAR_LAYER)
    registry.put(f"{REPO}/half:arm64", b"half", TAR_LAYER)
    registry.put(f"{REPO}/half:arm64-{sha['half']}", b"half")
    registry.put(f"{REPO}/good:arm64", b"good")
    registry.put(f"{REPO}/good:arm64-{sha['good']}", b"good", TAR_LAYER)

    dry = registry.run("--dry-run", "--log", registry.log, registry.dir)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert f"[would-retyped] old_arm64.sif" in dry.stdout and f"holds this file as {TAR_LAYER}, not {SIF_LAYER}" in dry.stdout
    assert "Would push (retyped):        3" in dry.stdout

    result = registry.run("--log", registry.log, registry.dir)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = registry.calls()
    assert f"{PUSH_OPTS} {REPO}/old:arm64,arm64-{sha['old']} old_arm64.sif:{SIF_LAYER}" in calls
    assert f"tag {REPO}/half:arm64-{sha['half']} arm64" in calls
    assert f"tag {REPO}/good:arm64 arm64-{sha['good']}" in calls
    actions = [line.split("\t")[8] for line in registry.log.read_text().splitlines()[1:]]
    assert actions == ["retyped", "retyped", "retyped"]

    again = registry.run("--log", registry.log, registry.dir)
    assert "Already up to date:           3" in again.stdout


def test_immutable_tag_with_other_content_still_fails_whatever_its_type(registry):
    (registry.dir / "clash_arm64.sif").write_bytes(b"c")
    registry.put(f"{REPO}/clash:arm64-{hashlib.sha256(b'c').hexdigest()[:12]}", b"other", TAR_LAYER)
    result = registry.run("--log", registry.log, registry.dir)
    assert result.returncode == 1
    assert "does not contain" in result.stdout


def test_stalled_push_times_out_and_is_retried(registry):
    """A push that hangs is killed after --push-timeout and retried; the
    retry succeeds and the package is recorded as new."""
    (registry.dir / "slow_x86_x86_64.sif").write_bytes(b"slow")
    registry.fault("hang-push", 1)
    result = registry.run("--arch", "amd64", "--push-timeout", "2", "--retries", "2", "--log", registry.log, registry.dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "oras push timed out after 2s (attempt 1/2)" in result.stderr
    assert len([c for c in registry.calls() if c.startswith("push ")]) == 2
    assert registry.log.read_text().splitlines()[1].split("\t")[8] == "new"


def test_push_that_keeps_stalling_fails_that_file_and_the_run_continues(registry):
    """After --retries timed-out attempts the file fails, the next file is
    still pushed, and the run exits 1."""
    (registry.dir / "aaa_x86_x86_64.sif").write_bytes(b"a")
    (registry.dir / "bbb_x86_x86_64.sif").write_bytes(b"b")
    registry.fault("hang-push", 2)
    result = registry.run("--arch", "amd64", "--push-timeout", "1", "--retries", "2", "--log", registry.log, registry.dir)
    assert result.returncode == 1
    assert "!! aaa_x86_x86_64.sif: push failed after 2 attempts" in result.stdout
    assert registry.has(f"{REPO}/bbb_x86:amd64")
    assert not registry.has(f"{REPO}/aaa_x86:amd64")
    actions = {row.split("\t")[3]: row.split("\t")[8] for row in registry.log.read_text().splitlines()[1:]}
    assert actions == {"aaa_x86": "failed", "bbb_x86": "new"}


def test_transient_lookup_error_is_retried_but_a_persistent_one_fails(registry):
    (registry.dir / "flaky_arm64.sif").write_bytes(b"f")
    registry.fault("reset-fetch", 1)
    ok = registry.run("--log", registry.log, registry.dir)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert registry.has(f"{REPO}/flaky:arm64")
    (registry.dir / "down_arm64.sif").write_bytes(b"d")
    registry.fault("reset-fetch", 99)
    down = registry.run("--retries", "2", "--log", registry.log, registry.dir)
    assert down.returncode == 1
    assert "connection reset by peer" in down.stderr
    assert "!! down_arm64.sif: could not inspect" in down.stdout


def test_stalled_login_is_retried_then_gives_up(registry):
    (registry.dir / "x_arm64.sif").write_bytes(b"x")
    registry.fault("hang-login", 1)
    assert registry.run("--op-timeout", "1", "--dry-run", registry.dir).returncode == 0
    registry.fault("hang-login", 5)
    gave_up = registry.run("--op-timeout", "1", "--retries", "2", "--dry-run", registry.dir)
    assert gave_up.returncode == 1
    assert "oras login failed after 2 attempts" in gave_up.stderr


@pytest.mark.parametrize("flag", ["--push-timeout", "--op-timeout", "--retries"])
def test_timeout_and_retry_options_must_be_positive_integers(registry, flag):
    assert registry.run(flag, "0", registry.dir).returncode == 2
    assert registry.run(flag, "soon", registry.dir).returncode == 2


def test_registry_login_is_private_to_each_run_and_never_logged_out(registry):
    """Every oras call of a run uses one private DOCKER_CONFIG that is removed
    afterwards; the shared ~/.docker/config.json is left exactly as it was and
    nothing runs `oras logout` (another run's logout of the shared login broke
    a push mid-run on 2026-12-22)."""
    shared = registry.env_home() / ".docker" / "config.json"
    shared.parent.mkdir(parents=True)
    shared.write_text('{"auths":{"ghcr.io":{"auth":"b3duZXI6c2hhcmVk"}}}')
    before = shared.read_bytes()
    (registry.dir / "one_arm64.sif").write_bytes(b"1")
    first = registry.run("--log", registry.log, registry.dir)
    (registry.dir / "two_arm64.sif").write_bytes(b"2")
    second = registry.run("--dry-run", registry.dir)
    assert first.returncode == 0 and second.returncode == 0, first.stdout + first.stderr + second.stderr
    assert shared.read_bytes() == before
    assert not [c for c in registry.calls() if c.startswith("logout")]
    configs = [line.split(" ", 1)[1] for line in registry.state_file("docker_config.log").read_text().splitlines()]
    assert "<unset>" not in configs
    assert not any(c == str(shared.parent) for c in configs)
    assert len(set(configs)) == 2          # one private config per run, shared by all of that run's calls
    assert not any(os.path.exists(c) for c in configs)   # removed when the run ended


FIXTURES = ROOT / "tests" / "fixtures"
FIXTURE_SOURCE_MANIFEST = json.dumps({
    "config": {"digest": "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", "size": 0},
    "layers": [{"digest": "sha256:e5727153ffa9120b60395830127dcc9fbc2e92f3dd2229051838a5a7a3156d43", "size": 5000000}],
})


def test_cp_evidence_reads_a_real_mount_log():
    """Debug log of `oras cp` between two repositories of a real registry
    (registry:2.8.3): the SIF blob was mounted and nothing was uploaded."""
    result = call("cp_evidence", FIXTURES / "oras-cp-debug-mounted.txt", FIXTURE_SOURCE_MANIFEST)
    assert result.stdout.split() == ["1", "0", "0"]


def test_cp_evidence_reads_a_real_upload_log():
    """Debug log of the same artifact copied in from an OCI layout, which
    has to upload the blob: one 5 MB blob counted as uploaded."""
    result = call("cp_evidence", FIXTURES / "oras-cp-debug-uploaded.txt", FIXTURE_SOURCE_MANIFEST)
    assert result.stdout.split() == ["0", "1", "5000000"]


def _link_group(registry, *siblings):
    """One representative SIF plus hardlinked siblings; the representative is pushed."""
    rep = registry.dir / "rep_x86_x86_64.sif"
    rep.write_bytes(b"shared image")
    for sib in siblings:
        os.link(rep, registry.dir / f"{sib}_x86_64.sif")
    exclude = registry.dir.parent / "siblings.exclude"
    exclude.write_text("".join(f"{sib}_x86_64.sif\n" for sib in siblings))
    assert registry.run("--arch", "amd64", "--exclude-file", exclude, "--log", registry.log, registry.dir).returncode == 0
    pairs = registry.dir.parent / "pairs.tsv"
    pairs.write_text("# sibling\tsource\n" + "".join(f"{sib}_x86_64.sif\trep_x86_x86_64.sif\n" for sib in siblings))
    return pairs, hashlib.sha256(b"shared image").hexdigest()


def test_link_fill_copies_from_the_representative_and_keeps_clean_evidence(registry):
    pairs, sha = _link_group(registry, "sib_a_x86", "sib_b_x86")
    dry = registry.run("--arch", "amd64", "--link-fill", pairs, "--dry-run", "--log", registry.log, registry.dir)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert f"oras cp -d {REPO}/rep_x86:amd64 {REPO}/sib_a_x86:amd64,amd64-{sha[:12]}" in dry.stdout
    assert "Would link-fill:       2" in dry.stdout
    assert not [c for c in registry.calls() if c.startswith("cp ")]

    result = registry.run("--arch", "amd64", "--link-fill", pairs, "--log", registry.log, registry.dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[link-filled] sib_a_x86_x86_64.sif: 1 blob(s) mounted, 0 bytes uploaded" in result.stdout
    assert "Blob bytes uploaded:          0" in result.stdout
    for sib in ("sib_a_x86", "sib_b_x86"):
        assert registry.has(f"{REPO}/{sib}:amd64") and registry.has(f"{REPO}/{sib}:amd64-{sha[:12]}")
    assert not [c for c in registry.calls() if c.startswith("push ") and "sib_" in c]
    actions = [row.split("\t")[8] for row in registry.log.read_text().splitlines()[1:]]
    assert actions == ["new", "link-filled", "link-filled"]
    evidence = (registry.log.parent / "push.link-fill" / "sib_a_x86.log").read_text()
    assert "Mounted " in evidence and "mount=" in evidence
    assert "SECRET-TOKEN" not in evidence and "Authorization" not in evidence

    again = registry.run("--arch", "amd64", "--link-fill", pairs, "--log", registry.log, registry.dir)
    assert "Already up to date:           2" in again.stdout


def test_link_fill_stops_at_the_first_blob_that_was_uploaded(registry):
    pairs, _ = _link_group(registry, "sib_a_x86", "sib_b_x86")
    registry.fault("upload-cp", 1)
    result = registry.run("--arch", "amd64", "--link-fill", pairs, "--log", registry.log, registry.dir)
    assert result.returncode == 1
    assert "!! sib_a_x86_x86_64.sif: 1 blob(s) UPLOADED (12 bytes), not mounted" in result.stdout
    assert "STOP: the registry did not mount the blob" in result.stdout
    assert "Blob bytes uploaded:          12" in result.stdout
    assert len([c for c in registry.calls() if c.startswith("cp ")]) == 1
    assert registry.log.read_text().splitlines()[-1].split("\t")[8] == "link-uploaded"


def test_link_fill_refuses_bad_pairs(registry):
    pairs, _ = _link_group(registry, "sib_a_x86")
    (registry.dir / "lonely_x86_x86_64.sif").write_bytes(b"other image")
    (registry.dir / "copy_x86_x86_64.sif").write_bytes(b"shared image")   # same bytes, not a hardlink
    os.link(registry.dir / "lonely_x86_x86_64.sif", registry.dir / "lonely_twin_x86_x86_64.sif")
    pairs.write_text(
        "copy_x86_x86_64.sif\trep_x86_x86_64.sif\n"
        "lonely_twin_x86_x86_64.sif\tlonely_x86_x86_64.sif\n"
        "sib_a_x86_x86_64.sif\trep_x86_x86_64.sif\n"
    )
    held = registry.dir.parent / "held.txt"
    held.write_text("sib_a_x86\n")
    result = registry.run("--arch", "amd64", "--link-fill", pairs, "--exclude-file", held, "--log", registry.log, registry.dir)
    assert result.returncode == 1
    assert "!! copy_x86_x86_64.sif: not a hardlink of rep_x86_x86_64.sif" in result.stdout
    assert "!! lonely_twin_x86_x86_64.sif: source ghcr.io/omnibioai/omnibioai-sif/lonely_x86:amd64 does not hold" in result.stdout
    assert "[excluded] sib_a_x86_x86_64.sif" in result.stdout
    assert not [c for c in registry.calls() if c.startswith("cp ")]


def test_link_fill_retries_a_stalled_copy(registry):
    pairs, _ = _link_group(registry, "sib_a_x86")
    registry.fault("hang-cp", 1)
    result = registry.run("--arch", "amd64", "--link-fill", pairs, "--push-timeout", "2", "--retries", "2", "--log", registry.log, registry.dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len([c for c in registry.calls() if c.startswith("cp ")]) == 2
    assert "[link-filled] sib_a_x86_x86_64.sif" in result.stdout


def test_link_fill_needs_an_existing_pairs_file(registry):
    assert registry.run("--link-fill", registry.dir / "nope.tsv", "--log", registry.log, registry.dir).returncode == 2
