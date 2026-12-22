#!/usr/bin/env bash
#
# push_sifs.sh
# Push Apptainer SIF files to GHCR as ORAS artifacts, one package per tool:
#   ghcr.io/omnibioai/omnibioai-sif/<name>:<arch>               (mutable)
#   ghcr.io/omnibioai/omnibioai-sif/<name>:<arch>-<sha256[:12]> (immutable)
#
#   --arch arm64  <name>_arm64.sif  -> :arm64  (default)
#   --arch amd64  <name>_x86_64.sif -> :amd64
#
# Layers are pushed with the SIF media type so `apptainer pull oras://` accepts
# them. A tool is skipped only when both tags already resolve to a manifest
# whose layer is this file's sha256 with that media type. If the mutable tag
# points at a different file it is re-pushed and reported as "updated"; if it
# holds this file under another media type (e.g. the generic tar layer older
# pushes used) it is re-pushed as "retyped", which reuses the blob already in
# the registry. The local sha256 comes from MANIFEST.tsv / SHA256SUMS in
# SIF_DIR when listed there, else is computed.
#
# Registry login is private to each run: DOCKER_CONFIG points at a fresh
# mode-700 temp dir that is deleted on exit. The shared ~/.docker/config.json
# is never read, written or logged out, so concurrent runs (and anything else
# using that login) cannot log each other out.
#
# Every push is recorded in a TSV (default under
# $OMNIBIOAI_ROOT/notes/x86-node/ghcr/), which may not live inside SIF_DIR.
#
# Usage:
#   GH_USER=... GH_TOKEN=... ./push_sifs.sh [--arch arm64|amd64] [--log FILE.tsv]
#       [--exclude-file FILE] [--dry-run] [--push-timeout S] [--op-timeout S]
#       [--retries N] [--link-fill PAIRS.tsv] [SIF_DIR]
#
#   --exclude-file  one SIF filename or package name per line (# comments
#                   allowed), e.g. tools whose licence forbids redistribution.
#   --dry-run       log in and inspect the registry, print what would be
#                   pushed and why, but push nothing and write no TSV.
#   --push-timeout  seconds one `oras push` attempt may take (default 1800).
#   --op-timeout    seconds for each login, lookup or tag attempt (default 120).
#   --retries       attempts per registry operation (default 3). A timed-out
#                   or failed attempt is retried after RETRY_DELAY (default
#                   15) x attempt seconds; pushes are idempotent, so a retry
#                   re-sends only what the registry does not already have.
#   --link-fill     push hardlinked siblings without re-uploading: PAIRS.tsv
#                   has "<sibling SIF>  <source SIF>" per line, the source a
#                   hardlink of the sibling (same inode) already on GHCR. Each
#                   sibling gets `oras cp` from the source's :<arch> to its own
#                   :<arch> + :<arch>-<sha12>, which lets the registry mount
#                   the blob instead of receiving it again. For every copy the
#                   blob status lines and request method/URL/status lines of
#                   `oras cp -d` are kept as evidence (headers and bodies, which
#                   can carry tokens, are dropped), and the run STOPS at the
#                   first pair where a blob was uploaded rather than mounted.
#                   Only the listed pairs are processed.
set -uo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/ecosystem_path.sh"

# ---- CONFIG ----
NEW_ORG="omnibioai"
PKG_PREFIX="omnibioai-sif"     # -> ghcr.io/omnibioai/omnibioai-sif/<name>:<tag>
REGISTRY="ghcr.io"
# The media types apptainer's oras:// client reads (and `apptainer push` writes).
SIF_LAYER_TYPE="application/vnd.sylabs.sif.layer.v1.sif"
SIF_CONFIG_TYPE="application/vnd.sylabs.sif.config.v1+json"
# oras has no timeout of its own: a stalled upload used to hang the whole run.
PUSH_TIMEOUT=1800
OP_TIMEOUT=120
RETRIES=3
RETRY_DELAY="${RETRY_DELAY:-15}"
TSV_HEADER=$'utc_time\tarch\tsif\tname\ttag\timmutable_tag\tlocal_sha256\tsha_source\taction\tremote_digest'

