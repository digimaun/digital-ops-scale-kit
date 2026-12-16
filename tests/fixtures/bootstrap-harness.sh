#!/usr/bin/env bash
# Exercise the Linux bootstrap with native uv, a real uv-managed runtime and
# the shipped installer helper. Downloads, provenance and OS package tools are
# controlled doubles that reject unexpected calls. The pinned uv archive and
# CPython archive are supplied locally, and the runtime is served through a
# local HTTPS mirror signed by a disposable test authority.
set -euo pipefail
umask 077

bootstrap="$1"
installer="$2"
scenario="${TEST_SCENARIO:-journey}"
for input in TEST_BUNDLE_ARCHIVE TEST_REPLACEMENT_ARCHIVE TEST_UV_ARCHIVE TEST_PYTHON_ARCHIVE; do
  [[ -f "${!input:-}" ]] || { echo "Bootstrap harness input $input is missing." >&2; exit 2; }
done
root="$(mktemp -d)"
server=""
cleanup() {
  if [[ -n "$server" ]]; then kill "$server" 2>/dev/null || true; fi
  chmod -R u+rwX -- "$root" 2>/dev/null || true
  rm -rf -- "$root"
}
trap cleanup EXIT
die() { printf 'Bootstrap harness: %s\n' "$1" >&2; exit 1; }
real_python="$(command -v python3)"
uv_url=https://github.com/astral-sh/uv/releases/download/0.13.14/uv-x86_64-unknown-linux-gnu.tar.gz
uv_sha=aa35db9db8270dfef02f15dd2d48fe54cfae0330e0ce96c1b20176fb8fcf5ad0
python_version=3.14.10
python_minor="${python_version%.*}"
# The v1.0.0b7 bootstrap pinned this runtime and uv 0.12.20, so its installations are bound to it.
previous_version=3.11.16
# A rerun moves those installations to this patch release of the same minor version.
moved_version=3.11.18
previous_uv_sha=b8299463da6fa7da3b94464444d252d0afca8ac6c96cb229f1baf4012f365246
# An installation that bootstrap made can be bound to uv-managed CPython 3.10, which uv 0.12.20 provides
# as this release, from a release that still carried wheels for it. A rerun moves it to the pinned runtime.
end_of_life_version=3.10.21
legacy=(--release siteops/v1.0.0b0 --source-commit "$(printf 'c%.0s' {1..40})" --yes)
first=(--release siteops/v1.0.0b1 --source-commit "$(printf 'a%.0s' {1..40})" --yes)
second=(--release siteops/v1.0.0b2 --source-commit "$(printf 'b%.0s' {1..40})" --yes)
# An engine published before v1.0.0b8, whose archive carries the helper of v1.0.0b7.
earlier=(--release siteops/v0.9.0 --source-commit "$(printf 'e%.0s' {1..40})" --yes)
previous_uv_url=https://github.com/astral-sh/uv/releases/download/0.12.20/uv-x86_64-unknown-linux-gnu.tar.gz
first_version=1.0.0b1+build.1.1.gaaaaaaaaaaaa
second_version=1.0.0b1+build.2.1.gbbbbbbbbbbbb

"$real_python" -I - "$TEST_BUNDLE_ARCHIVE" "$TEST_REPLACEMENT_ARCHIVE" "$installer" <<'PY' ||
import sys
import zipfile

with open(sys.argv[3], "rb") as source:
    helper = source.read()
for path in sys.argv[1:3]:
    with zipfile.ZipFile(path) as archive:
        if archive.read("siteops-install.py") != helper:
            raise SystemExit(1)
PY
  die "Each fixture bundle must carry the shared installer helper."

logs="$root/logs"
doubles="$root/doubles"
system="$root/system"
mkdir -p "$logs" "$doubles" "$system" "$root/tmp" "$root/homes" "$root/inject/siteops"
: > "$logs/curl"
: > "$logs/gh"
: > "$logs/mirror"
: > "$logs/rejected"
: > "$logs/siteops"
for tool in bash cat chmod cmp cp cut env find flock getconf gzip head id ln mkdir mktemp mv readlink rm \
    sha256sum sleep stat tar tee timeout uname wc; do
  ln -s "$(command -v "$tool")" "$system/$tool"
done
# Account lookups pass through unless a scenario simulates a private or shared group.
real_getent="$(command -v getent)"
cat > "$doubles/getent" <<SH
#!/usr/bin/env bash
user="\$("$real_getent" passwd "\$(id -u)")" || exit 2
case "\${TEST_GETENT:-}:\$1" in
  private:group) printf '%s:x:%s:\n' "\${user%%:*}" "\$2" ;;
  shared:group) printf '%s:x:%s:%s,intruder\n' "\${user%%:*}" "\$2" "\${user%%:*}" ;;
  private:passwd|shared:passwd) [[ \$# == 1 ]] && printf '%s\n' "\$user" || "$real_getent" "\$@" ;;
  *) exec "$real_getent" "\$@" ;;
esac
SH
for tool in apt apt-get dpkg gpg pip pip3 pipx python python3 sudo tdnf; do
  printf '#!/usr/bin/env bash\nprintf "%%s %%s\\n" %s "$*" >> "$TEST_LOGS/rejected"\nexit 99\n' \
    "$tool" > "$doubles/$tool"
done
cat > "$doubles/curl" <<'SH'
#!/usr/bin/env bash
# Downloads run without the installation lock.
for descriptor in /proc/$$/fd/*; do
  [[ "$(readlink -- "$descriptor" 2>/dev/null)" != */install.lock ]] ||
    echo "curl holds the installation lock" >> "$TEST_LOGS/rejected"
done
output=""
for ((index = 1; index <= $#; index++)); do
  if [[ "${!index}" == -o ]]; then next=$((index + 1)); output="${!next}"; fi
done
target="${!#}"
printf '%s\n' "$target" >> "$TEST_LOGS/curl"
if [[ -n "${TEST_PAUSE:-}" && "$target" == */siteops-install.zip ]]; then
  # This download handles an interrupt itself and then finishes normally, so only the bootstrap's
  # own handling can stop the run.
  sleep 60 & pause=$!
  trap 'kill "$pause" 2>/dev/null' INT
  printf '%s\n' "$PPID" > "$TEST_PAUSE.partial" && mv -- "$TEST_PAUSE.partial" "$TEST_PAUSE"
  wait "$pause" || true
  trap - INT
fi
[[ " $* " == *" --proto =https "* && " $* " == *" --tlsv1.2 "* &&
   " $* " == *" --max-filesize "* && -n "$output" ]] ||
  { echo "curl unbounded $target" >> "$TEST_LOGS/rejected"; exit 98; }
release=https://github.com/example/publisher/releases/download
case "$target" in
  "$release/siteops%2Fv1.0.0b1/siteops-install.zip") cp -- "$TEST_BUNDLE_ARCHIVE" "$output" ;;
  "$release/siteops%2Fv1.0.0b2/siteops-install.zip") cp -- "$TEST_REPLACEMENT_ARCHIVE" "$output" ;;
  "$release/siteops%2Fv1.0.0b0/siteops-install.zip")
    [[ -f "${TEST_LEGACY_ARCHIVE:-}" ]] || exit 22
    cp -- "$TEST_LEGACY_ARCHIVE" "$output" ;;
  "$release/siteops%2Fv1.2.3/siteops-install.zip") cp -- "$TEST_REFERENCED_ARCHIVE" "$output" ;;
  "$release/siteops%2Fv0.9.0/siteops-install.zip")
    [[ -f "${TEST_EARLIER_ARCHIVE:-}" ]] || exit 22
    cp -- "$TEST_EARLIER_ARCHIVE" "$output" ;;
  "$release/v1.0.0b7/siteops-install.zip") cp -- "$TEST_BUNDLE_ARCHIVE" "$output" ;;
  "$release/v1.0.0b"[78]/siteops-engine.json)
    [[ "${TEST_NO_REFERENCE:-0}" == 0 ]] || exit 22
    cp -- "$TEST_REFERENCE_ROOT/${target##*/download/}" "$output" ;;
  "$release/v1.0.0b"[78]/siteops-engine.json.attestation.jsonl)
    printf 'opaque reference proof\n' > "$output" ;;
  "$release/siteops%2Fv1.2.3/siteops-install.zip.attestation.jsonl"|"$release/v1.0.0b7/siteops-install.zip.attestation.jsonl")
    printf 'opaque proof\n' > "$output" ;;
  "$release/siteops%2Fv1.0.0b"[012]/siteops-install.zip.attestation.jsonl|"$release/siteops%2Fv0.9.0/siteops-install.zip.attestation.jsonl")
    printf 'opaque proof\n' > "$output" ;;
  https://github.com/astral-sh/uv/releases/download/0.13.14/uv-x86_64-unknown-linux-gnu.tar.gz)
    cp -- "$TEST_UV_ARCHIVE" "$output"
    if [[ "${TEST_TAMPER_UV:-0}" == 1 ]]; then printf 'x' >> "$output"; fi ;;
  https://github.com/astral-sh/uv/releases/download/0.12.20/uv-x86_64-unknown-linux-gnu.tar.gz)
    [[ -f "${TEST_PREVIOUS_UV_ARCHIVE:-}" ]] || exit 22
    cp -- "$TEST_PREVIOUS_UV_ARCHIVE" "$output" ;;
  *) echo "curl $target" >> "$TEST_LOGS/rejected"; exit 99 ;;
esac
SH
cat > "$doubles/gh" <<'SH'
#!/usr/bin/env bash
# Attestation checks run without the installation lock.
for descriptor in /proc/$$/fd/*; do
  [[ "$(readlink -- "$descriptor" 2>/dev/null)" != */install.lock ]] ||
    echo "gh holds the installation lock" >> "$TEST_LOGS/rejected"