usage() {
  awk 'NR > 2 && /^#/ { sub(/^# ?/, ""); print; next } NR > 2 { exit }' "${BASH_SOURCE[0]}"
  exit "${1:-2}"
}

# ---- name/tag mapping ----

sif_suffix() {
  case "$1" in
    arm64) echo "_arm64.sif" ;;
    amd64) echo "_x86_64.sif" ;;
    *) return 1 ;;
  esac
}

# Package name for a SIF filename, or non-zero if it does not match --arch.
sif_name() {
  local arch="$1" base="$2" suffix name
  suffix=$(sif_suffix "$arch") || return 1
  [[ "$base" == *"$suffix" ]] || return 1
  name=$(echo "${base%"$suffix"}" | tr '[:upper:]' '[:lower:]')
  [[ "$name" =~ ^[a-z0-9]+([._-][a-z0-9]+)*$ ]] || return 1
  echo "$name"
}

immutable_tag() {
  echo "$1-${2:0:12}"
}

# ---- local sha256 ----

# Prints "<sha256>\t<source>" for a SIF in the current directory. Fails if
# MANIFEST.tsv and SHA256SUMS disagree.
local_sha256() {
  local base="$1" from_manifest="" from_sums=""
  if [[ -f MANIFEST.tsv ]]; then
    from_manifest=$(awk -F'\t' -v f="$base" '
      NR == 1 { for (i = 1; i <= NF; i++) { if ($i == "sif") s = i; if ($i == "sif_sha256") h = i }; next }
      s && h && $s == f { print $h; exit }' MANIFEST.tsv)
  fi
  if [[ -f SHA256SUMS ]]; then
    from_sums=$(awk -v f="$base" '{ n = $2; sub(/^\*/, "", n) } n == f { print $1; exit }' SHA256SUMS)
  fi
  if [[ -n "$from_manifest" && -n "$from_sums" && "$from_manifest" != "$from_sums" ]]; then
    echo "  !! $base: MANIFEST.tsv ($from_manifest) and SHA256SUMS ($from_sums) disagree" >&2
    return 1
  fi
  if [[ -n "$from_manifest" ]]; then
    printf '%s\tMANIFEST.tsv\n' "$from_manifest"
  elif [[ -n "$from_sums" ]]; then
    printf '%s\tSHA256SUMS\n' "$from_sums"
  else
    printf '%s\tcomputed\n' "$(sha256sum "$base" | cut -d' ' -f1)"
  fi
}

# ---- registry ----

# Runs one registry command with a time limit per attempt, retrying timeouts
# and failures up to RETRIES times. $1 = seconds per attempt.
with_retry() {
  local limit="$1" attempt rc
  shift
  for ((attempt = 1; ; attempt++)); do
    timeout --kill-after=30 "$limit" "$@"
    rc=$?
    [[ $rc -eq 0 ]] && return 0
    if [[ $rc -eq 124 || $rc -eq 137 ]]; then
      echo "    $1 $2 timed out after ${limit}s (attempt $attempt/$RETRIES)" >&2
    else
      echo "    $1 $2 failed with rc=$rc (attempt $attempt/$RETRIES)" >&2
    fi
    [[ $attempt -ge $RETRIES ]] && return "$rc"
    sleep $((attempt * RETRY_DELAY))
  done
}

# Prints "<digest> <mediaType>" per layer of a remote ref. Returns 0 if found,
# 1 if the tag/package does not exist, 2 on any other error (auth, network)
# that persists after RETRIES timed attempts.
remote_layers() {
  local out err attempt
  err=$(mktemp)
  for ((attempt = 1; ; attempt++)); do
    if out=$(timeout --kill-after=30 "$OP_TIMEOUT" oras manifest fetch "$1" 2>"$err"); then
      rm -f "$err"
      jq -r '.layers[]? | "\(.digest) \(.mediaType)"' <<<"$out"
      return 0
    fi
    if grep -qiE 'not found|manifest_unknown|name_unknown' "$err"; then rm -f "$err"; return 1; fi
    [[ $attempt -ge $RETRIES ]] && break
    sleep $((attempt * RETRY_DELAY))
  done
  [[ -s "$err" ]] || echo "oras manifest fetch timed out after ${OP_TIMEOUT}s" > "$err"
  sed 's/^/    /' "$err" >&2
  rm -f "$err"
  return 2
}

# How a remote ref relates to the local file: "ok" (this sha256 as a SIF
# layer), "retype" (this sha256 under another media type) or "other".
layer_state() {
  # $1 = remote_layers output, $2 = sha256 hex
  if grep -Fxq "sha256:$2 $SIF_LAYER_TYPE" <<<"$1"; then echo ok
  elif grep -q "^sha256:$2 " <<<"$1"; then echo retype
  else echo other
  fi
}

# ---- link fill ----

# Blob evidence from one `oras cp -d` log ($1), using the source manifest ($2)
# for sizes. Prints "<mounted> <uploaded> <uploaded bytes>". A blob counts as
# uploaded when oras reports it "Copied" instead of "Mounted"/"Exists", or when
# the log has a PUT/PATCH to an upload session (blobs/uploads/<id>); a mount is
# a POST to blobs/uploads/?mount=... and sends no blob data.
cp_evidence() {
  local cplog="$1" manifest="$2" mounted uploaded=0 bytes=0 d12 size
  mounted=$(grep -c '^Mounted ' "$cplog")
  for d12 in $(awk '$1 == "Copied" && $2 ~ /^[0-9a-f]+$/ {print $2}' "$cplog"); do
    size=$(jq -r --arg d "$d12" '[.config?, .layers[]?] | map(select(. != null and ((.digest // "") | ltrimstr("sha256:") | startswith($d)))) | .[0].size // 0' <<<"$manifest" 2>/dev/null) || size=0
    uploaded=$((uploaded + 1)); bytes=$((bytes + size))
  done
  if [[ $uploaded -eq 0 ]] && awk '/Request URL/ {u = $0} /Request method: "(PUT|PATCH)"/ && u ~ /blobs\/uploads\/[^?"]/ {f = 1} END {exit !f}' "$cplog"; then
    uploaded=1 bytes=-1   # an upload session sent data that oras's status lines did not name
  fi
  echo "$mounted $uploaded $bytes"
}

# Runs the --link-fill pairs. Uses main()'s variables and helpers (record, fail, skip).
link_fill() {
  local pairs="$1" src s_name src_ref src_layers src_rc src_manifest cplog raw mounted uploaded bytes cp_ok
  local count_filled=0 total_bytes=0 logdir="${log%.tsv}.link-fill"
  $dry_run || mkdir -p "$logdir"
  while IFS=$'\t' read -r base src || [[ -n "$base" ]]; do
    base="${base%%#*}"; base="${base//[[:space:]]/}"; src="${src%%#*}"; src="${src//[[:space:]]/}"
    [[ -z "$base" ]] && continue
    count_total=$((count_total+1))
    name="" imm="" sha="" sha_source=""
    if ! name=$(sif_name "$arch" "$base") || ! s_name=$(sif_name "$arch" "${src:-x}"); then
      fail "pair '$base' / '$src' does not map to two <name>${suffix} packages"; continue
    fi
    if [[ -n "${excluded[$base]:-}" || -n "${excluded[$name]:-}" ]]; then
      skip excluded "listed in $exclude_file"; count_excluded=$((count_excluded+1)); continue
    fi
    if [[ ! -f "$base" || ! -f "$src" || "$(stat -c %d:%i "$base")" != "$(stat -c %d:%i "$src")" ]]; then
      fail "not a hardlink of $src"; continue
    fi
    if ! sha_line=$(local_sha256 "$base"); then fail "local sha256 is ambiguous"; continue; fi
    sha="${sha_line%%$'\t'*}"; sha_source="${sha_line#*$'\t'}"
    imm=$(immutable_tag "$tag" "$sha")
    repo="${REGISTRY}/${NEW_ORG}/${PKG_PREFIX}/${name}"; mut_ref="${repo}:${tag}"; imm_ref="${repo}:${imm}"
    src_ref="${REGISTRY}/${NEW_ORG}/${PKG_PREFIX}/${s_name}:${tag}"

    src_layers=$(remote_layers "$src_ref"); src_rc=$?
    if [[ $src_rc -ne 0 || $(layer_state "$src_layers" "$sha") != ok ]]; then
      fail "source $src_ref does not hold sha256:${sha:0:12} as a SIF layer"; continue
    fi
    imm_layers=$(remote_layers "$imm_ref"); imm_rc=$?
    if [[ $imm_rc -eq 2 ]]; then fail "could not inspect $imm_ref"; continue; fi
    imm_state=missing; [[ $imm_rc -eq 0 ]] && imm_state=$(layer_state "$imm_layers" "$sha")
    if [[ $imm_state == other ]]; then fail "$imm_ref exists but does not contain sha256:$sha"; continue; fi
    mut_layers=$(remote_layers "$mut_ref"); mut_rc=$?
    if [[ $mut_rc -eq 2 ]]; then fail "could not inspect $mut_ref"; continue; fi
    mut_state=missing; [[ $mut_rc -eq 0 ]] && mut_state=$(layer_state "$mut_layers" "$sha")
    if [[ $mut_state == ok && $imm_state == ok ]]; then
      echo "  [up-to-date] $base: :$tag and :$imm already hold sha256:${sha:0:12}"
      count_current=$((count_current+1)); continue
    fi

    op=(oras cp -d "$src_ref" "${repo}:${tag},${imm}")
    if $dry_run; then
      echo "  [would-link-fill] $base <= $s_name (same inode): $mut_ref + :$imm"
      echo "      ${op[*]}"
      count_filled=$((count_filled+1)); continue
    fi
    echo "=== [link-fill] $base <= $s_name -> $mut_ref + :$imm ==="
    src_manifest=$(timeout --kill-after=30 "$OP_TIMEOUT" oras manifest fetch "$src_ref" 2>/dev/null) || src_manifest='{}'
    cplog="$logdir/$name.log"
    raw=$(mktemp -p "$AUTH_DIR")   # full debug output may hold auth headers or token responses: lives in the 0700 run dir, deleted below
    cp_ok=true
    with_retry "$PUSH_TIMEOUT" "${op[@]}" > "$raw" 2>&1 || cp_ok=false
    read -r mounted uploaded bytes <<<"$(cp_evidence "$raw" "$src_manifest")"
    grep -E '^(Mounted|Copied|Exists|Skipped|Uploaded) |Request URL|Request method|Response Status|timed out after|failed with rc' "$raw" \
      | grep -v -i -E 'authorization|token=|access_token' > "$cplog"
    rm -f "$raw"
    if ! $cp_ok; then
      fail "oras cp failed after $RETRIES attempts (evidence: $cplog)"; continue
    fi
    mut_layers=$(remote_layers "$mut_ref")
    if [[ $(layer_state "$mut_layers" "$sha") != ok ]]; then
      fail "after oras cp, $mut_ref does not hold sha256:${sha:0:12} as a SIF layer"; continue
    fi
    remote_digest=$(timeout --kill-after=30 "$OP_TIMEOUT" oras resolve "$mut_ref" 2>/dev/null) || remote_digest="unresolved"
    if [[ $uploaded -gt 0 ]]; then
      record link-uploaded "$remote_digest"
      total_bytes=$((total_bytes + (bytes > 0 ? bytes : 0)))
      echo "  !! $base: $uploaded blob(s) UPLOADED ($([[ $bytes -lt 0 ]] && echo 'size unknown' || echo "$bytes bytes")), not mounted (log: $cplog)"
      echo "  STOP: the registry did not mount the blob; not continuing with the remaining pairs."
      count_failed=$((count_failed+1))
      break
    fi
    record link-filled "$remote_digest"
    echo "  [link-filled] $base: $mounted blob(s) mounted, 0 bytes uploaded"
    count_filled=$((count_filled+1))
  done < "$pairs"

  echo ""
  echo "==== Link-fill summary ($arch) ===="
  echo "Pairs seen:                   $count_total"
  echo "$($dry_run && echo 'Would link-fill:' || echo 'Link-filled (mounted):')       $count_filled"
  echo "Already up to date:           $count_current"
  echo "Excluded:                     $count_excluded"
  echo "Failed:                       $count_failed"
  $dry_run || echo "Blob bytes uploaded:          $total_bytes"
  $dry_run || echo "Log: $log; oras cp debug logs: $logdir/"
  [[ $count_failed -eq 0 ]]
}

# ---- main ----

main() {
  local arch="arm64" log="" exclude_file="" dry_run=false sif_dir="." link_fill_pairs=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --arch) arch="${2:-}"; shift 2 || usage ;;
      --log) log="${2:-}"; shift 2 || usage ;;
      --exclude-file) exclude_file="${2:-}"; shift 2 || usage ;;
      --dry-run) dry_run=true; shift ;;
      --push-timeout) PUSH_TIMEOUT="${2:-}"; shift 2 || usage ;;
      --op-timeout) OP_TIMEOUT="${2:-}"; shift 2 || usage ;;
      --retries) RETRIES="${2:-}"; shift 2 || usage ;;
      --link-fill) link_fill_pairs="${2:-}"; shift 2 || usage ;;
      -h|--help) usage 0 ;;
      -*) echo "Unknown option: $1" >&2; usage ;;
      *) sif_dir="$1"; shift ;;
    esac
  done

  local tag suffix
  suffix=$(sif_suffix "$arch") || { echo "--arch must be arm64 or amd64, got '$arch'" >&2; exit 2; }
  tag="$arch"
  local n
  for n in "$PUSH_TIMEOUT" "$OP_TIMEOUT" "$RETRIES"; do
    [[ "$n" =~ ^[1-9][0-9]*$ ]] || { echo "--push-timeout, --op-timeout and --retries take a positive integer, got '$n'" >&2; exit 2; }
  done
  [[ -d "$sif_dir" ]] || { echo "SIF_DIR not found: $sif_dir" >&2; exit 2; }
  sif_dir=$(cd "$sif_dir" && pwd -P)
  [[ -n "$log" ]] || log="$OMNIBIOAI_ROOT/notes/x86-node/ghcr/sif_push_${arch}.tsv"
  log=$(realpath -m "$log")
  case "$(realpath -m "$(dirname "$log")")/" in
    "$sif_dir"/*) echo "Refusing to write the log inside SIF_DIR ($sif_dir): $log" >&2; exit 2 ;;
  esac
  local skipped_file="${log%.tsv}.skipped.txt"
  if [[ -n "$link_fill_pairs" ]]; then
    [[ -f "$link_fill_pairs" ]] || { echo "Link-fill pairs file not found: $link_fill_pairs" >&2; exit 2; }
    link_fill_pairs=$(realpath "$link_fill_pairs")
  fi

  local -A excluded=()
  if [[ -n "$exclude_file" ]]; then
    [[ -f "$exclude_file" ]] || { echo "Exclude file not found: $exclude_file" >&2; exit 2; }
    local line
    while IFS= read -r line || [[ -n "$line" ]]; do
      line="${line%%#*}"
      line="${line//[[:space:]]/}"
      [[ -n "$line" ]] && excluded["$line"]=1
    done < "$exclude_file"
  fi

  local cmd
  for cmd in oras jq timeout; do
    command -v "$cmd" > /dev/null 2>&1 || { echo "$cmd not found on PATH. Install it first then re-run." >&2; exit 1; }
  done
  : "${GH_USER:?Set GH_USER env var to your GitHub username}"
  : "${GH_TOKEN:?Set GH_TOKEN env var with a PAT that has write:packages scope}"

  # Logged in for dry runs too: private packages are only visible with auth.
  # The login lives in a private config for this run only (see the header): an
  # `oras logout` of the shared ~/.docker login by another run logged a push
  # out mid-run on 2026-12-22. Every oras call below inherits DOCKER_CONFIG.
  AUTH_DIR=$(umask 077 && mktemp -d) || { echo "cannot create a private registry config dir" >&2; exit 1; }
  export DOCKER_CONFIG="$AUTH_DIR"
  trap 'rm -rf "$AUTH_DIR"' EXIT
  local attempt
  for ((attempt = 1; ; attempt++)); do
    printf '%s' "$GH_TOKEN" | timeout --kill-after=30 "$OP_TIMEOUT" oras login "$REGISTRY" -u "$GH_USER" --password-stdin > /dev/null && break
    [[ $attempt -ge $RETRIES ]] && { echo "oras login failed after $RETRIES attempts" >&2; exit 1; }
    sleep $((attempt * RETRY_DELAY))
  done

  if ! $dry_run; then
    mkdir -p "$(dirname "$log")"
    [[ -s "$log" ]] || echo "$TSV_HEADER" > "$log"
    : > "$skipped_file"
  fi

  # oras refuses paths outside the working directory, so push bare filenames.
  cd "$sif_dir" || exit 1
  echo "arch=$arch tag=:$tag dir=$sif_dir"
  $dry_run && echo "DRY RUN: nothing will be pushed and no log written" || echo "log=$log"

  shopt -s nullglob
  local count_total=0 count_new=0 count_updated=0 count_retyped=0 count_immutable=0 count_current=0 count_excluded=0 count_no_match=0 count_failed=0
  local base name sha_line sha sha_source imm repo mut_ref imm_ref
  local mut_layers imm_layers mut_rc imm_rc mut_state imm_state action reason op remote_digest limit

  skip() {
    echo "  [$1] $base: $2"
    $dry_run || echo "$base" >> "$skipped_file"
  }
  record() {
    $dry_run || printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$arch" "$base" "$name" "$tag" "$imm" "$sha" "$sha_source" "$1" "${2:-}" >> "$log"
  }
  fail() {
    echo "  !! $base: $1"
    record failed
    count_failed=$((count_failed+1))
  }

  if [[ -n "$link_fill_pairs" ]]; then
    local sha_line
    link_fill "$link_fill_pairs"
    exit $?
  fi

  for base in *.sif; do
    count_total=$((count_total+1))
    name="" imm="" sha="" sha_source=""

    if ! name=$(sif_name "$arch" "$base"); then
      skip no-match "does not follow <name>${suffix} with a valid package name"
      count_no_match=$((count_no_match+1))
      continue
    fi
    if [[ -n "${excluded[$base]:-}" || -n "${excluded[$name]:-}" ]]; then
      skip excluded "listed in $exclude_file"
      count_excluded=$((count_excluded+1))
      continue
    fi
    if ! sha_line=$(local_sha256 "$base"); then
      fail "local sha256 is ambiguous"
      continue
    fi
    sha="${sha_line%%$'\t'*}"
    sha_source="${sha_line#*$'\t'}"
    imm=$(immutable_tag "$tag" "$sha")
    repo="${REGISTRY}/${NEW_ORG}/${PKG_PREFIX}/${name}"
    mut_ref="${repo}:${tag}"
    imm_ref="${repo}:${imm}"

    imm_layers=$(remote_layers "$imm_ref"); imm_rc=$?
    if [[ $imm_rc -eq 2 ]]; then fail "could not inspect $imm_ref"; continue; fi
    imm_state=missing
    [[ $imm_rc -eq 0 ]] && imm_state=$(layer_state "$imm_layers" "$sha")
    if [[ $imm_state == other ]]; then
      fail "$imm_ref exists but does not contain sha256:$sha"
      continue
    fi
    mut_layers=$(remote_layers "$mut_ref"); mut_rc=$?
    if [[ $mut_rc -eq 2 ]]; then fail "could not inspect $mut_ref"; continue; fi
    mut_state=missing
    [[ $mut_rc -eq 0 ]] && mut_state=$(layer_state "$mut_layers" "$sha")

    if [[ $mut_state == ok ]]; then
      if [[ $imm_state == ok ]]; then
        echo "  [up-to-date] $base: :$tag and :$imm already hold sha256:${sha:0:12}"
        count_current=$((count_current+1))
        continue
      fi
      if [[ $imm_state == missing ]]; then
        action="immutable-added"
        reason=":$tag already holds this file; adding missing :$imm"
      else
        action="retyped"
        reason=":$imm holds this file as $(cut -d' ' -f2 <<<"$imm_layers" | head -1); pointing it at :$tag"
      fi
      op=(oras tag "$mut_ref" "$imm")
    else
      case "$mut_state" in
        missing) action="new"; reason=":$tag does not exist" ;;
        retype) action="retyped"; reason=":$tag holds this file as $(cut -d' ' -f2 <<<"$mut_layers" | head -1), not $SIF_LAYER_TYPE" ;;
        *) action="updated"; reason=":$tag holds $(head -1 <<<"$mut_layers" | cut -c1-19), local is sha256:${sha:0:12}" ;;
      esac
      if [[ $imm_state == ok ]]; then
        op=(oras tag "$imm_ref" "$tag")
      else
        op=(oras push --config "/dev/null:$SIF_CONFIG_TYPE" "${repo}:${tag},${imm}" "$base:$SIF_LAYER_TYPE")
      fi
    fi

    if $dry_run; then
      echo "  [would-$action] $base -> $mut_ref + :$imm ($reason)"
      echo "      ${op[*]}"
    else
      echo "=== [$action] $base -> $mut_ref + :$imm ($reason) ==="
      limit=$OP_TIMEOUT
      [[ "${op[1]}" == push ]] && limit=$PUSH_TIMEOUT
      if ! with_retry "$limit" "${op[@]}"; then
        fail "${op[1]} failed after $RETRIES attempts"
        continue
      fi
      remote_digest=$(timeout --kill-after=30 "$OP_TIMEOUT" oras resolve "$mut_ref" 2>/dev/null) || remote_digest="unresolved"
      record "$action" "$remote_digest"
    fi
    case "$action" in
      new) count_new=$((count_new+1)) ;;
      updated) count_updated=$((count_updated+1)) ;;
      retyped) count_retyped=$((count_retyped+1)) ;;
      immutable-added) count_immutable=$((count_immutable+1)) ;;
    esac
  done

  local verb="Pushed"
  $dry_run && verb="Would push"
  echo ""
  echo "==== Summary ($arch) ===="
  echo "Total .sif files seen:        $count_total"
  echo "$verb (new):            $count_new"
  echo "$verb (updated):        $count_updated"
  echo "$verb (retyped):        $count_retyped"
  echo "Immutable tag added:          $count_immutable"
  echo "Already up to date:           $count_current"
  echo "Excluded:                     $count_excluded"
  echo "Didn't match naming pattern:  $count_no_match"
  echo "Failed:                       $count_failed"
  $dry_run || echo "Log: $log (skipped: $skipped_file)"
  echo ""
  echo "Review: https://github.com/orgs/${NEW_ORG}/packages"
  echo "Safe to re-run; tools whose tags already hold the local file are skipped."
  [[ $count_failed -eq 0 ]]
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