done
printf '%s\n' "$*" >> "$TEST_LOGS/gh"
[[ "${GH_TELEMETRY:-}" == false ]] || { echo "gh telemetry enabled" >> "$TEST_LOGS/rejected"; exit 96; }
case "${1:-} ${2:-}" in
  "version ")
    if [[ "${TEST_OLD_GH:-0}" == 1 ]]; then echo "gh version 2.94.0 (fixture)"
    else echo "gh version 2.95.0 (fixture)"; fi ;;
  "attestation verify")
    [[ " $* " == *" --repo example/publisher "* && -f "$3" ]] || exit 97
    if [[ "$3" == */siteops-engine.json ]]; then
      [[ " $* " == *"/_release-candidate.yaml@"* ]] || exit 97
      printf '%s\n' "${TEST_REFERENCE_VERIFY:-true}"
      exit 0
    fi
    [[ "${TEST_VERIFY:-true}" != error ]] || exit 1
    printf '%s\n' "${TEST_VERIFY:-true}" ;;
  "attestation trusted-root")
    printf '{"mediaType":"application/vnd.dev.sigstore.trustedroot+json;version=0.1"}\n' ;;
  *) echo "gh $*" >> "$TEST_LOGS/rejected"; exit 99 ;;
esac
SH
chmod 0755 "$doubles"/*
# Inherited Python settings must never reach the installed command.
printf 'import pathlib\npathlib.Path(%s).touch()\n' "'$root/inject-ran'" > "$root/inject/sitecustomize.py"
cp "$root/inject/sitecustomize.py" "$root/inject/siteops/__init__.py"

tls="$root/tls"
mkdir -p "$tls" "$root/mirror/20261201" "$root/mirror/20260924"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=siteops-harness-authority \
  -keyout "$tls/ca.key" -out "$tls/ca.pem" -addext basicConstraints=critical,CA:TRUE \
  -addext keyUsage=critical,keyCertSign > /dev/null 2>&1
openssl req -newkey rsa:2048 -nodes -subj /CN=127.0.0.1 -keyout "$tls/server.key" \
  -out "$tls/server.csr" > /dev/null 2>&1
printf 'subjectAltName=IP:127.0.0.1\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n' \
  > "$tls/extensions"
openssl x509 -req -in "$tls/server.csr" -CA "$tls/ca.pem" -CAkey "$tls/ca.key" \
  -CAcreateserial -days 1 -extfile "$tls/extensions" -out "$tls/server.pem" > /dev/null 2>&1
cp -- "$TEST_PYTHON_ARCHIVE" \
  "$root/mirror/20261201/cpython-$python_version+20261201-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
"$real_python" -I - "$tls" "$root/mirror" "$logs/mirror" <<'PY' &
import functools
import http.server
import pathlib
import ssl
import sys

tls, content, log = map(pathlib.Path, sys.argv[1:])
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.minimum_version = ssl.TLSVersion.TLSv1_2
context.load_cert_chain(tls / "server.pem", tls / "server.key")


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        with log.open("a", encoding="utf-8") as stream:
            stream.write(self.path + "\n")


server = http.server.ThreadingHTTPServer(
    ("127.0.0.1", 0), functools.partial(Handler, directory=str(content)),
)
server.socket = context.wrap_socket(server.socket, server_side=True)
(tls / "port.partial").write_text(str(server.server_address[1]), encoding="ascii")
(tls / "port.partial").rename(tls / "port")
server.serve_forever()
PY
server=$!
for _ in $(seq 100); do [[ -f "$tls/port" ]] && break; sleep 0.1; done
[[ -f "$tls/port" ]] || die "The local runtime mirror did not start."
mirror_url="https://127.0.0.1:$(< "$tls/port")"
mkdir -p "$root/seed"
tar -xzOf "$TEST_UV_ARCHIVE" uv-x86_64-unknown-linux-gnu/uv > "$root/seed/uv"
chmod 0700 "$root/seed/uv"

count() { local lines; lines="$(wc -l < "$1")"; printf '%s' "$((lines))"; }
fresh_home() {
  HOME="$root/homes/$1"
  mkdir -p "$HOME/.local/share"
  # Ubuntu 24.04 creates 0750 homes. Ordinary XDG parents are often 0755.
  chmod 0750 "$HOME"
  chmod 0755 "$HOME/.local" "$HOME/.local/share"
  data="$HOME/.local/share/siteops"
  tools="$HOME/.local/share/uv/tools"
  bin="$HOME/.local/bin"
  pydir="$HOME/.local/share/uv/python"
  extra=()
  bootstrap_path="$doubles:$system"
}
reference_root="$root/references"
if [[ "$scenario" == content || "$scenario" == previous ]]; then
  [[ -f "${TEST_REFERENCED_ARCHIVE:-}" ]] || die "The referenced engine fixture is required."
  "$real_python" -I - "$reference_root" "$TEST_BUNDLE_ARCHIVE" "$TEST_REFERENCED_ARCHIVE" <<'PY'
import hashlib
import json
import pathlib
import sys
import zipfile

root = pathlib.Path(sys.argv[1])
for tag, revision, engine_tag, engine_revision, path, preview in (
    ("v1.0.0b7", "a" * 40, "v1.0.0b7", "a" * 40, pathlib.Path(sys.argv[2]), False),
    ("v1.0.0b8", "c" * 40, "siteops/v1.2.3", "d" * 40, pathlib.Path(sys.argv[3]), True),
):
    raw = path.read_bytes()
    proof = b"opaque proof\n"
    with zipfile.ZipFile(path) as archive:
        version = json.loads(archive.read("bundle.json"))["package"]["version"]
    record = {
        "apiVersion": "siteops.release.engine/v1", "kind": "EngineReference",
        "release": tag, "revision": revision, "preview": preview,
        "engine": {
            "release": engine_tag, "revision": engine_revision, "version": version,
            "bundle": {"name": "siteops-install.zip", "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()},
            "proof": {"name": "siteops-install.zip.attestation.jsonl", "size": len(proof), "sha256": hashlib.sha256(proof).hexdigest()},
        },
    }
    directory = root / tag
    directory.mkdir(parents=True)
    (directory / "siteops-engine.json").write_text(
        json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8",
    )
PY
fi
run_bootstrap() {
  local label="$1"
  shift
  ${launcher[@]+"${launcher[@]}"} env -i HOME="$HOME" PATH="$bootstrap_path" TMPDIR="$root/tmp" LC_ALL=C \
    SSL_CERT_FILE="$tls/ca.pem" UV_PYTHON_INSTALL_MIRROR="$mirror_url" \
    PYTHONPATH="$root/inject" TEST_LOGS="$logs" TEST_SITEOPS_LOG="$logs/siteops" \
    TEST_BUNDLE_ARCHIVE="$TEST_BUNDLE_ARCHIVE" TEST_REPLACEMENT_ARCHIVE="$TEST_REPLACEMENT_ARCHIVE" \
    TEST_LEGACY_ARCHIVE="${TEST_LEGACY_ARCHIVE:-}" TEST_EARLIER_ARCHIVE="${TEST_EARLIER_ARCHIVE:-}" \
    TEST_REFERENCED_ARCHIVE="${TEST_REFERENCED_ARCHIVE:-}" TEST_REFERENCE_ROOT="$reference_root" \
    TEST_REFERENCE_VERIFY="${reference_verify:-true}" TEST_NO_REFERENCE="${no_reference:-0}" \
    TEST_UV_ARCHIVE="$TEST_UV_ARCHIVE" TEST_PREVIOUS_UV_ARCHIVE="${TEST_PREVIOUS_UV_ARCHIVE:-}" \
    TEST_VERIFY="${verify:-true}" \
    TEST_OLD_GH="${old_gh:-0}" TEST_TAMPER_UV="${tamper_uv:-0}" TEST_GETENT="${getent_mode:-}" \
    TEST_PAUSE="${pause:-}" "${extra[@]}" \
    bash "$bootstrap" --repository example/publisher "$@" > "$logs/$label.out" 2>&1
}
# Starts a run in its own process group, waits until it pauses in the bundle download, then sends
# the signal to the whole group, as Ctrl+C or a closed terminal does.
# Bash 5.3 starts a command from a background job with SIGINT and SIGQUIT ignored, and a shell cannot trap
# a signal that was ignored when it started. A terminal starts the run with these signals at their
# defaults and unblocked, so Python restores that, and its own ignored SIGPIPE and SIGXFSZ, before the run.
terminal_signals='import os, signal, sys
for number in (signal.SIGINT, signal.SIGQUIT, signal.SIGHUP, signal.SIGPIPE, signal.SIGXFSZ):
    signal.signal(number, signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT, signal.SIGQUIT, signal.SIGHUP})
os.execvp(sys.argv[1], sys.argv[1:])'
interrupted() {
  local label="$1" signal="$2" run group status=0
  shift 2
  rm -f -- "$root/paused"
  launcher=(setsid "$real_python" -I -c "$terminal_signals")
  pause="$root/paused" run_bootstrap "$label" "$@" &
  run=$!
  launcher=()
  for _ in $(seq 600); do [[ -s "$root/paused" ]] && break; sleep 0.1; done
  [[ -s "$root/paused" ]] || die "$label did not reach its download."
  group="$(< "$root/paused")"
  kill -s "$signal" -- "-$group"
  wait "$run" || status=$?
  ((status != 0)) || { cat "$logs/$label.out" >&2; die "$label succeeded after SIG$signal."; }
  # An interrupt ends the run with status 130, not with an ordinary failure.
  [[ "$signal" != INT || "$status" == 130 ]] ||
    { cat "$logs/$label.out" >&2; die "$label exited $status after SIGINT."; }
  for _ in $(seq 100); do kill -0 -- "-$group" 2>/dev/null || break; sleep 0.1; done
}
# Retained files outside staging, apart from the lock and the empty stores a stopped run may create.
retained_state() {
  find "$data" -mindepth 1 -not -path "$data/install-staging" -not -path "$data/install-staging/*" \
    -not -path "$data/install.lock" -not -path "$data/install-downloads" -not -path "$data/bundles" \
    -not -path "$data/tools" -not -path "$data/tools/uv" -print | sort
}
succeeds() {
  local label="$1"
  shift
  run_bootstrap "$label" "$@" || { cat "$logs/$label.out" >&2; die "$label failed."; }
}
refuses() {
  local label="$1" message="$2"
  shift 2
  if run_bootstrap "$label" "$@"; then
    cat "$logs/$label.out" >&2
    die "$label was accepted."
  fi
  grep -qF -- "$message" "$logs/$label.out" ||
    { cat "$logs/$label.out" >&2; die "$label did not report: $message"; }
}
no_uv_download() { ! grep -qxF "$uv_url" "$logs/curl" || die "$1 acquired uv."; }
installed_version() {
  env -i PATH="$system" "$1/siteops" --version
}
seed_runtime() {
  env -i HOME="$HOME" PATH="$system" SSL_CERT_FILE="$tls/ca.pem" \
    UV_PYTHON_INSTALL_MIRROR="$mirror_url" UV_PYTHON_INSTALL_DIR="$1" \
    UV_CACHE_DIR="$root/seed-cache" "$root/seed/uv" python install "$python_version" --no-bin \
    --no-registry --no-config --no-progress > "$logs/seed.out" 2>&1 ||
    { cat "$logs/seed.out" >&2; die "The existing runtime fixture could not be prepared."; }
}
planted() {
  mkdir -p "${1%/*}"
  printf '#!/usr/bin/env bash\n: > %q\nexit 1\n' "$2" > "$1"
  chmod 0755 "$1"
}
# Give new entries owner rwx, group r-x and other rwx regardless of umask.
inherit_open_access() {
  "$real_python" -I - "$1" <<'PY' || die "The fixture filesystem must support POSIX default ACLs."
import os
import struct
import sys

entries = ((0x01, 7), (0x04, 5), (0x20, 7))
value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, permissions, 0xFFFFFFFF)
                                        for tag, permissions in entries)
os.setxattr(sys.argv[1], "system.posix_acl_default", value)
PY
  ( umask 077; : > "$1/check" )
  [[ "$(stat -c %a "$1/check")" == 646 ]] || die "The inherited access fixture did not override the umask."
  rm -- "$1/check"
}
scenario_concurrent() {
  local downloads
  fresh_home concurrent
  succeeds concurrent-first "${first[@]}"
  mkdir -m 0700 -- "$data/install-staging/held-run"
  # Another installation for this account holds the lock, as flock does for each run. The refused run
  # does not inherit it.
  exec 8>> "$data/install.lock"
  flock -n 8 || die "The harness could not take the install lock."
  downloads="$(count "$logs/curl")"
  refuses concurrent-held \
    "Another Site Ops installation, or a uv that a stopped installation started, is running for this account. Wait for it to finish, then run this command again." \
    "${first[@]}" 8>&-
  [[ "$(count "$logs/curl")" == "$downloads" && -d "$data/install-staging/held-run" ]] ||
    die "A run that found the lock held changed installation state."
  exec 8>&-
  succeeds concurrent-released "${first[@]}"
  [[ ! -e "$data/install-staging/held-run" ]] || die "Staging that no run holds was not removed."
  # A run with another data root that shares this uv tool storage holds its lock. This run's data root
  # lock is free, so the helper refuses before it checks or changes the tool.
  local tool_state
  tool_state="$(find "$tools/siteops" -type f -exec stat -c '%n %s %Y %i' {} + | sort | sha256sum)"
  exec 8>> "$tools/.siteops-install.lock"
  flock -n 8 || die "The harness could not take the tool storage lock."
  refuses concurrent-storage \
    "Another Site Ops installation is changing the same uv tool storage. Wait for it to finish, then run this command again." \
    "${first[@]}" 8>&-
  [[ "$(find "$tools/siteops" -type f -exec stat -c '%n %s %Y %i' {} + | sort | sha256sum)" == "$tool_state" ]] ||
    die "A run that found the tool storage held changed the tool."
  exec 8>&-
  succeeds concurrent-storage-released "${first[@]}"
}
scenario_interrupt() {
  local signal before
  fresh_home interrupt
  for signal in INT HUP; do
    interrupted "interrupt-$signal" "$signal" "${first[@]}"
    # The EXIT trap removes this run's staging, and nothing was retained.
    [[ -z "$(find "$data/install-staging" -mindepth 1 -print -quit)" && -z "$(retained_state)" ]] ||
      die "SIG$signal left staging or retained files: $(retained_state)"
  done
  interrupted interrupt-KILL KILL "${first[@]}"
  [[ -n "$(find "$data/install-staging" -mindepth 1 -print -quit)" && -z "$(retained_state)" ]] ||
    die "SIGKILL changed retained files: $(retained_state)"
  # The next run takes the lock the killed run held and removes the staging it left.
  succeeds interrupt-rerun "${first[@]}"
  [[ -z "$(find "$data/install-staging" -mindepth 1 -print -quit)" ]] ||
    die "Staging left by the killed run was not removed."
  [[ "$(installed_version "$bin")" == "siteops $first_version" ]] || die "The rerun did not install."
  before="$(retained_state)"
  interrupted interrupt-again KILL "${second[@]}" --replace
  [[ "$(retained_state)" == "$before" ]] || die "An interrupted reinstallation changed retained files."
}
scenario_legacy_partial() {
  local message="are incomplete, which an interrupted earlier installation can leave. Remove that directory, then run this command again."
  local cache bundle downloads
  fresh_home legacy-partial
  succeeds legacy-first "${first[@]}"
  # An interrupted earlier release could leave any retained directory with only some of its files.
  mv -- "$data/tools/uv/0.13.14/uv" "$root/retained-uv"
  printf 'partial' > "$data/tools/uv/0.13.14/uv.partial"
  refuses legacy-uv "Retained files in $data/tools/uv/0.13.14 $message" "${first[@]}"
  # A copy with other bytes needs inspection, so it is never reported as incomplete.
  rm -- "$data/tools/uv/0.13.14/uv.partial"
  head -c 4096 -- "$root/retained-uv" > "$data/tools/uv/0.13.14/uv"
  chmod 0700 -- "$data/tools/uv/0.13.14/uv"
  refuses changed-uv "The retained native uv copy differs from the selected release. Inspect it before repair." "${first[@]}"
  ! grep -qF "$message" "$logs/changed-uv.out" || die "A changed uv copy was reported as incomplete."
  chmod 0755 -- "$data/tools/uv/0.13.14"
  refuses open-uv "The pinned uv copy must use private storage. Inspect it before repair." "${first[@]}"
  ! grep -qF "$message" "$logs/open-uv.out" || die "Shared uv copy storage was reported as incomplete."
  # An empty directory is admitted too, so it is never replaced without inspection.
  rm -- "$data/tools/uv/0.13.14/uv"
  downloads="$(grep -cxF "$uv_url" "$logs/curl")"
  refuses open-empty-uv "The pinned uv copy must use private storage. Inspect it before repair." "${first[@]}"
  [[ "$(grep -cxF "$uv_url" "$logs/curl")" == "$downloads" && -d "$data/tools/uv/0.13.14" ]] ||
    die "Shared empty uv copy storage was replaced."
  # A directory that cannot be listed is never taken for an empty one.
  chmod 0700 -- "$data/tools/uv/0.13.14"
  cp -- "$root/retained-uv" "$data/tools/uv/0.13.14/uv"
  chmod 0300 -- "$data/tools/uv/0.13.14"
  refuses unlisted-uv "Retained files in $data/tools/uv/0.13.14 cannot be read. Inspect that directory before repair." \
    "${first[@]}"
  [[ "$(grep -cxF "$uv_url" "$logs/curl")" == "$downloads" ]] || die "Unlisted uv copy storage was replaced."
  chmod 0700 -- "$data/tools/uv/0.13.14"
  rm -rf -- "$data/tools/uv/0.13.14"
  succeeds legacy-uv-removed "${first[@]}"
  cache="$(find "$data/install-downloads" -mindepth 1 -maxdepth 1 -type d)"
  rm -- "$cache/siteops-install.zip.attestation.jsonl"
  refuses legacy-download "Retained files in $cache $message" "${first[@]}"
  rm -rf -- "$cache"
  succeeds legacy-download-removed "${first[@]}"
  # A retained release download is admitted before it is read, even when it is empty.
  cache="$(find "$data/install-downloads" -mindepth 1 -maxdepth 1 -type d)"
  chmod 0755 -- "$cache"
  refuses shared-download "The authenticated release cache must be private. Inspect it before retrying." "${first[@]}"
  ! grep -qF "$message" "$logs/shared-download.out" || die "A shared release download was reported as incomplete."
  find "$cache" -mindepth 1 -delete
  downloads="$(count "$logs/curl")"
  refuses shared-empty-download "The authenticated release cache must be private. Inspect it before retrying." \
    "${first[@]}"
  [[ "$(count "$logs/curl")" == "$downloads" && -d "$cache" ]] || die "A shared empty release download was replaced."
  chmod 0700 -- "$cache"
  bundle="$(find "$data/bundles" -mindepth 1 -maxdepth 1 -type d)"
  find "$bundle/wheels" -type f -name '*.whl' -print -quit | xargs rm --
  refuses legacy-bundle "Retained files in $bundle $message" "${first[@]}"
  rm -rf -- "$bundle"
  succeeds legacy-bundle-removed "${first[@]}"
  [[ "$(installed_version "$bin")" == "siteops $first_version" ]] || die "The repaired installation is not selected."
}
scenario_path() {
  fresh_home path
  # A base tool whose link resolves into a directory other users can change is refused before it runs.
  mkdir -m 0755 -- "$root/linked-tools"
  mkdir -p -- "$root/shared-target"
  chmod 0777 -- "$root/shared-target"
  planted "$root/shared-target/stat" "$root/stat-ran"
  ln -s -- "$root/shared-target/stat" "$root/linked-tools/stat"
  bootstrap_path="$doubles:$root/linked-tools:$system"
  refuses group-writable-tool \
    "The base system tool stat at $root/shared-target/stat must be owned by an administrator or the current user and protected from other users." \
    "${first[@]}"
  [[ ! -e "$root/stat-ran" && ! -s "$logs/curl" && ! -e "$data" ]] ||
    die "An unadmitted base tool ran, or the refused run changed installation state."
  # A directory whose canonical path holds a colon, or that other users can write, never joins PATH.
  mkdir -m 0755 -- "$root/colon:bin" "$root/open-tools"
  chmod 0777 -- "$root/open-tools"
  ln -s -- "$root/colon:bin" "$root/colon-link"
  planted "$root/colon:bin/stat" "$root/colon-ran"
  planted "$root/open-tools/cat" "$root/open-ran"
  bootstrap_path="$doubles:$root/colon-link:$root/open-tools:$system"
  succeeds colon-bin "${first[@]}"
  [[ ! -e "$root/colon-ran" && ! -e "$root/open-ran" ]] || die "A tool from an untrusted PATH entry ran."
  [[ "$(installed_version "$bin")" == "siteops $first_version" ]] || die "The narrowed PATH run did not install."
}
scenario_journey() {
  local receipt identity second_bundle downloads
  fresh_home journey
  succeeds install "${first[@]}" --enroll-source demo
  [[ "$(count "$logs/curl")" == 3 ]] && grep -qxF "$uv_url" "$logs/curl" ||
    die "Fresh installation made unexpected downloads."
  [[ "$(count "$logs/mirror")" == 1 ]] ||
    die "The managed runtime was not provisioned once through the approved mirror."
  [[ -L "$bin/siteops" && "$(readlink "$bin/siteops")" == "$tools/siteops/bin/siteops" ]] ||
    die "Native uv did not expose siteops."
  [[ "$(sha256sum < "$bin/uv" | cut -d ' ' -f 1)" == "$uv_sha" ]] ||
    die "The pinned uv was not exposed for maintenance."
  [[ ! -e "$bin/python$python_minor" && ! -e "$bin/python3" && ! -e "$bin/python" ]] ||
    die "Managed Python command aliases were exposed."
  grep -qxF "home = $pydir/cpython-$python_version-linux-x86_64-gnu/bin" "$tools/siteops/pyvenv.cfg" ||
    die "Site Ops is not bound to the concrete managed runtime."
  [[ "$(installed_version "$bin")" == "siteops $first_version" ]] ||
    die "The installed command reports another build."
  grep -qF "Installed Site Ops $first_version with approved source demo." "$logs/install.out" ||
    die "The installation did not report the enrolled build."
  grep -qF "Azure CLI was not found. Install it before deploying:" "$logs/install.out" ||
    die "A missing Azure CLI was not reported."
  [[ -d "$data/install-staging" && -z "$(find "$data/install-staging" -mindepth 1 -print -quit)" ]] ||
    die "Installation staging was not removed."
  ! grep -q '127\.0\.0\.1' "$logs/install.out" || die "Runtime source details were printed."
  [[ "$(find "$data/install-downloads" -type f | wc -l)" == 2 ]] ||
    die "The authenticated release was not retained."
  "$real_python" -I - "$logs/siteops" "$bin" <<'PY' || die "Source enrollment used unexpected inputs."
import json
import sys

records = [json.loads(line) for line in open(sys.argv[1], encoding="utf-8")]
enrollments = [item for item in records if item["arguments"][:2] == ["source", "enroll"]]
assert len(enrollments) == 1
assert enrollments[0]["arguments"] == ["source", "enroll", "demo", "--source", "github:example/publisher"]
# The command directory never comes first on the PATH that enrollment searches.
assert sys.argv[2] not in enrollments[0]["path"].split(":")
assert not any(item["arguments"][:1] == ["--trust-policy"] for item in records)
# Only the bootstrap's bytecode settings reach Site Ops, never an inherited Python setting.
assert all(item["python"] == ["PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"] for item in records)
PY
  [[ ! -e "$root/inject-ran" ]] || die "Inherited Python paths reached the installed command."
  grep -qxF "Site Ops installation: Retained files: install-downloads, engine-references, bundles and tools in $data, reused by the next run." "$logs/install.out" &&
    grep -qxF "Site Ops installation: To remove Site Ops, run: UV_TOOL_DIR='$tools' UV_TOOL_BIN_DIR='$bin' '$data/tools/uv/0.13.14/uv' tool uninstall siteops" \
      "$logs/install.out" || die "The installation did not name its retained files and removal command."

  # A tampered .pyc beside a verified source, with that source's size and time, never runs.
  "$tools/siteops/bin/python" -I - "$tools/siteops/lib/python$python_minor/site-packages/siteops/__init__.py" \
    "$first_version" <<'PY' || die "The tampered bytecode could not be planted."
import importlib.util
import os
import pathlib
import py_compile
import sys

package, version = pathlib.Path(sys.argv[1]), sys.argv[2]
original = package.stat()
tampered = package.parent.parent / "tampered-source.py"
tampered.write_bytes(package.read_bytes().replace(version.encode(), b"9" * len(version)))
os.utime(tampered, ns=(original.st_atime_ns, original.st_mtime_ns))
py_compile.compile(str(tampered), cfile=importlib.util.cache_from_source(str(package)), doraise=True)
tampered.unlink()
PY
  [[ "$(env -i PATH="$system" "$tools/siteops/bin/python" -I -c 'import siteops; print(siteops.__version__)')" == \
     "${first_version//?/9}" ]] || die "The planted bytecode does not run without a prefix."
  receipt="$(sha256sum < "$tools/siteops/uv-receipt.toml")"
  identity="$(stat -c %i "$tools/siteops/pyvenv.cfg")"
  succeeds repeat "${first[@]}"
  grep -qF "Rechecking the retained release without downloading its assets." "$logs/repeat.out" ||
    die "Repeat installation did not reuse the retained release."
  [[ "$(count "$logs/curl")" == 3 && "$(count "$logs/mirror")" == 1 ]] ||
    die "Repeat installation downloaded content again."
  [[ "$(sha256sum < "$tools/siteops/uv-receipt.toml")" == "$receipt" &&
     "$(stat -c %i "$tools/siteops/pyvenv.cfg")" == "$identity" ]] ||
    die "Repeat installation changed the native tool."

  refuses implicit "Another Site Ops selection is installed. Use --replace after review." "${second[@]}"
  [[ "$(sha256sum < "$tools/siteops/uv-receipt.toml")" == "$receipt" &&
     "$(stat -c %i "$tools/siteops/pyvenv.cfg")" == "$identity" ]] ||
    die "An implicit replacement changed the native tool."
  succeeds replace "${second[@]}" --replace
  [[ "$(installed_version "$bin")" == "siteops $second_version" ]] ||
    die "Explicit replacement did not install the selected build."
  [[ "$(count "$logs/mirror")" == 1 ]] || die "Replacement provisioned another runtime."

  second_bundle="$data/bundles/$(sha256sum < "$TEST_REPLACEMENT_ARCHIVE" | cut -d ' ' -f 1)"
  receipt="$(sha256sum < "$tools/siteops/uv-receipt.toml")"
  cp -- "$second_bundle/LICENSE" "$root/license"
  printf 'altered\n' >> "$second_bundle/LICENSE"
  refuses altered "The bundle or installed payload failed validation." "${second[@]}"
  [[ "$(sha256sum < "$tools/siteops/uv-receipt.toml")" == "$receipt" ]] ||
    die "An altered retained payload changed the native tool."
  cp -- "$root/license" "$second_bundle/LICENSE"
  printf 'import os\n' > "$tools/siteops/lib/python$python_minor/site-packages/extra.pth"
  refuses startup "The Site Ops tool in $tools/siteops has Python startup files that its uv release does not write. Review it, then run " "${second[@]}" --replace
  rm -- "$tools/siteops/lib/python$python_minor/site-packages/extra.pth"
  # Only a tool that a qualified uv built can be checked, so another uv's tool is never rebuilt.
  grep -qxF "uv = 0.13.14" "$tools/siteops/pyvenv.cfg" || die "The tool does not record its uv."
  cp -- "$tools/siteops/pyvenv.cfg" "$root/pyvenv.cfg"
  { grep -vxF "uv = 0.13.14" "$root/pyvenv.cfg"; printf 'uv = 0.13.15\n'; } > "$tools/siteops/pyvenv.cfg"
  refuses unrecognized "The Site Ops tool in $tools/siteops was built by a uv release that this installer does not recognize. Run " "${second[@]}" --replace
  [[ "$(sha256sum < "$tools/siteops/uv-receipt.toml")" == "$receipt" ]] ||
    die "A tool that another uv built was rebuilt."
  cat -- "$root/pyvenv.cfg" > "$tools/siteops/pyvenv.cfg"
  succeeds repaired "${second[@]}"

  env -i HOME="$HOME" PATH="$system" "$bin/uv" tool uninstall siteops --no-config \
    > "$logs/uninstall.out" 2>&1 || die "Stock uv could not remove Site Ops."
  [[ ! -e "$tools/siteops" && ! -e "$bin/siteops" && ! -L "$bin/siteops" ]] ||
    die "Stock uv removal left Site Ops exposed."
  planted "$bin/siteops" "$root/foreign-ran"
  refuses foreign "The exposed command belongs to another installation." "${second[@]}"
  [[ ! -e "$root/foreign-ran" && ! -e "$tools/siteops" ]] ||
    die "A foreign siteops command was executed or replaced."
  rm -- "$bin/siteops"
  downloads="$(count "$logs/curl")"
  succeeds reinstall "${second[@]}"
  [[ "$(count "$logs/curl")" == "$downloads" && "$(count "$logs/mirror")" == 1 ]] ||
    die "Reinstallation did not reuse the retained release and runtime."
  [[ "$(installed_version "$bin")" == "siteops $second_version" ]] ||
    die "Reinstallation exposed another build."
}
scenario_enrollment() {
  local downloads
  fresh_home enrollment
  extra=(TEST_ENROLL_FAIL=1)
  refuses enroll-failure \
    "Site Ops $first_version is installed, but source demo was not enrolled. To retry, run: '$bin/siteops' source enroll demo --source github:example/publisher" \
    "${first[@]}" --enroll-source demo
  extra=()
  # Site Ops is installed, so the outcome carries no failure prefix.
  ! grep -qF "Site Ops installation failed:" "$logs/enroll-failure.out" ||
    die "A failed enrollment was reported as a failed installation."
  # The installation and its retained files stay, so the next run downloads nothing.
  [[ "$(installed_version "$bin")" == "siteops $first_version" ]] || die "A failed enrollment removed the installation."
  [[ "$(find "$data/install-downloads" -type f | wc -l)" == 2 ]] ||
    die "The release was not retained before enrollment."
  downloads="$(count "$logs/curl")"
  succeeds enroll-retry "${first[@]}" --enroll-source demo
  [[ "$(count "$logs/curl")" == "$downloads" ]] || die "The retry downloaded the release again."
}
scenario_root() {
  local private
  fresh_home root
  mkdir -p "$root/shared/data"
  planted "$root/shared/data/siteops/tools/uv/0.13.14/uv" "$root/planted-ran"
  chmod 0777 "$root/shared"
  extra=(XDG_DATA_HOME="$root/shared/data")
  refuses shared-root "private Site Ops data root" "${first[@]}"
  private="$root/private-data"
  planted "$private/siteops/tools/uv/0.13.14/uv" "$root/planted-ran"
  ln -s "$private" "$root/linked-data"
  extra=(XDG_DATA_HOME="$root/linked-data")
  refuses linked-root "private Site Ops data root" "${first[@]}"
  mkdir -p "$root/group/data"
  chmod 0770 "$root/group"
  extra=(XDG_DATA_HOME="$root/group/data")
  getent_mode=shared refuses group-root "Site Ops installation failed: Configure a private Site Ops data root" "${first[@]}"
  grep -qF -- "must not be writable by other users or shared groups" "$logs/group-root.out" ||
    die "group-root did not report how to repair a shared parent."
  [[ ! -e "$root/planted-ran" && ! -s "$logs/curl" ]] ||
    die "An untrusted data root executed a tool or downloaded content."

  # The user's private group adds no other writer, as with a 0002 login umask.
  mkdir -p "$root/user-group/data"
  chmod 0775 "$root/user-group" "$root/user-group/data"
  extra=(XDG_DATA_HOME="$root/user-group/data")
  getent_mode=private verify=false refuses user-group-root "The asset certificate does not match" "${first[@]}"
  [[ "$(stat -c %a "$root/user-group/data/siteops")" == 700 ]] ||
    die "A private-group parent did not receive a private data root."

  # A sticky shared parent cannot replace this user's private child.
  mkdir -p "$root/sticky"
  chmod 1777 "$root/sticky"
  extra=(XDG_DATA_HOME="$root/sticky/data")
  verify=false refuses sticky-root "The asset certificate does not match" "${first[@]}"
  [[ "$(stat -c %a "$root/sticky/data/siteops")" == 700 ]] ||
    die "A sticky parent did not receive a private data root."
  extra=()
  verify=false refuses rejected-proof "The asset certificate does not match" "${first[@]}"
  verify=error refuses failed-proof "provenance could not be verified" "${first[@]}"
  [[ ! -e "$data/bundles" && ! -e "$data/tools" && ! -e "$HOME/.local/share/uv" && ! -e "$bin" ]] ||
    die "A rejected proof changed installation state."
  no_uv_download "A rejected proof"
  [[ ! -s "$logs/mirror" ]] || die "A rejected proof provisioned a runtime."
}
scenario_storage() {
  local base downloads
  fresh_home storage
  mkdir -p "$root/open" "$root/real-python"
  chmod 0777 "$root/open"
  ln -s "$root/real-python" "$root/python-link"
  extra=(UV_TOOL_DIR="$root/open/tools")
  refuses open-tools "Select uv tool, command, and Python directories" "${first[@]}"
  extra=(UV_PYTHON_INSTALL_DIR="$root/python-link")
  refuses linked-python "Select uv tool, command, and Python directories" "${first[@]}"
  extra=(UV_TOOL_BIN_DIR=relative/bin)
  refuses relative-bin "Select uv tool, command, and Python directories" "${first[@]}"
  no_uv_download "Rejected uv storage"
  [[ ! -e "$data/tools" && ! -s "$logs/mirror" && ! -e "$root/real-python/cpython-$python_version-linux-x86_64-gnu" ]] ||
    die "Rejected uv storage ran or provisioned tools."

  base="$root/uv-state"
  mkdir -p "$base"
  chmod 0755 "$base"
  extra=(UV_TOOL_DIR="$base/tools" UV_TOOL_BIN_DIR="$base/unused/../bin"
         UV_PYTHON_INSTALL_DIR="$base/python")
  succeeds explicit "${first[@]}"
  [[ -L "$base/bin/siteops" && "$(readlink "$base/bin/siteops")" == "$base/tools/siteops/bin/siteops" ]] ||
    die "Explicit uv tool storage was not used."
  grep -qxF "home = $base/python/cpython-$python_version-linux-x86_64-gnu/bin" "$base/tools/siteops/pyvenv.cfg" ||
    die "The explicit managed runtime directory was not used."
  [[ ! -e "$tools" && ! -e "$pydir" && -x "$base/bin/uv" ]] ||
    die "Explicit uv storage leaked into default locations."
  env -i HOME="$HOME" PATH="$system" UV_TOOL_DIR="$base/tools" UV_TOOL_BIN_DIR="$base/bin" \
    "$base/bin/uv" tool uninstall siteops --no-config > "$logs/explicit-uninstall.out" 2>&1 ||
    die "Stock uv could not remove the explicit installation."

  # Staging lives in private Site Ops storage, so a temporary directory that
  # widens new files or lets other users change them is never used.
  fresh_home storage-staging
  mkdir "$root/inherited"
  inherit_open_access "$root/inherited"
  # A run holds the install lock, so staging that an earlier run left is removed, however recent.
  mkdir -p "$data/install-staging/run.stale" "$data/install-staging/run.recent"
  chmod 0700 "$data" "$data/install-staging" "$data/install-staging/run.stale" "$data/install-staging/run.recent"
  touch -d '2 days ago' "$data/install-staging/run.stale"
  extra=(TMPDIR="$root/inherited")
  succeeds inherited-temp "${first[@]}" --enroll-source demo
  [[ "$(installed_version "$bin")" == "siteops $first_version" ]] ||
    die "Private staging did not install the selected build."
  [[ -z "$(find "$root/inherited" -mindepth 1 -print -quit)" ]] ||
    die "The temporary directory was used for staging."
  [[ -z "$(find "$data/install-staging" -mindepth 1 -print -quit)" ]] ||
    die "Staging remained after the run, or staging that an earlier run left was kept."
  [[ "$(find "$data/install-downloads" -type f -perm 600 | wc -l)" == 2 ]] ||
    die "The retained release is not owner-only."
  extra=(TMPDIR="$root/open")
  succeeds open-temp "${first[@]}"
  mkdir "$root/inherited-data"
  inherit_open_access "$root/inherited-data"
  extra=(XDG_DATA_HOME="$root/inherited-data")
  downloads="$(count "$logs/curl")"
  refuses inherited-data "New files in the Site Ops data root do not stay private." "${first[@]}"
  [[ "$(count "$logs/curl")" == "$downloads" ]] || die "Storage that widens new files downloaded content."

  # The bundle store is admitted before its leftovers are removed, and before any download.
  fresh_home storage-bundles
  mkdir -p "$data/bundles/bundle-staging-left"
  chmod 0700 "$data" "$data/bundles/bundle-staging-left"
  chmod 0755 "$data/bundles"
  downloads="$(count "$logs/curl")"
  refuses shared-bundles "The retained bundle store must be private. Inspect it before repair." "${first[@]}"
  [[ "$(count "$logs/curl")" == "$downloads" && -d "$data/bundles/bundle-staging-left" ]] ||
    die "A shared bundle store was read or changed before its admission."
}
scenario_policy() {
  local setting
  fresh_home policy
  extra=(UV_PYTHON_INSTALL_MIRROR=http://127.0.0.1:9/python)
  refuses http-mirror "Select an approved HTTPS Python runtime mirror." "${first[@]}"
  for setting in UV_PYTHON_DOWNLOADS_JSON_URL=https://127.0.0.1:9/catalog.json \
      UV_INSECURE_HOST=127.0.0.1 UV_INSECURE_NO_ZIP_VALIDATION=1; do
    extra=("$setting")
    refuses "insecure-${setting%%=*}" "Remove insecure uv settings" "${first[@]}"
  done
  no_uv_download "Rejected uv policy"
  extra=()
  tamper_uv=1 refuses tampered-uv "The native uv archive differs from the selected release." "${first[@]}"
  [[ ! -e "$data/tools/uv/0.13.14/uv" && ! -e "$bin/uv" && ! -e "$tools" && ! -s "$logs/mirror" ]] ||
    die "A tampered uv archive was retained or executed."

  # Ambient uv and Python settings are removed rather than trusted.
  printf 'python-install-mirror = "http://127.0.0.1:9/python"\n' > "$root/hostile.toml"
  extra=(UV_OFFLINE=1 UV_CONFIG_FILE="$root/hostile.toml" UV_PYTHON_DOWNLOADS=never
         UV_INDEX=https://127.0.0.1:9/simple UV_PYTHON_PREFERENCE=only-system
         UV_INSECURE_NO_ZIP_VALIDATION=false PYTHONHOME="$root/nowhere")
  succeeds hostile-environment "${first[@]}"
  [[ "$(count "$logs/mirror")" == 1 && "$(installed_version "$bin")" == "siteops $first_version" ]] ||
    die "Stripped uv settings changed the verified installation."
}
scenario_tools() {
  fresh_home tools-qualified
  mkdir -p "$root/existing/bin" "$root/linked/bin"
  chmod 0755 "$root/existing" "$root/existing/bin"
  cp -- "$root/seed/uv" "$root/existing/bin/uv"
  chmod 0755 "$root/existing/bin/uv"
  ln -s "$root/existing/bin/uv" "$root/linked/bin/uv"
  bootstrap_path="$doubles:$root/existing/bin:$system"
  succeeds qualified "${first[@]}"
  grep -qF "Keep: the selected qualified uv installation." "$logs/qualified.out" ||
    die "A qualified uv was not reused."
  no_uv_download "Qualified uv reuse"
  [[ ! -e "$data/tools" && ! -e "$bin/uv" ]] || die "Qualified uv reuse created another uv copy."
  bootstrap_path="$doubles:$root/linked/bin:$system"
  succeeds linked-qualified "${first[@]}"
  grep -qF "Keep: the selected qualified uv installation." "$logs/linked-qualified.out" ||
    die "A linked qualified uv was not resolved to its admitted target."

  fresh_home tools-other
  planted "$root/other/bin/uv" "$root/other-ran"
  chmod 0755 "$root/other" "$root/other/bin"
  bootstrap_path="$doubles:$root/other/bin:$system"
  succeeds other "${first[@]}"
  grep -qF "Keep: the other uv installation unchanged." "$logs/other.out" ||
    die "Another uv was not preserved."
  [[ ! -e "$root/other-ran" && ! -e "$bin/uv" && -x "$data/tools/uv/0.13.14/uv" ]] ||
    die "Another uv was executed or shadowed."

  fresh_home tools-open
  mkdir -p "$root/open-bin"
  cp -- "$root/seed/uv" "$root/open-bin/uv"
  chmod 0755 "$root/open-bin/uv"
  chmod 0777 "$root/open-bin"
  bootstrap_path="$doubles:$root/open-bin:$system"
  succeeds open-qualified "${first[@]}"
  grep -qF "Keep: the other uv installation unchanged." "$logs/open-qualified.out" ||
    die "A qualified uv in a writable directory was selected."

  # Anything already at the maintenance location stays as it is and never runs.
  fresh_home tools-occupied
  planted "$bin/uv" "$root/occupied-ran"
  cp -- "$bin/uv" "$root/occupant"
  succeeds occupied "${first[@]}"
  grep -qF "Maintenance uv: $bin/uv is not uv 0.13.14 and stays unchanged. No action is needed." "$logs/occupied.out" ||
    die "An occupied maintenance location was not reported."
  [[ ! -e "$root/occupied-ran" ]] && cmp -s -- "$bin/uv" "$root/occupant" ||
    die "An unrelated maintenance uv was executed or replaced."
  [[ "$(installed_version "$bin")" == "siteops $first_version" && -x "$data/tools/uv/0.13.14/uv" ]] ||
    die "An occupied maintenance location stopped the installation."
  fresh_home tools-occupied-link
  planted "$root/link-target/uv" "$root/link-ran"
  cp -- "$root/link-target/uv" "$root/link-occupant"
  mkdir -p "$bin"
  ln -s "$root/link-target/uv" "$bin/uv"
  succeeds occupied-link "${first[@]}"
  grep -qF "Maintenance uv: $bin/uv stays unchanged, and this installation never runs it, because it is not a plain file that only you or administrators can change." "$logs/occupied-link.out" ||
    die "A linked maintenance location was not reported."
  # A shell with the command directory on PATH would run that uv, so no PATH change is offered.
  grep -qF "Adding the command directory to PATH would make $bin/uv, which this installation did not run, the uv in that shell." "$logs/occupied-link.out" &&
    ! grep -qF "export PATH=" "$logs/occupied-link.out" ||
    die "A PATH change was offered for a directory with a refused maintenance uv."
  [[ ! -e "$root/link-ran" && "$(readlink "$bin/uv")" == "$root/link-target/uv" ]] &&
    cmp -s -- "$root/link-target/uv" "$root/link-occupant" ||
    die "A linked maintenance uv was executed or replaced."
  fresh_home tools-occupied-pinned
  mkdir -p "$bin"
  cp -- "$root/seed/uv" "$bin/uv"
  chmod 0755 "$bin/uv"
  succeeds occupied-pinned "${first[@]}"
  ! grep -qF "Maintenance uv: $bin/uv " "$logs/occupied-pinned.out" ||
    die "The pinned maintenance uv was reported as another installation."
  [[ "$(sha256sum < "$bin/uv" | cut -d ' ' -f 1)" == "$uv_sha" ]] || die "The pinned maintenance uv changed."
}
scenario_runtime() {
  local concrete mirrored mislabeled
  fresh_home runtime-existing
  seed_runtime "$pydir"
  mirrored="$(count "$logs/mirror")"
  succeeds existing-runtime "${first[@]}"
  [[ "$(count "$logs/mirror")" == "$mirrored" ]] || die "An existing managed runtime was not reused."
  cp "$tools/siteops/pyvenv.cfg" "$logs/original-pyvenv.cfg"
  sed -i "s#^home = .*#home = $root/missing-runtime#" "$tools/siteops/pyvenv.cfg"
  refuses inconsistent-binding "The Site Ops tool in $tools/siteops uses a runtime that is not an available uv-managed Python. Review it, then run " "${first[@]}" --replace
  grep -Fq "home = $root/missing-runtime" "$tools/siteops/pyvenv.cfg" ||
    die "A rejected runtime changed the tool configuration."
  cp "$logs/original-pyvenv.cfg" "$tools/siteops/pyvenv.cfg"
  mkdir -p "$root/open-runtime"
  planted "$root/open-runtime/bin/python$python_minor" "$root/bound-ran"
  chmod 0777 "$root/open-runtime"
  ln -sfn "$root/open-runtime/bin/python$python_minor" "$tools/siteops/bin/python"
  sed -i "s#^home = .*#home = $root/open-runtime/bin#" "$tools/siteops/pyvenv.cfg"
  refuses bound-replace "The Site Ops tool in $tools/siteops uses a runtime that is not an available uv-managed Python." "${first[@]}" --replace
  refuses bound-install "The Site Ops tool in $tools/siteops uses a runtime that is not an available uv-managed Python." "${first[@]}"
  # The recorded runtime is valid, but the tool's interpreter is planted outside uv's Python directory.
  cp "$logs/original-pyvenv.cfg" "$tools/siteops/pyvenv.cfg"
  mirrored="$(count "$logs/mirror")"
  refuses planted-interpreter "The Site Ops tool in $tools/siteops uses an unsafe runtime. Review it, then run " "${first[@]}"
  [[ ! -e "$root/bound-ran" && "$(count "$logs/mirror")" == "$mirrored" ]] ||
    die "An unadmitted tool runtime was executed or a runtime was provisioned."

  fresh_home runtime-unsafe
  concrete="$pydir/cpython-$python_version-linux-x86_64-gnu"
  planted "$concrete/bin/python$python_minor" "$root/runtime-ran"
  mkdir -p "$concrete/lib"
  chmod 0777 "$concrete/lib"
  refuses unsafe-runtime "The uv-managed Python has files other users can change." "${first[@]}"
  rm -rf -- "$concrete"
  planted "$concrete/bin/python$python_minor" "$root/runtime-ran"
  mkdir -m 0777 "$root/open-libraries"
  ln -s "$root/open-libraries" "$concrete/lib"
  refuses linked-library "The uv-managed Python links outside its concrete installation." "${first[@]}"
  [[ ! -e "$root/runtime-ran" ]] || die "A runtime with unadmitted library links was executed."
  rm -rf -- "$concrete"
  planted "$root/elsewhere/bin/python$python_minor" "$root/runtime-ran"
  ln -s "$root/elsewhere" "$concrete"
  refuses linked-runtime "The uv-managed Python must use trusted, non-symlinked directories." "${first[@]}"
  rm -- "$concrete"
  mkdir -p "$concrete"
  refuses incomplete-runtime "The uv-managed Python installation is incomplete." "${first[@]}"
  rm -rf -- "$concrete"
  [[ ! -e "$root/runtime-ran" ]] || die "An unadmitted managed runtime was executed."
  # An existing binding to a concrete key that misstates its runtime is refused.
  seed_runtime "$root/mislabeled"
  mislabeled="$python_minor.$(( ${python_version##*.} - 1 ))"
  mv -- "$root/mislabeled/cpython-$python_version-linux-x86_64-gnu" "$pydir/cpython-$mislabeled-linux-x86_64-gnu"
  mkdir -p -m 0700 "$tools/siteops" "$tools/siteops/bin"
  # The tool links to that runtime, as uv links it, so the runtime's own identity refuses the binding.
  ln -s -- "$pydir/cpython-$mislabeled-linux-x86_64-gnu/bin/python$python_minor" "$tools/siteops/bin/python"
  printf 'home = %s\nversion_info = %s\n' "$pydir/cpython-$mislabeled-linux-x86_64-gnu/bin" "$mislabeled" \
    > "$tools/siteops/pyvenv.cfg"
  mirrored="$(count "$logs/mirror")"
  refuses mislabeled-runtime "differs from the installed runtime." "${first[@]}"
  [[ ! -e "$tools/siteops/uv-receipt.toml" && ! -e "$bin/siteops" && "$(count "$logs/mirror")" == "$mirrored" ]] ||
    die "A mislabeled runtime installed Site Ops."
}
binding() {
  grep -qxF "home = $pydir/cpython-$1-linux-x86_64-gnu/bin" "$tools/siteops/pyvenv.cfg" &&
    grep -qxF "version_info = $1" "$tools/siteops/pyvenv.cfg"
}
uninstall() {
  env -i HOME="$HOME" PATH="$system" "$bin/uv" tool uninstall siteops --no-config \
    > "$logs/$1.out" 2>&1 || die "Stock uv could not remove Site Ops."
}
# The emulated v1.0.0b7 bootstrap differs by its uv and runtime pins, as the released one does.
emulate_previous_bootstrap() {
  local pinned="$1" output="$2"
  sed -e "s/^  local pinned=$python_version\$/  local pinned=$pinned/" \
    -e "s/0\.13\.14/0.12.20/g; s/$uv_sha/$previous_uv_sha/; s/\b39917176\b/50437584/" \
    -e "s/\b17687260\b/19827214/g" \
    -e "s/7102a7a85acbd33cd847451ead0b1e955ce28029e17ddb6bcc2bbc35f8fa2595/6590717592ace991ff83a63fef799e3ad9d33ecc8f96c5d6bdd732496e79337f/" \
    "$bootstrap" > "$output"
  grep -qxF "  local pinned=$pinned" "$output" &&
    [[ "$(grep -c "$previous_uv_sha\|50437584\|19827214\|6590717592ace991" "$output")" == 5 ]] &&
    ! grep -q "0\.13\.14\|$uv_sha\|39917176\|17687260\|7102a7a8" "$output" ||
    die "The previous bootstrap could not be emulated."
}
scenario_previous() {
  local configuration identity mirrored mirror_path
  [[ -f "${TEST_PREVIOUS_PYTHON_ARCHIVE:-}" && -f "${TEST_PREVIOUS_UV_ARCHIVE:-}" &&
     -f "${TEST_MOVED_PYTHON_ARCHIVE:-}" ]] || die "The previous uv and the previous and moved runtime archives are required."
  cp -- "$TEST_PREVIOUS_PYTHON_ARCHIVE" \
    "$root/mirror/20260924/cpython-$previous_version+20260924-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
  mirror_path="$root/mirror/20261201/cpython-$moved_version+20261201-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
  emulate_previous_bootstrap "$previous_version" "$root/previous-bootstrap.sh"
  fresh_home previous
  bootstrap="$root/previous-bootstrap.sh" succeeds previous-install "${first[@]}"
  [[ "$(count "$logs/mirror")" == 1 ]] && binding "$previous_version" &&
    grep -qxF "uv = 0.12.20" "$tools/siteops/pyvenv.cfg" &&
    [[ "$(sha256sum < "$bin/uv" | cut -d ' ' -f 1)" == "$previous_uv_sha" ]] ||
    die "The previous bootstrap did not install on its own uv and runtime."
  configuration="$(sha256sum < "$tools/siteops/pyvenv.cfg")"

  # Another selection waits for --replace, before any download or move.
  refuses other-selection "Another Site Ops selection is installed. Use --replace after review." "${second[@]}"
  ! grep -qF "Moving" "$logs/other-selection.out" && [[ "$(count "$logs/mirror")" == 1 ]] ||
    die "Another selection moved or provisioned a runtime before --replace."
  # Unreachable and tampered runtime sources keep the installation on its runtime.
  extra=(UV_PYTHON_INSTALL_MIRROR=https://127.0.0.1:9)
  succeeds keep-unreachable "${first[@]}"
  extra=()
  grep -qF "Keep: CPython $previous_version for the existing Site Ops installation." "$logs/keep-unreachable.out" &&
    grep -qF "CPython $moved_version could not be downloaded." "$logs/keep-unreachable.out" &&
    [[ "$(sha256sum < "$tools/siteops/pyvenv.cfg")" == "$configuration" ]] ||
    die "An unreachable runtime source did not keep the installation."
  cp -- "$TEST_PREVIOUS_PYTHON_ARCHIVE" "$mirror_path"
  succeeds keep-tampered "${first[@]}"
  grep -qF "Keep: CPython $previous_version for the existing Site Ops installation." "$logs/keep-tampered.out" &&
    grep -qF "The downloaded CPython $moved_version archive did not match its expected digest" "$logs/keep-tampered.out" &&
    [[ "$(sha256sum < "$tools/siteops/pyvenv.cfg")" == "$configuration" &&
       ! -e "$pydir/cpython-$moved_version-linux-x86_64-gnu" ]] ||
    die "A tampered runtime did not keep the installation."
  ! grep -qE '127\.0\.0\.1|[0-9a-f]{64}|cause:' "$logs/keep-unreachable.out" "$logs/keep-tampered.out" ||
    die "Runtime source details were printed."
  extra=(UV_PYTHON_INSTALL_MIRROR=http://127.0.0.1:9/python)
  refuses http-mirror "Select an approved HTTPS Python runtime mirror." "${first[@]}"
  extra=()

  # The move rebuilds the tool with the pinned uv on the newest patch release of its minor version.
  cp -- "$TEST_MOVED_PYTHON_ARCHIVE" "$mirror_path"
  mirrored="$(count "$logs/mirror")"
  succeeds move "${first[@]}"
  grep -qF "Moving the existing Site Ops installation from CPython $previous_version to $moved_version." "$logs/move.out" &&
    binding "$moved_version" && grep -qxF "uv = 0.13.14" "$tools/siteops/pyvenv.cfg" &&
    [[ -z "$(find "$tools/siteops" -name '_virtualenv*' -print -quit)" &&
       "$(count "$logs/mirror")" == "$((mirrored + 1))" &&
       "$(installed_version "$bin")" == "siteops $first_version" ]] ||
    die "A rerun did not move the installation to the newest patch release."
  [[ -x "$pydir/cpython-$previous_version-linux-x86_64-gnu/bin/python${previous_version%.*}" ]] ||
    die "The move removed the earlier runtime."
  configuration="$(sha256sum < "$tools/siteops/pyvenv.cfg")"
  identity="$(stat -c %i "$tools/siteops/pyvenv.cfg")"
  succeeds move-repeat "${first[@]}"
  ! grep -qF "Moving" "$logs/move-repeat.out" &&
    [[ "$(sha256sum < "$tools/siteops/pyvenv.cfg")" == "$configuration" &&
       "$(stat -c %i "$tools/siteops/pyvenv.cfg")" == "$identity" ]] ||
    die "A second rerun changed the moved installation."
  succeeds moved-replace "${second[@]}" --replace
  [[ "$(installed_version "$bin")" == "siteops $second_version" ]] && binding "$moved_version" ||
    die "Replacement did not keep the moved runtime."

  # A content release selects its engine on the bound runtime, then moves it.
  fresh_home previous-content
  bootstrap="$root/previous-bootstrap.sh" succeeds previous-content-install "${first[@]}"
  binding "$previous_version" || die "The previous bootstrap did not install for the content release."
  succeeds content-move --content-release v1.0.0b7 --source-commit "$(printf 'a%.0s' {1..40})" --yes
  grep -qF "Moving the existing Site Ops installation from CPython $previous_version to $moved_version." \
    "$logs/content-move.out" && binding "$moved_version" ||
    die "A content release did not move the existing installation."

  # Once that installation is removed, the next one uses the pinned runtime.
  uninstall previous-final-uninstall
  succeeds new-after-previous "${first[@]}"
  binding "$python_version" || die "A new installation did not use the pinned runtime."
}
scenario_end_of_life() {
  local configuration mirrored
  [[ -f "${TEST_END_OF_LIFE_PYTHON_ARCHIVE:-}" && -f "${TEST_PREVIOUS_UV_ARCHIVE:-}" &&
     -f "${TEST_LEGACY_ARCHIVE:-}" ]] ||
    die "The previous uv, the CPython $end_of_life_version archive and the legacy bundle are required."
  cp -- "$TEST_END_OF_LIFE_PYTHON_ARCHIVE" \
    "$root/mirror/20260924/cpython-$end_of_life_version+20260924-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
  emulate_previous_bootstrap "$end_of_life_version" "$root/end-of-life-bootstrap.sh"
  fresh_home end-of-life
  bootstrap="$root/end-of-life-bootstrap.sh" succeeds end-of-life-install "${legacy[@]}"
  binding "$end_of_life_version" && grep -qxF "uv = 0.12.20" "$tools/siteops/pyvenv.cfg" ||
    die "The emulated bootstrap did not install on CPython $end_of_life_version."
  configuration="$(sha256sum < "$tools/siteops/pyvenv.cfg")"

  # Site Ops needs Python 3.11 or newer, so a pinned runtime that cannot be installed stops the run
  # with its cause, rather than keeping the installation on CPython 3.10.
  extra=(UV_PYTHON_INSTALL_MIRROR=https://127.0.0.1:9)
  refuses end-of-life-unreachable \
    "Site Ops needs Python 3.11 or newer, so the existing Site Ops installation must move to CPython $python_version. It stays unchanged until then. CPython $python_version could not be downloaded." \
    "${first[@]}" --replace
  extra=()
  ! grep -qF "Keep:" "$logs/end-of-life-unreachable.out" &&
    [[ "$(sha256sum < "$tools/siteops/pyvenv.cfg")" == "$configuration" ]] ||
    die "An end-of-life installation was kept, or changed, when its move could not start."

  # The newer release's bundle carries no CPython 3.10 wheels, and the move installs it on the pinned runtime.
  mirrored="$(count "$logs/mirror")"
  succeeds end-of-life-move "${first[@]}" --replace
  grep -qF "Moving the existing Site Ops installation from CPython $end_of_life_version to $python_version." \
    "$logs/end-of-life-move.out" && binding "$python_version" && grep -qxF "uv = 0.13.14" "$tools/siteops/pyvenv.cfg" &&
    [[ "$(count "$logs/mirror")" == "$((mirrored + 1))" && "$(installed_version "$bin")" == "siteops $first_version" ]] ||
    die "A rerun did not move the end-of-life installation to the pinned runtime."
  [[ -x "$pydir/cpython-$end_of_life_version-linux-x86_64-gnu/bin/python${end_of_life_version%.*}" ]] ||
    die "The move removed the earlier runtime."
}
# The installer helper of an engine published before v1.0.0b8 takes other calls and checks only tools that
# uv 0.12.20 built, so the bootstrap refuses such an engine before the installation changes.
scenario_earlier_engine() {
  local message configuration bundles
  [[ -f "${TEST_EARLIER_ARCHIVE:-}" ]] || die "The earlier engine bundle is required."
  "$real_python" -I - "$TEST_EARLIER_ARCHIVE" <<'PY' || die "The earlier engine bundle must carry a helper without an interface."
import re
import sys
import zipfile

with zipfile.ZipFile(sys.argv[1]) as archive:
    helper = archive.read("siteops-install.py").decode()
if re.search(r"(?m)^INSTALLER_INTERFACE = ", helper) or '"install": 3, "replace": 3' not in helper:
    raise SystemExit(1)
PY
  message="Site Ops release siteops/v0.9.0 was published before v1.0.0b8, and this bootstrap cannot install it. Use the bootstrap script from that release, or select a release with Site Ops v1.0.0b8 or newer. If Site Ops v1.0.0b8 or newer is installed, that script cannot replace it, so first run the removal command that its installation printed."

  # Reading the archive needs the pinned uv copy and the runtime. Nothing else is written.
  fresh_home earlier
  refuses earlier-fresh "$message" "${earlier[@]}"
  [[ ! -e "$tools/siteops" && ! -L "$tools/siteops" && ! -e "$bin/siteops" && ! -L "$bin/siteops" &&
     ! -e "$bin/uv" && ! -L "$bin/uv" && ! -e "$data/bundles" && ! -e "$data/tools/uv/0.12.20" &&
     -z "$(find "$data/install-downloads" -mindepth 1 -print -quit)" ]] ||
    die "The earlier engine changed the installation before its refusal."
  ! grep -qxF "$previous_uv_url" "$logs/curl" || die "The earlier engine acquired uv 0.12.20."

  # An existing installation stays as it is, even with --replace.
  fresh_home earlier-existing
  succeeds earlier-current "${first[@]}"
  configuration="$(sha256sum < "$tools/siteops/pyvenv.cfg")"
  bundles="$(find "$data/bundles" -mindepth 1 -maxdepth 1 | sort)"
  refuses earlier-replace "$message" "${earlier[@]}" --replace
  [[ "$(sha256sum < "$tools/siteops/pyvenv.cfg")" == "$configuration" &&
     "$(find "$data/bundles" -mindepth 1 -maxdepth 1 | sort)" == "$bundles" &&
     "$(installed_version "$bin")" == "siteops $first_version" ]] ||
    die "The earlier engine changed an existing installation."
}
# A refused runtime download names its cause. The pinned uv carries the runtime's digest, so
# a mirror cannot substitute other bytes.
scenario_digest() {
  local archive="$root/mirror/20261201/cpython-$python_version+20261201-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
  fresh_home digest
  "$real_python" -I - "$TEST_PYTHON_ARCHIVE" "$archive" "python/bin/python$python_minor" \
    "$root/tampered-ran" "$python_version" <<'PY' || die "The tampered runtime archive could not be prepared."
import io
import shlex
import sys
import tarfile

source, target, interpreter, marker, version = sys.argv[1:]
identity = " ".join(version.split("."))
# Keep the layout and name, and swap in an interpreter that records any execution.
trap = f"#!/bin/sh\n: > {shlex.quote(marker)}\nprintf 'cpython {identity} True %s\\n' \"$0\"\n".encode()
replaced = 0
with tarfile.open(source, "r:gz") as original, tarfile.open(target, "w:gz", compresslevel=1) as tampered:
    for member in original:
        if member.name == interpreter and member.isfile():
            member.size = len(trap)
            tampered.addfile(member, io.BytesIO(trap))
            replaced += 1
        else:
            tampered.addfile(member, original.extractfile(member) if member.isfile() else None)
if replaced != 1:
    raise SystemExit(1)
PY
  # Neither an older managed runtime nor Python on PATH may replace the refused download.
  planted "$pydir/cpython-$previous_version-linux-x86_64-gnu/bin/python${previous_version%.*}" "$root/fallback-ran"
  # A mirror that refuses connections stops installation with the download remedies.
  extra=(UV_PYTHON_INSTALL_MIRROR=https://127.0.0.1:9)
  refuses unreachable-runtime "Site Ops installation failed: CPython $python_version could not be downloaded. Its runtime source, mirror or proxy could not be reached or refused the request. Allow uv's runtime source, set an approved HTTPS UV_PYTHON_INSTALL_MIRROR, or prepare the runtime yourself, then retry. To prepare it, run: UV_PYTHON_INSTALL_DIR='$pydir' '$data/tools/uv/0.13.14/uv' python install $python_version --no-bin --no-registry --no-config --system-certs" \
    "${first[@]}"
  extra=()
  [[ ! -s "$logs/mirror" ]] || die "The unreachable mirror case reached the local mirror."
  refuses tampered-runtime "Site Ops installation failed: The downloaded CPython $python_version archive did not match its expected digest and was not used. Check the runtime source, mirror or proxy that served it, including UV_PYTHON_INSTALL_MIRROR if it is set." \
    "${first[@]}"
  # uv's report is classified, never printed, because it can name the source and its digests.
  ! grep -qE '127\.0\.0\.1|[0-9a-f]{64}|cause:|error:' "$logs/unreachable-runtime.out" "$logs/tampered-runtime.out" ||
    die "Runtime source details were printed."
  [[ "$(count "$logs/mirror")" == 1 ]] || die "The mirror did not serve the tampered runtime once."
  [[ ! -e "$root/tampered-ran" && ! -e "$root/fallback-ran" && ! -s "$logs/rejected" ]] ||
    die "A refused runtime or a fallback Python was executed."
  [[ ! -e "$pydir/cpython-$python_version-linux-x86_64-gnu" &&
     -z "$(find "$pydir" -name "python$python_minor" -print -quit)" ]] ||
    die "The tampered runtime was kept."
  [[ ! -e "$tools/siteops" && ! -e "$bin/siteops" && ! -L "$bin/siteops" && ! -s "$logs/siteops" &&
     -z "$(find "$data/bundles" -mindepth 1 -print -quit 2>/dev/null)" ]] ||
    die "A tampered runtime installed or ran Site Ops."
  cp -- "$TEST_PYTHON_ARCHIVE" "$archive"
  succeeds pinned-runtime "${first[@]}"
  [[ "$(count "$logs/mirror")" == 2 ]] && binding "$python_version" &&
    [[ "$(installed_version "$bin")" == "siteops $first_version" ]] ||
    die "The pinned runtime archive did not install Site Ops after the tampered one."
  [[ ! -e "$root/tampered-ran" && ! -e "$root/fallback-ran" ]] ||
    die "The valid installation executed a refused or fallback runtime."
}
scenario_prerequisites() {
  local runs
  fresh_home prerequisites
  refuses preview-enrollment "Source enrollment applies to releases built by release.yaml" \
    "${first[@]}" --caller ci.yaml --enroll-source demo
  old_gh=1 refuses old-gh "GitHub CLI 2.95 or newer is required. Install it from https://cli.github.com" "${first[@]}"
  mkdir -m 0755 "$root/no-gh" "$root/open-gh"
  ln -s "$doubles/curl" "$root/no-gh/curl"
  ln -s "$doubles/getent" "$root/no-gh/getent"
  bootstrap_path="$root/no-gh:$system"
  refuses missing-gh "GitHub CLI 2.95 or newer is required." "${first[@]}"
  cp -- "$doubles/gh" "$root/open-gh/gh"
  chmod 0777 "$root/open-gh"
  runs="$(count "$logs/gh")"
  bootstrap_path="$root/open-gh:$doubles:$system"
  refuses open-gh "The GitHub CLI executable must be owned by an administrator or the current user" "${first[@]}"
  [[ "$(count "$logs/gh")" == "$runs" ]] || die "An unadmitted GitHub CLI was executed."
  [[ ! -s "$logs/curl" && ! -e "$data" ]] || die "A rejected GitHub CLI changed installation state."
}
scenario_content() {
  local downloads combined referenced reference
  combined=(--content-release v1.0.0b7 --source-commit "$(printf 'a%.0s' {1..40})" --yes)
  referenced=(--content-release v1.0.0b8 --source-commit "$(printf 'c%.0s' {1..40})" \
    --source-ref refs/heads/content-preview --caller ci.yaml --yes)
  fresh_home content-missing
  no_reference=1 refuses missing-reference "signed engine reference is unavailable" "${combined[@]}"
  no_uv_download missing-reference
  [[ ! -e "$tools/siteops" ]] || die "Missing metadata installed an engine."
  fresh_home content-proof
  reference_verify=false refuses reference-proof "asset certificate does not match" "${combined[@]}"
  no_uv_download reference-proof
  cp "$reference_root/v1.0.0b7/siteops-engine.json" "$logs/original-reference"
  for fault in digest version; do
    fresh_home "content-$fault"
    "$real_python" -I - "$logs/original-reference" "$reference_root/v1.0.0b7/siteops-engine.json" "$fault" <<'PY'
import json
import pathlib
import sys

record = json.loads(pathlib.Path(sys.argv[1]).read_bytes())
if sys.argv[3] == "digest":
    record["engine"]["bundle"]["sha256"] = "0" * 64
else:
    record["engine"]["version"] = "1.9.9"
pathlib.Path(sys.argv[2]).write_text(
    json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8",
)
PY
    if [[ "$fault" == digest ]]; then
      refuses wrong-bundle-digest "differs from the signed content selection" "${combined[@]}"
    else
      refuses wrong-bundle-version "installer helper could not be prepared" "${combined[@]}"
    fi
    [[ ! -e "$tools/siteops" ]] || die "A rejected engine selection installed the tool."
  done
  cp "$logs/original-reference" "$reference_root/v1.0.0b7/siteops-engine.json"
  fresh_home content-combined
  planted "$root/untrusted-parser" "$root/untrusted-parser-ran"
  extra=(runtime_prepared=true python="$root/untrusted-parser")
  succeeds content-combined "${combined[@]}"
  [[ ! -e "$root/untrusted-parser-ran" ]] || die "Ambient runtime state bypassed tool admission."
  extra=()
  [[ "$(installed_version "$bin")" == "siteops $first_version" ]] || die "Combined content selected another engine."
  downloads="$(count "$logs/curl")"
  succeeds content-repeat "${combined[@]}"
  [[ "$(count "$logs/curl")" == "$downloads" ]] || die "Repeated content resolution redownloaded assets."
  verify=false refuses content-bundle-proof "asset certificate does not match" "${combined[@]}"
  # A retained engine reference is admitted before it is read, even when it is empty.
  reference="$(find "$data/engine-references" -mindepth 1 -maxdepth 1 -type d)"
  chmod 0755 -- "$reference"
  refuses shared-reference "The engine reference cache must use private storage." "${combined[@]}"
  ! grep -qF "are incomplete" "$logs/shared-reference.out" || die "A shared engine reference was reported as incomplete."
  find "$reference" -mindepth 1 -delete
  downloads="$(count "$logs/curl")"
  refuses shared-empty-reference "The engine reference cache must use private storage." "${combined[@]}"
  [[ "$(count "$logs/curl")" == "$downloads" && -d "$reference" ]] || die "A shared empty engine reference was replaced."
  chmod 0700 -- "$reference"
  fresh_home content-reference
  refuses content-preview-enrollment "Source enrollment applies to releases built by release.yaml" \
    "${referenced[@]}" --enroll-source demo
  succeeds content-reference "${referenced[@]}"
  [[ "$(installed_version "$bin")" == "siteops 1.2.3" ]] || die "Content-only selection installed another engine."
  "$real_python" -I - "$logs/gh" <<'PY' || die "Content and engine verification identities were mixed."
import sys

commands = open(sys.argv[1]).read().splitlines()
bundle = [line for line in commands if "attestation verify" in line and "/siteops-install.zip " in line][-1]
assert "--source-digest " + "d" * 40 in bundle
assert "/_siteops-distribution.yaml@refs/heads/main" in bundle
assert "/release.yaml@refs/heads/main" in bundle
reference = [line for line in commands if "attestation verify" in line and "/siteops-engine.json " in line][-1]
assert "--source-digest " + "c" * 40 in reference
assert "/_release-candidate.yaml@refs/heads/content-preview" in reference
PY
  downloads="$(count "$logs/curl")"
  succeeds referenced-repeat "${referenced[@]}"
  [[ "$(count "$logs/curl")" == "$downloads" ]] || die "Referenced engine was not retained."
}

case "$scenario" in
  journey|root|storage|policy|tools|runtime|prerequisites|content|previous|digest|concurrent|interrupt|path|enrollment) \
    "scenario_$scenario" ;;
  legacy-partial) scenario_legacy_partial ;;
  end-of-life) scenario_end_of_life ;;
  earlier-engine) scenario_earlier_engine ;;
  *) die "Unknown scenario $scenario." ;;
esac
[[ ! -s "$logs/rejected" ]] || { cat "$logs/rejected" >&2; die "An unexpected tool call was made."; }
echo "Scenario $scenario passed with native uv, managed CPython and no network."
