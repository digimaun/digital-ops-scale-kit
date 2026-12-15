#!/usr/bin/env bash
# Sourcing would change the caller's shell options and umask, and a failure would end that shell.
# Only a sourced script can return outside a function, whatever name the caller gave $0.
if (return 0 2>/dev/null); then
  printf 'Run siteops-bootstrap.sh with bash, not source.\n' >&2
  return 1
fi
set -euo pipefail
umask 077
# An interrupt ends the run once the running command returns, also when that command handles the
# signal itself and exits normally. The EXIT trap then removes this run's staging.
trap 'exit 130' INT

fail() { printf 'Site Ops installation failed: %s\n' "$1" >&2; exit 1; }
stage() { printf 'Site Ops installation: %s\n' "$1"; }
# Sets the variable that $1 names to a new temporary entry from mktemp with the other arguments.
# mktemp creates the entry before it prints the name, so it runs with interrupts ignored, and an
# interrupt meanwhile ends the run once the variable that cleanup reads holds the name.
allocate() {
  local target="$1" created status=0
  shift
  allocation_interrupted=false
  trap 'allocation_interrupted=true' INT
  created="$(trap '' INT; exec mktemp "$@")" && printf -v "$target" '%s' "$created" || status=$?
  trap 'exit 130' INT
  ! $allocation_interrupted || exit 130
  return "$status"
}
command -v bash >/dev/null || fail "Bash is required."
# Through sudo, the installation would belong to root and run with this user's settings.
# A root shell without sudo, as in a container, installs for root as usual.
if ((EUID == 0)) && [[ -n "${SUDO_USER:-}" ]]; then
  fail "Run the installer as your own user, without sudo."
fi

extract_installer_helper() {
  "$python" -I -S -B -X "pycache_prefix=$staging/pycache" - "$archive" "$staging" "${engine_version:-}" <<'PY'
import json
import pathlib
import stat
import sys
import zipfile

try:
    with zipfile.ZipFile(sys.argv[1]) as archive:
        if sys.argv[3]:
            metadata = [item for item in archive.infolist() if item.filename.casefold() == "bundle.json"]
            if (len(metadata) != 1 or metadata[0].filename != "bundle.json"
                    or not 0 < metadata[0].file_size <= 1048576):
                raise ValueError()
            with archive.open(metadata[0]) as stream:
                manifest = json.loads(stream.read(1048577))
            if manifest.get("package", {}).get("version") != sys.argv[3]:
                raise ValueError()
        entries = [item for item in archive.infolist()
                   if item.filename.casefold() == "siteops-install.py"]
        if (len(entries) != 1 or entries[0].filename != "siteops-install.py"
                or not 0 < entries[0].file_size <= 1048576
                or stat.S_IFMT(entries[0].external_attr >> 16) not in {0, stat.S_IFREG}):
            raise ValueError()
        with archive.open(entries[0]) as stream:
            content = stream.read(1048577)
        if len(content) != entries[0].file_size:
            raise ValueError()
    helper = pathlib.Path(sys.argv[2]) / "siteops-install.py"
    with helper.open("xb") as output:
        output.write(content)
    print(helper)
except (OSError, ValueError, TypeError, AttributeError, zipfile.BadZipFile):
    sys.exit("The authenticated release has no valid installer helper.")
PY
}
# Python reads no bytecode beside the helper's sources, and the helper's refusal goes to helper_failure.
# Only the install and replace calls run with descriptor 9 open, so only they name it, and the helper
# passes the installation lock to its uv. Other calls name no descriptor, whatever the caller exported.
check_payload() {
  local -a lock=(env -u SITEOPS_INSTALL_LOCK_FD)
  [[ "$1" != install && "$1" != replace ]] || lock=(env SITEOPS_INSTALL_LOCK_FD=9)
  "${lock[@]}" "$python" -I -S -B -X "pycache_prefix=$staging/pycache" "$installer_helper" "$@" \
    2> "$staging/helper-error"
}
# The helper's own refusal on one line, at most 1 KiB of it without control characters.
helper_failure() {
  local text=""
  { text="$(head -c 1024 -- "$staging/helper-error" 2>/dev/null)"; } 2>/dev/null || text=""
  text="${text//[[:cntrl:]]/ }"
  while [[ "$text" == *"  "* ]]; do text="${text//  / }"; done
  text="${text#"${text%%[! ]*}"}"
  text="${text%"${text##*[! ]}"}"
  printf '%s\n' "${text:-The bundle or installed payload failed validation.}"
}
# Each value in single quotes, so the printed command runs as shown.
quoted() {
  local quote="'" escaped="'\\''"
  printf "'%s'" "${1//$quote/$escaped}"
}
# The command that removes this installation, with the uv this run admitted and the uv storage
# settings it honored.
removal_command() {
  local name prefix=""
  for name in UV_TOOL_DIR UV_TOOL_BIN_DIR; do
    [[ -z "${!name:-}" ]] || prefix+="$name=$(quoted "${!name}") "
  done
  printf '%s%s tool uninstall siteops\n' "$prefix" "$(quoted "$uv")"
}
# When the caller's PATH lacks the command directory, the commands that add it, as the Windows bootstrap
# prints them: one for this shell, and the admitted uv's, with the command directory it honored, for new
# shells. Shell profiles change only when the user runs that one.
path_steps() {
  local entry entries prefix=""
  # A directory that contains : cannot be one PATH entry, so siteops runs by its full path. That advice is a line of
  # its own, so it begins with fixed words, as on Windows, and no printed directory can make another line look like it.
  if [[ "$bin" == *:* ]]; then
    stage "The command directory contains :, which separates PATH entries."
    stage "To run siteops, use its full path, for example: $(quoted "$bin/siteops") --version"
    return 0
  fi
  # A maintenance uv that this run refused to run would become the uv that shells with the directory run.
  if [[ -n "${refused_uv:-}" ]]; then
    stage "Adding the command directory to PATH would make $bin/uv, which this installation did not run, the uv in that shell. Inspect or remove that file before you add the directory."
    stage "To run siteops, use its full path, for example: $(quoted "$bin/siteops") --version"
    return 0
  fi
  IFS=: read -r -a entries <<< "$user_path"
  for entry in "${entries[@]}"; do
    [[ "$entry" != "$bin" ]] || return 0
  done
  [[ -z "${UV_TOOL_BIN_DIR:-}" ]] || prefix="UV_TOOL_BIN_DIR=$(quoted "$UV_TOOL_BIN_DIR") "
  stage "To use siteops in this shell, run: export PATH=$(quoted "$bin"):\"\$PATH\""
  stage "For new shells, add the directory to your PATH, for example with: $prefix$(quoted "$uv") tool update-shell"
}
incomplete_tool() {
  fail "The Site Ops tool in $tools/siteops is incomplete. Close every running siteops command, run $(removal_command), then run this command again."
}
# Every other refusal of an existing tool names it and the exact command that removes it.
tool_review() {
  fail "The Site Ops tool in $tools/siteops $1. Review it, then run $(removal_command) and run this command again."
}
unrecognized_tool() {
  fail "The Site Ops tool in $tools/siteops was built by a uv release that this installer does not recognize. Run $(removal_command), then run this command again."
}
# The installer helper of an engine published before v1.0.0b8 takes other calls and checks only tools that
# uv 0.12.20 built, so this bootstrap refuses such an engine before the installation changes.
earlier_engine() {
  fail "Site Ops release $engine_release was published before v1.0.0b8, and this bootstrap cannot install it. Use the bootstrap script from that release, or select a release with Site Ops v1.0.0b8 or newer. If Site Ops v1.0.0b8 or newer is installed, that script cannot replace it, so first run the removal command that its installation printed."
}
# A helper declares the newest call interface that it takes, and takes every earlier one. A helper
# without the declaration is from an engine published before v1.0.0b8.
read_helper_interface() {
  local line
  helper_interface=1
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "${line%$'\r'}" =~ ^INSTALLER_INTERFACE\ =\ ([0-9]{1,3})$ ]]; then
      (( 10#${BASH_REMATCH[1]} < 2 )) || helper_interface=2
      return 0
    fi
  done < "$installer_helper"
}

# A user private group (pam_umask with USERGROUPS_ENAB) holds only this user,
# so its write access adds no other writer. Debian's OpenSSH and zsh's
# compaudit accept it under the same conditions. Any lookup failure refuses it.
detect_private_group() {
  local gid user group name members accounts account primary
  private_gid=""
  gid="$(id -g)" && user="$(getent passwd "$uid")" && group="$(getent group "$gid")" &&
    accounts="$(getent passwd)" || return 0
  IFS=: read -r name _ _ members <<< "$group"
  [[ "$name" == "${user%%:*}" && ( -z "$members" || "$members" == "$name" ) ]] || return 0
  while IFS=: read -r account _ _ primary _; do
    [[ "$primary" != "$gid" || "$account" == "$name" ]] || return 0
  done <<< "$accounts"
  private_gid="$gid"
}
# Only root or this user may own a trusted entry. Other write is never
# accepted, and group write only from this user's private group.
writers_trusted() {
  local mode=$((8#$3))
  [[ "$1" == "$uid" || "$1" == 0 ]] && (( (mode & 8#002) == 0 )) && {
    (( (mode & 8#020) == 0 )) || [[ "$1" == "$uid" && -n "$private_gid" && "$2" == "$private_gid" ]]
  }
}
# An existing directory on a trusted path has trusted writers, or a sticky
# bit protects this user's child from them.
trusted_parent() {
  local owner group mode
  [[ -d "$1" && ! -L "$1" ]] || return 1
  read -r owner group mode < <(stat -c '%u %g %a' -- "$1") || return 1
  writers_trusted "$owner" "$group" "$mode" ||
    { [[ "$owner" == "$uid" || "$owner" == 0 ]] && (( 8#$mode & 8#1000 )); }
}
# Walk an absolute path from the root without following links. Missing
# directories are created privately unless the caller requires an existing
# path. A check creates nothing and accepts a missing directory whose
# admitted parent is writable. Private Site Ops data must be owned by this
# user and closed to others. Native uv storage only excludes other writers.
# Sets admitted to the lexically normalized path.
admit_directory() {
  local path="$1" kind="$2" create="${3:-create}" current="" part owner group mode
  local -a parts
  admitted=""
  [[ "$path" == /?* && "$path" != *//* && ! "$path" =~ [[:cntrl:]] ]] || return 1
  IFS=/ read -r -a parts <<< "${path#/}"
  trusted_parent / || return 1
  for part in "${parts[@]}"; do
    case "$part" in
      .) return 1 ;;
      ..) [[ -n "$current" ]] || return 1; current="${current%/*}"; continue ;;
    esac
    current="$current/$part"
    if [[ ! -e "$current" && ! -L "$current" ]]; then
      if [[ "$create" == check ]]; then
        [[ -w "${current%/*}/" ]]
        return
      fi
      [[ "$create" == create ]] || return 1
      mkdir -m 0700 -- "$current" 2>/dev/null || true
    fi
    trusted_parent "$current" || return 1
  done
  [[ -n "$current" ]] || return 1
  read -r owner group mode < <(stat -c '%u %g %a' -- "$current") || return 1
  if [[ "$kind" == private ]]; then
    [[ "$owner" == "$uid" ]] && (( (8#$mode & 8#077) == 0 )) || return 1
  else
    writers_trusted "$owner" "$group" "$mode" || return 1
  fi
  admitted="$current"
}
# A selected file is a regular file with trusted writers inside admitted
# existing directories.
admit_file() {
  local name="${1##*/}" file owner group mode
  [[ "$1" == /*/* || "$1" == /?* ]] && [[ -n "$name" && "$name" != . && "$name" != .. ]] ||
    return 1
  admit_directory "${1%/*}" "${2:-shared}" existing || return 1
  file="$admitted/$name"
  admitted=""
  [[ -f "$file" && ! -L "$file" ]] || return 1
  read -r owner group mode < <(stat -c '%u %g %a' -- "$file") || return 1
  writers_trusted "$owner" "$group" "$mode" || return 1
  admitted="$file"
}
# Keep only the PATH entries whose canonical directory has trusted writers, so no base tool, and
# nothing that find or env starts by name, comes from a directory another user can change.
trust_path() {
  local entry directory
  local -a entries
  trusted_path=()
  IFS=: read -r -a entries <<< "$1"
  for entry in "${entries[@]}"; do
    [[ "$entry" == /* ]] && directory="$(readlink -e -- "$entry")" && [[ "$directory" != *:* ]] &&
      admit_directory "$directory" shared existing || continue
    trusted_path+=("$admitted")
  done
}
# Each named base tool, or every one, is the first one the trusted PATH selects, and the file its link
# resolves to is admitted. A multicall program runs by the name it is called with, so the link runs.
# tar starts gzip by name for the uv archive, so gzip is admitted as well.
admit_base_tools() {
  local tool directory link target found
  local -a selected=("$@")
  ((${#selected[@]})) || selected=(cat chmod curl cut env find flock getconf getent gzip head id ln mkdir mktemp
    mv readlink rm sha256sum stat tar timeout uname wc)
  for tool in "${selected[@]}"; do
    link=""
    for directory in "${trusted_path[@]}"; do
      if [[ -f "$directory/$tool" && -x "$directory/$tool" ]]; then link="$directory/$tool"; break; fi
    done
    if [[ -z "$link" ]]; then
      # A copy that only the caller's own PATH finds comes from a relative entry, which names another directory
      # in each working directory, or from a directory that other users can change.
      if found="$(user_command "$tool")"; then
        [[ "$found" == /* ]] ||
          fail "The base system tool $tool is required. The one at $found does not run, because its PATH entry is not an absolute directory. Add the absolute directory that holds it to PATH, or install $tool from your distribution, then run this command again."
        fail "The base system tool $tool is required. The one at $found does not run, because other users can change its PATH directory. Install $tool from your distribution, then run this command again."
      fi
      fail "The base system tool $tool is required. Install $tool from your distribution, then run this command again."
    fi
    target="$(readlink -e -- "$link")" && admit_file "$target" ||
      fail "The base system tool $tool at ${target:-$link} must be owned by an administrator or the current user and protected from other users."
  done
}
# The program the user's own PATH selects for a name, as the shell would find it. gh, uv and az are
# found there, and their own admission decides whether they run.
user_command() {
  local entry
  local -a entries
  IFS=: read -r -a entries <<< "$user_path"
  for entry in "${entries[@]}"; do
    [[ -n "$entry" ]] || entry=.
    if [[ -f "$entry/$1" && -x "$entry/$1" ]]; then printf '%s\n' "$entry/$1"; return 0; fi
  done
  return 1
}
# A directory that cannot be listed is never taken for an empty one.
empty_directory() {
  local entries
  [[ -d "$1" && ! -L "$1" ]] || return 1
  entries="$(find "$1" -mindepth 1 -maxdepth 1 -printf x 2>/dev/null)" ||
    fail "Retained files in $1 cannot be read. Inspect that directory before repair."
  [[ -z "$entries" ]]
}
# Admit a retained directory that is already there, even an empty one, before anything reads it, failing with
# the second argument. Succeeds when it holds anything.
retained_directory() {
  if [[ -e "$1" || -L "$1" ]]; then
    admit_directory "$1" private existing || fail "$2"
  fi
  [[ -e "$1" ]] && ! empty_directory "$1"
}
retained_incomplete() {
  fail "Retained files in $1 are incomplete, which an interrupted earlier installation can leave. Remove that directory, then run this command again."
}
# Retained files are assembled in staging and published with one rename, so an interrupted run never
# leaves a partial cache. A directory that is already there is never replaced.
publish_retained() {
  local target="$1" assembly
  shift
  assembly="$(mktemp -d "$staging/retain.XXXXXXXXXX")" && mv -- "$@" "$assembly/" &&
    mv -T -- "$assembly" "$target"
}
pinned_uv() {
  [[ "$(stat -c %s -- "$1")" == 39917176 &&
     "$(sha256sum < "$1" | cut -d ' ' -f 1)" == aa35db9db8270dfef02f15dd2d48fe54cfae0330e0ce96c1b20176fb8fcf5ad0 ]]
}
run_uv() {
  env "${uv_unset[@]}" UV_CACHE_DIR="$staging/uv-cache" \
    timeout --kill-after=5 600 "$uv" "$@" --no-config --no-progress --system-certs
}
# Admit one of uv's standard locations. These uv commands only compute paths.
uv_directory() {
  local value
  value="$(run_uv "$@" 2>/dev/null | head -c 4097)" || return 1
  (( ${#value} <= 4096 )) && admit_directory "$value" shared
}
select_uv() {
  local target tooling cached
  path_uv="$(user_command uv || true)"
  if [[ -n "$path_uv" ]]; then
    # Run the admitted target, never the link that selected it.
    if [[ "$path_uv" == /* ]] && target="$(readlink -e -- "$path_uv")" &&
       admit_file "$target" && pinned_uv "$admitted"; then
      uv="$admitted"
      stage "Keep: the selected qualified uv installation."
      return
    fi
    stage "Keep: the other uv installation unchanged. Site Ops installs with the pinned uv 0.13.14 copy, and no action is needed."
  fi
  admit_directory "$data/tools/uv" private ||
    fail "The pinned uv copy must use private storage. Inspect it before repair."
  tooling="$admitted/0.13.14"
  cached="$tooling/uv"
  if retained_directory "$tooling" "The pinned uv copy must use private storage. Inspect it before repair."; then
    # Only an interrupted earlier run leaves the copy's directory without its one file. Other bytes need
    # inspection rather than removal.
    [[ ( -e "$cached" || -L "$cached" ) && "$(find "$tooling" -mindepth 1 -maxdepth 1 -printf x | wc -c)" == 1 ]] ||
      retained_incomplete "$tooling"
    admit_file "$cached" private && pinned_uv "$cached" ||
      fail "The retained native uv copy differs from the selected release. Inspect it before repair."
  else
    stage "Downloading uv 0.13.14 for the pinned uv copy."
    curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
      --tlsv1.2 --max-redirs 3 --max-time 180 --max-filesize 17687260 -o "$staging/uv.tar.gz" \
      https://github.com/astral-sh/uv/releases/download/0.13.14/uv-x86_64-unknown-linux-gnu.tar.gz ||
      fail "The native uv archive could not be downloaded."
    [[ "$(stat -c %s -- "$staging/uv.tar.gz")" == 17687260 &&
       "$(sha256sum < "$staging/uv.tar.gz" | cut -d ' ' -f 1)" == 7102a7a85acbd33cd847451ead0b1e955ce28029e17ddb6bcc2bbc35f8fa2595 ]] ||
      fail "The native uv archive differs from the selected release."
    mkdir -m 0700 -- "$staging/uv-tooling" &&
      tar -xzOf "$staging/uv.tar.gz" uv-x86_64-unknown-linux-gnu/uv > "$staging/uv-tooling/uv" 2>/dev/null &&
      pinned_uv "$staging/uv-tooling/uv" || fail "The native uv executable differs from the selected release."
    chmod 0700 -- "$staging/uv-tooling/uv" && mv -T -- "$staging/uv-tooling" "$tooling" &&
      admit_file "$cached" private && pinned_uv "$cached" ||
      fail "The pinned uv copy could not be retained."
  fi
  uv="$cached"
}
# Make the pinned copy available for ordinary maintenance when no uv exists. Anything already at the
# maintenance location stays as it is and never runs.
expose_uv() {
  local maintenance="$bin/uv"
  [[ -z "$path_uv" ]] || return 0
  if [[ -e "$maintenance" || -L "$maintenance" ]]; then
    # Either way the installation uses the pinned uv copy, so neither notice asks for anything.
    if ! admit_file "$maintenance"; then
      # Shells would run it from the command directory on PATH, so path_steps offers no PATH change.
      refused_uv=1
      stage "Maintenance uv: $maintenance stays unchanged, and this installation never runs it, because it is not a plain file that only you or administrators can change."
    elif ! pinned_uv "$maintenance"; then
      stage "Maintenance uv: $maintenance is not uv 0.13.14 and stays unchanged. No action is needed."
    fi
    return 0
  fi
  # A complete copy appears under its name with one link, which never replaces an existing file.
  allocate maintenance_temp "$bin/.siteops-uv.XXXXXXXXXX" && cat -- "$uv" > "$maintenance_temp" &&
    chmod 0755 -- "$maintenance_temp" && ln -- "$maintenance_temp" "$maintenance" &&
    rm -f -- "$maintenance_temp" && maintenance_temp="" &&
    admit_file "$maintenance" && pinned_uv "$maintenance" ||
    fail "The maintenance uv could not be added."
  stage "Maintenance uv: $maintenance."
}
# Admit a whole concrete runtime tree before any of its files execute.
admit_runtime_tree() {
  local concrete="$1" minor="$2" unsafe link target group_write=(-perm /020)
  admit_directory "$concrete" shared existing ||
    fail "The uv-managed Python must use trusted, non-symlinked directories."
  [[ -f "$concrete/bin/python$minor" && ! -L "$concrete/bin/python$minor" ]] ||
    fail "The uv-managed Python installation is incomplete. Inspect it before repair."
  [[ -z "$private_gid" ]] || group_write+=(\( ! -uid "$uid" -o ! -gid "$private_gid" \))
  unsafe="$(find "$concrete" \( ! -uid "$uid" ! -uid 0 -o ! -type l \
    \( -perm /002 -o "${group_write[@]}" \) \) -print -quit 2>/dev/null)" && [[ -z "$unsafe" ]] ||
    fail "The uv-managed Python has files other users can change. Inspect it before repair."
  while IFS= read -r -d '' link; do
    target="$(readlink -e -- "$link")" && [[ "$target" == "$concrete"/* ]] ||
      fail "The uv-managed Python links outside its concrete installation."
  done < <(find "$concrete" -type l -print0)
}
# Admit the whole Site Ops tool before the helper reads it or any of its files run. Its links stay
# inside it or lead into the admitted runtime that $1 names.
admit_tool_tree() {
  local tool="$tools/siteops" runtime="$1" unsafe link target group_write=(-perm /020)
  admit_directory "$tool" shared existing ||
    fail "The Site Ops tool must use trusted, non-symlinked directories. Inspect it before repair."
  [[ -z "$private_gid" ]] || group_write+=(\( ! -uid "$uid" -o ! -gid "$private_gid" \))
  unsafe="$(find "$tool" \( ! -uid "$uid" ! -uid 0 -o ! -type l \
    \( -perm /002 -o "${group_write[@]}" \) \) -print -quit 2>/dev/null)" && [[ -z "$unsafe" ]] ||
    fail "The Site Ops tool has files other users can change. Inspect it before repair."
  while IFS= read -r -d '' link; do
    target="$(readlink -e -- "$link")" && [[ "$target" == "$tool"/* || "$target" == "$runtime"/* ]] ||
      fail "The Site Ops tool links outside itself and its runtime. Inspect it before repair."
  done < <(find "$tool" -type l -print0)
}
runtime_patch() {
  # The newest supported patch release of each CPython minor version that a rerun moves to.
  case "$1" in
    # Site Ops needs Python 3.11 or newer, so 3.10 moves to the pinned runtime.
    3.10) printf '3.14.10\n' ;;
    3.11) printf '3.11.18\n' ;;
    3.12) printf '3.12.16\n' ;;
    3.13) printf '3.13.18\n' ;;
    3.14) printf '3.14.10\n' ;;
    3.15) printf '3.15.2\n' ;;
    *) return 1 ;;
  esac
}
# Runs uv python install and keeps at most 64 KiB of its report for runtime_failure.
install_runtime() {
  run_uv python install "$1" --no-bin --no-registry 2>&1 > /dev/null |
    { head -c 65536 > "$staging/python-install"; cat > /dev/null; }
}
# The command that provisions a runtime as run_uv does, with the uv this run admitted, the runtime directory it
# honored, no uv configuration and the system certificates. Another uv on PATH, such as the uv 0.12.20 that
# v1.0.0b7 placed, may not know the runtime. A mirror stays in the caller's own environment.
runtime_command() {
  local prefix=""
  [[ -z "${UV_PYTHON_INSTALL_DIR:-}" ]] || prefix="UV_PYTHON_INSTALL_DIR=$(quoted "$UV_PYTHON_INSTALL_DIR") "
  printf '%s%s python install %s --no-bin --no-registry --no-config --system-certs\n' "$prefix" "$(quoted "$uv")" "$1"
}
# uv's report can name the runtime source, so it only selects one of these messages.
runtime_failure() {
  local version="$1" line download=false
  local remedy="Allow uv's runtime source, set an approved HTTPS UV_PYTHON_INSTALL_MIRROR, or prepare the runtime yourself, then retry. To prepare it, run: $(runtime_command "$version")"
  if [[ -f "$staging/python-install" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      case "$line" in
        *"Hash mismatch for \`cpython-$version-linux-x86_64-gnu\`"*)
          printf '%s\n' "The downloaded CPython $version archive did not match its expected digest and was not used. Check the runtime source, mirror or proxy that served it, including UV_PYTHON_INSTALL_MIRROR if it is set."
          return 0 ;;
        *"Failed to download "*) download=true ;;
      esac
    done < "$staging/python-install"
  fi
  if $download; then
    printf '%s\n' "CPython $version could not be downloaded. Its runtime source, mirror or proxy could not be reached or refused the request. $remedy"
  else
    printf '%s\n' "CPython $version could not be provisioned through uv. $remedy"
  fi
}
provision_runtime() {
  install_runtime "$1" || fail "$(runtime_failure "$1")"
}
# Admit a concrete runtime, then run its interpreter once to check its identity.
admit_runtime() {
  local version="$1" minor="${1%.*}" identity
  admit_runtime_tree "$pydir/cpython-$version-linux-x86_64-gnu" "$minor"
  admitted_python="$pydir/cpython-$version-linux-x86_64-gnu/bin/python$minor"
  identity="$("$admitted_python" -I -S -B -c 'import sys; print(sys.implementation.name, *sys.version_info[:3], sys.maxsize > 2**32, sys._base_executable)' 2>/dev/null)" ||
    identity=""
  [[ "$identity" == "cpython ${version//./ } True $admitted_python" ]] ||
    fail "The selected concrete uv-managed Python differs from the installed runtime."
}
# Select a concrete key without uv discovery, which runs every listed interpreter.
# An existing Site Ops tool starts from its bound runtime, admitted before it runs. A new
# installation uses the pinned runtime, and uv provisions it when it is absent.
select_runtime() {
  local line
  local pinned=3.14.10
  local key='^cpython-(3\.(1[0-5])\.(0|[1-9][0-9]{0,2}))-linux-x86_64-gnu$'
  bound_version=""
  bound_home=""
  if [[ -e "$tools/siteops" || -L "$tools/siteops" ]]; then
    # A rebuild that did not finish can leave the tool without its configuration or interpreter.
    [[ -e "$tools/siteops/pyvenv.cfg" || -L "$tools/siteops/pyvenv.cfg" ]] || incomplete_tool
    admit_file "$tools/siteops/pyvenv.cfg" && (( $(stat -c %s -- "$admitted") <= 65536 )) ||
      tool_review "has a runtime configuration that this installer cannot read safely"
    while IFS= read -r line || [[ -n "$line" ]]; do
      case "$line" in
        "version_info = "*) bound_version="${line#version_info = }" ;;
        "home = "*) bound_home="${line#home = }" ;;
      esac
    done < "$tools/siteops/pyvenv.cfg"
    [[ "cpython-$bound_version-linux-x86_64-gnu" =~ $key &&
       "$bound_home" == "$pydir/cpython-$bound_version-linux-x86_64-gnu/bin" &&
       -e "$pydir/cpython-$bound_version-linux-x86_64-gnu" ]] ||
      tool_review "uses a runtime that is not an available uv-managed Python"
    [[ -e "$tools/siteops/bin/python" || -L "$tools/siteops/bin/python" ]] || incomplete_tool
    admit_bound_runtime
    admit_runtime "$bound_version"
    admit_tool_tree "$pydir/cpython-$bound_version-linux-x86_64-gnu"
    python="$admitted_python"
    return 0
  fi
  if [[ ! -e "$pydir/cpython-$pinned-linux-x86_64-gnu" && ! -L "$pydir/cpython-$pinned-linux-x86_64-gnu" ]]; then
    stage "Provisioning uv-managed CPython $pinned without command aliases."
    provision_runtime "$pinned"
  fi
  admit_runtime "$pinned"
  python="$admitted_python"
}
# uv runs the tool's own interpreter before it rebuilds the tool, so it must be the bound runtime.
admit_bound_runtime() {
  local bound=""
  bound="$(readlink -e -- "$tools/siteops/bin/python")" || bound=""
  [[ -n "$bound" && "$bound" == "$pydir/cpython-$bound_version-linux-x86_64-gnu/bin/python${bound_version%.*}" ]] ||
    tool_review "uses an unsafe runtime"
}
# Move an existing installation to the newest supported patch release of its minor version, upward
# only, after the helper confirms the selection on the bound runtime. A failed provision keeps it.
select_move() {
  local target status=0 minor bound_minor
  earlier=-
  [[ -n "$bound_version" ]] && target="$(runtime_patch "${bound_version%.*}")" || return 0
  minor="${target#3.}" bound_minor="${bound_version#3.}"
  minor="${minor%%.*}" bound_minor="${bound_minor%%.*}"
  (( 10#$minor > 10#$bound_minor ||
     10#$minor == 10#$bound_minor && 10#${target##*.} > 10#${bound_version##*.} )) || return 0
  # A tool without its own command, or without the command that uv exposes for it, is incomplete, so no
  # runtime is downloaded for it.
  [[ -f "$tools/siteops/bin/siteops" && ( -e "$bin/siteops" || -L "$bin/siteops" ) ]] || incomplete_tool
  check_payload selection "$archive" "$bundle" "$repository" "$engine_commit" "$engine_ref" "$tools" \
    > /dev/null || status=$?
  case "$status" in
    0) ;;
    2) $replace || fail "Another Site Ops selection is installed. Use --replace after review." ;;
    4) tool_review "has Python startup files that its uv release does not write" ;;
    5) incomplete_tool ;;
    6) retained_incomplete "$bundle" ;;
    7) unrecognized_tool ;;
    *) fail "$(helper_failure)" ;;
  esac
  if [[ -e "$bin/siteops" || -L "$bin/siteops" ]] &&
     ! [[ -L "$bin/siteops" && "$(readlink -- "$bin/siteops")" == "$tools/siteops/bin/siteops" ]]; then
    fail "The exposed command belongs to another installation. Remove it with its original manager."
  fi
  if [[ ! -e "$pydir/cpython-$target-linux-x86_64-gnu" && ! -L "$pydir/cpython-$target-linux-x86_64-gnu" ]]; then
    stage "Provisioning uv-managed CPython $target without command aliases."
    if ! install_runtime "$target"; then
      [[ "${bound_version%.*}" != 3.10 ]] || fail "Site Ops needs Python 3.11 or newer, so the existing Site Ops installation must move to CPython $target. It stays unchanged until then. $(runtime_failure "$target")"
      stage "Keep: CPython $bound_version for the existing Site Ops installation."
      stage "$(runtime_failure "$target")"
      return 0
    fi
  fi
  admit_runtime "$target"
  stage "Moving the existing Site Ops installation from CPython $bound_version to $target."
  python="$admitted_python"
  earlier="$bound_home"
}

verify_release_asset() {
  local subject="$1" expected_commit="$2" expected_ref="$3" expected_caller="$4" workflow="$5"
  local signer builder query verified
  signer="https://github.com/$repository/.github/workflows/$workflow@$expected_ref"
  builder="https://github.com/$repository/.github/workflows/$expected_caller@$expected_ref"
  query="length > 0 and all(.[]; .verificationResult.mediaType == \"application/vnd.dev.sigstore.verificationresult+json;version=0.1\" and (.verificationResult.signature.certificate | .subjectAlternativeName == \"$signer\" and .issuer == \"https://token.actions.githubusercontent.com\" and .sourceRepositoryURI == \"https://github.com/$repository\" and .sourceRepositoryDigest == \"$expected_commit\" and .sourceRepositoryRef == \"$expected_ref\" and .buildSignerDigest == \"$expected_commit\" and .buildConfigURI == \"$builder\" and .buildConfigDigest == \"$expected_commit\" and .runnerEnvironment == \"self-hosted\"))"
  verified="$(timeout --kill-after=5 120 "$gh" attestation verify "$subject" \
    --bundle "$subject.attestation.jsonl" --repo "$repository" \
    --cert-identity "$signer" --source-ref "$expected_ref" --source-digest "$expected_commit" \
    --signer-digest "$expected_commit" --cert-oidc-issuer https://token.actions.githubusercontent.com \
    --predicate-type https://slsa.dev/provenance/v1 --hostname github.com \
    --digest-alg sha256 --format json --jq "$query" 2>/dev/null)" ||
    fail "The selected asset's provenance could not be verified."
  [[ "$verified" == true ]] || fail "The asset certificate does not match the selected release."
}
discover_source_commit() {
  local subject="$1" workflow="$2" signer builder template verified line digest="" candidate
  local media san issuer repo revision ref signer_revision config config_revision runner extra
  signer="https://github.com/$repository/.github/workflows/$workflow@$source_ref"
  builder="https://github.com/$repository/.github/workflows/$caller@$source_ref"
  # Quoted fields cannot introduce tabs or records into this closed observation format.
  template='{{range .}}{{printf "%q" .verificationResult.mediaType}}{{"\t"}}{{with .verificationResult.signature.certificate}}{{printf "%q\t%q\t%q\t%q\t%q\t%q\t%q\t%q\t%q" .subjectAlternativeName .issuer .sourceRepositoryURI .sourceRepositoryDigest .sourceRepositoryRef .buildSignerDigest .buildConfigURI .buildConfigDigest .runnerEnvironment}}{{end}}{{"\n"}}{{end}}'
  verified="$(timeout --kill-after=5 120 "$gh" attestation verify "$subject" \
    --bundle "$subject.attestation.jsonl" --repo "$repository" \
    --cert-identity "$signer" --source-ref "$source_ref" \
    --cert-oidc-issuer https://token.actions.githubusercontent.com \
    --predicate-type https://slsa.dev/provenance/v1 --hostname github.com \
    --digest-alg sha256 --format json --template "$template" 2>/dev/null | head -c 8388609)" ||
    fail "The source discovery provenance could not be verified."
  [[ -n "$verified" && ${#verified} -le 8388608 ]] ||
    fail "The source commit could not be discovered from verified evidence."
  local count=0
  while IFS= read -r line; do
    ((count += 1))
    IFS=$'\t' read -r media san issuer repo revision ref signer_revision config config_revision runner extra <<< "$line"
    [[ $count -le 128 && -z "$extra" &&
       "$media" == '"application/vnd.dev.sigstore.verificationresult+json;version=0.1"' &&
       "$san" == "\"$signer\"" && "$issuer" == '"https://token.actions.githubusercontent.com"' &&
       "$repo" == "\"https://github.com/$repository\"" && "$ref" == "\"$source_ref\"" &&
       "$config" == "\"$builder\"" && "$runner" == '"self-hosted"' &&
       "$revision" =~ ^\"([0-9a-f]{40})\"$ ]] ||
      fail "The source commit could not be discovered from verified evidence."
    candidate="${BASH_REMATCH[1]}"
    [[ "$signer_revision" == "\"$candidate\"" && "$config_revision" == "\"$candidate\"" &&
       ( -z "$digest" || "$digest" == "$candidate" ) ]] ||
      fail "The source commit could not be discovered from verified evidence."
    digest="$candidate"
  done <<< "$verified"
  printf '%s\n' "$digest"
}
select_local_discovery_assets() {
  local self="${BASH_SOURCE[1]:-}" directory asset
  discovery_assets=""
  [[ -n "$self" ]] || return 0
  self="${self#./}"
  [[ "$self" == /* ]] || self="$PWD/$self"
  directory="${self%/*}"
  [[ -e "$directory/$discovery_subject" || -L "$directory/$discovery_subject" ||
     -e "$directory/$discovery_subject.attestation.jsonl" || -L "$directory/$discovery_subject.attestation.jsonl" ]] ||
    return 0
  admit_file "$self" ||
    fail "The bootstrap script must use a trusted file location for source discovery."
  directory="${admitted%/*}"
  for asset in "$discovery_subject" "$discovery_subject.attestation.jsonl"; do
    limit=536870912
    if [[ "$asset" == siteops-engine.json ]]; then limit=16384; fi
    if [[ "$asset" == *.attestation.jsonl ]]; then limit=2097152; fi
    admit_file "$directory/$asset" && [[ -s "$directory/$asset" ]] &&
      (( $(wc -c < "$directory/$asset") <= limit )) ||
      fail "The source discovery asset or proof is unavailable or oversized."
  done
  discovery_assets="$directory"
}
prepare_runtime() {
  [[ "${runtime_prepared:-false}" == false ]] || return 0
  local disabled='^(0|false)?$'
  local mirror='^https://([^/?#@[:space:]]+@)?[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?([/?#][^[:space:]]*)?$'
  [[ -z "${UV_INSECURE_HOST:-}" && -z "${UV_PYTHON_DOWNLOADS_JSON_URL:-}" &&
     "${UV_INSECURE_NO_ZIP_VALIDATION:-}" =~ $disabled ]] ||
    fail "Remove insecure uv settings and custom runtime catalogs before verified installation."
  [[ -z "${UV_PYTHON_INSTALL_MIRROR:-}" || "$UV_PYTHON_INSTALL_MIRROR" =~ $mirror ]] ||
    fail "Select an approved HTTPS Python runtime mirror."
  uv_unset=()
  python_unset=()
  while IFS= read -r name; do
    case "$name" in
      PYTHON*|VIRTUAL_ENV|CONDA_PREFIX) python_unset+=(-u "$name"); uv_unset+=(-u "$name") ;;
      UV_TOOL_DIR|UV_TOOL_BIN_DIR|UV_PYTHON_INSTALL_DIR|UV_PYTHON_INSTALL_MIRROR)
        [[ -n "${!name}" ]] || uv_unset+=(-u "$name") ;;
      UV_*) uv_unset+=(-u "$name") ;;
    esac
  done < <(compgen -e)
  for name in UV_TOOL_DIR UV_TOOL_BIN_DIR UV_PYTHON_INSTALL_DIR; do
    if [[ -n "${!name:-}" ]]; then
      admit_directory "${!name}" shared ||
        fail "Select uv tool, command, and Python directories under trusted, non-symlinked directories."
    fi
  done
  select_uv
  uv_directory tool dir ||
    fail "Select uv tool, command, and Python directories under trusted, non-symlinked directories."
  tools="$admitted"
  uv_directory tool dir --bin ||
    fail "Select uv tool, command, and Python directories under trusted, non-symlinked directories."
  bin="$admitted"
  uv_directory python dir ||
    fail "Select uv tool, command, and Python directories under trusted, non-symlinked directories."
  pydir="$admitted"
  if [[ ( -e "$bin/siteops" || -L "$bin/siteops" ) && ! -e "$tools/siteops" && ! -L "$tools/siteops" ]]; then
    fail "The exposed command belongs to another installation. Remove it with its original manager."
  fi
  select_runtime
  runtime_prepared=true
}
read_engine_reference() {
  "$python" -I -S -B -X "pycache_prefix=$staging/pycache" - "$1" "$release" "$commit" "$source_ref" "$caller" <<'PY'
import json
import pathlib
import re
import sys

try:
    path, release, revision, source_ref, caller = sys.argv[1:]
    with pathlib.Path(path).open("rb") as stream:
        raw = stream.read(16385)
    if not 0 < len(raw) <= 16384:
        raise ValueError()
    record = json.loads(raw)
    if (type(record) is not dict
            or set(record) != {"apiVersion", "kind", "release", "revision", "preview", "engine"}
            or record["apiVersion"] != "siteops.release.engine/v1" or record["kind"] != "EngineReference"
            or record["release"] != release or record["revision"] != revision
            or type(record["preview"]) is not bool or record["preview"] != (caller == "ci.yaml")
            or raw != (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()):
        raise ValueError()
    engine = record["engine"]
    if (type(engine) is not dict or set(engine) != {"release", "revision", "version", "bundle", "proof"}
            or not isinstance(engine["release"], str)
            or re.fullmatch(r"(siteops/)?v[0-9][0-9A-Za-z._-]{0,100}", engine["release"]) is None
            or not isinstance(engine["revision"], str) or re.fullmatch("[0-9a-f]{40}", engine["revision"]) is None
            or not isinstance(engine["version"], str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.!+_-]{0,127}", engine["version"]) is None):
        raise ValueError()
    if engine["release"] == release:
        if engine["revision"] != revision:
            raise ValueError()
        engine_ref, engine_caller = source_ref, caller
    else:
        if engine["release"] != "siteops/v" + engine["version"]:
            raise ValueError()
        engine_ref, engine_caller = "refs/heads/main", "release.yaml"
    for key, name, maximum in (
        ("bundle", "siteops-install.zip", 134217728),
        ("proof", "siteops-install.zip.attestation.jsonl", 2097152),
    ):
        asset = engine[key]
        if (type(asset) is not dict or set(asset) != {"name", "size", "sha256"} or asset["name"] != name
                or type(asset["size"]) is not int or not 0 < asset["size"] <= maximum
                or not isinstance(asset["sha256"], str) or re.fullmatch("[0-9a-f]{64}", asset["sha256"]) is None):
            raise ValueError()
    for value in (
        engine["release"], engine["revision"], engine_ref, engine_caller, engine["version"],
        engine["bundle"]["size"], engine["bundle"]["sha256"], engine["proof"]["size"], engine["proof"]["sha256"],
    ):
        print(value)
except (OSError, ValueError, TypeError, KeyError, RecursionError):
    sys.exit("The signed engine reference is invalid or differs from the selected content release.")
PY
}

release=""
content_release=""
runtime_prepared=false
commit=""
commit_supplied=false
repository="Azure/digital-ops-scale-kit"
source_ref="refs/heads/main"
caller="release.yaml"
enroll_name=""
approve=false
dry_run=false
replace=false
private_gid=""
while (($#)); do
  case "$1" in
    --release|--content-release|--source-commit|--repository|--source-ref|--caller|--enroll-source)
      (($# > 1)) || fail "$1 requires a value."
      case "$1" in
        --release) release="$2" ;;
        --content-release) content_release="$2" ;;
        --source-commit) commit="$2"; commit_supplied=true ;;
        --repository) repository="$2" ;;
        --source-ref) source_ref="$2" ;;
        --caller) caller="$2" ;;
        --enroll-source) enroll_name="$2" ;;
      esac
      shift 2 ;;
    --yes) approve=true; shift ;;
    --dry-run) dry_run=true; shift ;;
    --replace) replace=true; shift ;;
    *) fail "Unknown installation option." ;;
  esac
done
if [[ -n "$content_release" ]]; then
  [[ -z "$release" && "$content_release" =~ ^v[0-9][0-9A-Za-z._-]{0,100}$ ]] ||
    fail "Choose either --release for an engine or --content-release for its signed engine selection."
  release="$content_release"
fi
[[ "$release" =~ ^(siteops/)?v[0-9][0-9A-Za-z._-]{0,100}$ ]] || fail "Select an exact release tag."
if $commit_supplied; then
  [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || fail "Supply the approved full source commit."
fi
[[ "$repository" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || fail "Supply an OWNER/REPO publisher."
[[ "$source_ref" =~ ^refs/heads/[A-Za-z0-9._/-]+$ && "$source_ref" != *..* ]] || fail "Supply an exact source branch."
[[ "$caller" == release.yaml || "$caller" == ci.yaml ]] || fail "Select a supported calling workflow."
[[ -z "$enroll_name" || "$enroll_name" =~ ^[a-z][a-z0-9-]{0,39}$ ]] ||
  fail "Choose a lowercase approved source name."
[[ -z "$enroll_name" || ( "$caller" == release.yaml && "$source_ref" == refs/heads/main ) ]] ||
  fail "Source enrollment applies to releases built by release.yaml from refs/heads/main. Enroll other builds with explicit trust files."
# Until PATH is narrowed, base tools come from the system's default path, and every admission below
# uses its stat and readlink.
user_path="$PATH"
PATH="$(command -p getconf PATH 2>/dev/null)" || PATH=""
[[ "$PATH" == /* ]] || fail "Use a Linux distribution based on glibc."
[[ "$(uname -s)" == Linux && "$(uname -m)" == x86_64 ]] || fail "Use Linux on x86_64."
getconf GNU_LIBC_VERSION >/dev/null 2>&1 || fail "Use a Linux distribution based on glibc."
uid="$(id -u)"
private_gid=""
trust_path "$user_path"
# Account lookups use admitted tools from strictly trusted directories. A private group then also
# admits the directories it alone can write.
admit_base_tools id getent
PATH="$(IFS=:; printf '%s' "${trusted_path[*]}")" detect_private_group
if [[ -n "$private_gid" ]]; then
  trust_path "$user_path"
fi
admit_base_tools
PATH="$(IFS=:; printf '%s' "${trusted_path[*]}")"
export PATH
# The verifier runs only after its file and every parent pass admission.
# Site Ops runs gh as an internal verifier, so gh records no telemetry or device identifier.
export GH_TELEMETRY=false
gh="$(user_command gh || true)"
gh_version=""
if [[ "$gh" == /* ]] && gh="$(readlink -e -- "$gh")"; then
  admit_file "$gh" ||
    fail "The GitHub CLI executable must be owned by an administrator or the current user and protected from other users."
  gh="$admitted"
  gh_version="$(timeout --kill-after=5 30 "$gh" version 2>/dev/null | head -n 1)" || gh_version=""
fi
[[ "$gh_version" =~ ^gh\ version\ 2\.([0-9]+)\.[0-9]+ ]] && ((10#${BASH_REMATCH[1]} >= 95)) ||
  fail "GitHub CLI 2.95 or newer is required. Install it from https://cli.github.com, then retry."

data="${XDG_DATA_HOME:-$HOME/.local/share}/siteops"
[[ "$data" == /* && "$data" != /siteops ]] || fail "Select an absolute private data location."
discovery_assets=""
discovery_subject=siteops-install.zip
discovery_workflow=_siteops-distribution.yaml
if [[ -n "$content_release" ]]; then
  discovery_subject=siteops-engine.json
  discovery_workflow=_release-candidate.yaml
fi
if ! $commit_supplied && $dry_run; then
  select_local_discovery_assets
  [[ -n "$discovery_assets" ]] ||
    fail "Source discovery in preview requires the release asset and proof beside the bootstrap script."
  commit="$(discover_source_commit "$discovery_assets/$discovery_subject" "$discovery_workflow")"
  verify_release_asset "$discovery_assets/$discovery_subject" "$commit" "$source_ref" "$caller" "$discovery_workflow"
  stage "Discovered source commit: $commit."
fi
if [[ -n "$commit" ]]; then
  stage "Release: $release ($commit) from $repository."
else
  stage "Release: $release from $repository. The source commit will be discovered."
fi
stage "Uses the installed GitHub CLI, checksum-pinned uv 0.13.14, and uv-managed Python."
stage "A new installation uses CPython 3.14.10. An existing Site Ops installation moves to the newest supported patch release of its CPython minor version, and keeps its runtime if that release cannot be installed. An installation on CPython 3.10 moves to CPython 3.14.10 instead, and stays unchanged if that cannot be installed."
stage "No administrator rights or OS packages are used. No account is signed in."
stage "Existing uv and Python installations are not upgraded."
stage "Managed Python downloads use uv's HTTPS runtime source or an approved HTTPS mirror."
stage "Shell profiles are not edited. Add the reported command directory to PATH if needed."
if user_command uv >/dev/null; then
  stage "Check: the existing uv executable. Preserve it if another version is installed."
else
  stage "Add: the pinned uv copy in private storage, and the maintenance uv in the command directory if nothing is there."
fi
stage "Check: ordinary uv tool, command, and managed Python storage."
if $replace; then
  stage "The selected build will explicitly replace an existing Site Ops installation or repair its package files. An incomplete tool needs the removal command first."
fi
user_command az >/dev/null ||
  stage "Azure CLI was not found. Install it before deploying: https://aka.ms/installazurecli"
if [[ -n "$enroll_name" ]]; then
  if [[ "${SITEOPS_REDACT_OUTPUT:-0}" == 1 ]]; then
    stage "An explicitly selected source will be enrolled after installation."
  else
    stage "Source $enroll_name will enroll $repository with an expiring policy after installation."
  fi
fi
if $dry_run; then
  stage "Preview only. No tools or content were downloaded."
  exit 0
fi
refuse_data_root() {
  fail "Configure a private Site Ops data root under trusted, non-symlinked directories. Its parent directories must not be writable by other users or shared groups."
}
# Check the existing storage before consent, so a refused data root stops first.
admit_directory "$data" private check || refuse_data_root
if ! $approve; then
  [[ -t 0 ]] || fail "In automation, pass --yes after reviewing the changes."
  read -r -p "Install missing tools and the selected Site Ops build? [y/N] " answer
  [[ "$answer" == y || "$answer" == Y ]] || fail "Installation was not approved."
fi
if [[ -n "$enroll_name" ]] && ! $approve; then
  read -r -p "Enroll this publisher as an approved source? [y/N] " answer
  [[ "$answer" == y || "$answer" == Y ]] || fail "Source enrollment was not approved."
fi

admit_directory "$data" private || refuse_data_root
data="$admitted"
# One installation runs at a time for each data root. Runs with other data roots can share uv tool storage,
# so the installer helper also locks that storage while it checks and changes the tool, and passes that lock
# to its uv as it passes this one. The lock is a plain file, never a link that would open a file elsewhere.
lock_installation() {
  [[ ! -L "$data/install.lock" && ( ! -e "$data/install.lock" || -f "$data/install.lock" ) ]] &&
    exec 9>>"$data/install.lock" ||
    fail "The installation lock in $data could not be opened. Inspect it before retrying."
  flock -n 9 ||
    fail "Another Site Ops installation, or a uv that a stopped installation started, is running for this account. Wait for it to finish, then run this command again."
}
lock_installation
# The lock is held while this run, or the uv that changes the tool, is alive. The installer helper that
# changes the tool runs with descriptor 9 and passes it to its uv, so a uv that a stopped run left
# running keeps the lock until it ends. The rest of the run is in two blocks that close descriptor 9 for
# the commands they start, while Bash keeps the lock in a saved copy. Other processes can hold the lock
# until they end: the EXIT trap's rm, which has descriptor 9 when the run ends outside the two blocks,
# and a Bash subshell, which inherits the saved copy. Until then another run stops at the lock, which
# fails closed.
{
# Staged files rely on umask 077. Inherited access rules can override it, so
# check what new entries in private storage actually get.
keeps_private() {
  local entry owner mode
  : > "$1/probe-file" && mkdir -- "$1/probe-directory" || return 1
  for entry in "$1/probe-file" "$1/probe-directory"; do
    read -r owner mode < <(stat -c '%u %a' -- "$entry") || return 1
    [[ "$owner" == "$uid" ]] && (( (8#$mode & 8#077) == 0 )) || return 1
  done
  rm -rf -- "$1/probe-file" "$1/probe-directory"
}
admit_directory "$data/install-staging" private ||
  fail "Site Ops staging storage must be private. Inspect it before retrying."
staging_root="$admitted"
# Under the lock, no other run uses staging, or the scratch that earlier helpers left beside the bundles.
find "$staging_root" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + 2>/dev/null || true
# The bundle store is admitted before its leftovers are read or removed, and before any download. The
# installation creates it.
admit_directory "$data/bundles" private check ||
  fail "The retained bundle store must be private. Inspect it before repair."
if [[ -d "$data/bundles" ]]; then
  find "$data/bundles" -mindepth 1 -maxdepth 1 \( -name 'uv-install-*' -o -name 'bundle-staging-*' \) \
    -exec rm -rf -- {} + 2>/dev/null || true
fi
staging=""
maintenance_temp=""
# A failed removal never replaces the run's own exit status. The next run removes what is left.
trap '[[ -z "$staging" ]] || rm -rf -- "$staging" 2>/dev/null || true; [[ -z "$maintenance_temp" ]] || rm -f -- "$maintenance_temp" 2>/dev/null || true' EXIT
allocate staging -d "$staging_root/run.XXXXXXXXXX" && admit_directory "$staging" private existing &&
  keeps_private "$admitted" ||
  fail "New files in the Site Ops data root do not stay private. Remove inherited access rules from it, then retry."
staging="$admitted"
mkdir -m 0700 -- "$staging/tmp"
export TMPDIR="$staging/tmp"
if ! $commit_supplied; then
  discovery_assets="$staging"
  if [[ -n "$content_release" ]]; then
    discovery_assets="$staging/reference"
    mkdir -m 0700 -- "$discovery_assets"
  fi
  encoded_release="${release//\//%2F}"
  for asset in "$discovery_subject" "$discovery_subject.attestation.jsonl"; do
    limit=536870912
    if [[ "$asset" == siteops-engine.json ]]; then limit=16384; fi
    if [[ "$asset" == *.attestation.jsonl ]]; then limit=2097152; fi
    curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
      --tlsv1.2 --max-redirs 3 --max-time 180 --max-filesize "$limit" \
      -o "$discovery_assets/$asset" "https://github.com/$repository/releases/download/$encoded_release/$asset" ||
      fail "The source discovery asset or proof is unavailable or oversized."
    admit_file "$discovery_assets/$asset" private && [[ -s "$discovery_assets/$asset" ]] &&
      (( $(wc -c < "$discovery_assets/$asset") <= limit )) ||
      fail "The source discovery asset or proof is unavailable or oversized."
  done
  commit="$(discover_source_commit "$discovery_assets/$discovery_subject" "$discovery_workflow")"
  stage "Discovered source commit: $commit."
fi
engine_release="$release"
engine_commit="$commit"
engine_ref="$source_ref"
engine_caller="$caller"
engine_version=""
reference_download=""
if [[ -n "$content_release" ]]; then
  reference_id="$(printf '%s\0' "$repository" "$release" "$commit" "$source_ref" "$caller" |
    sha256sum | cut -d ' ' -f 1)"
  admit_directory "$data/engine-references" private ||
    fail "The engine reference cache must use private storage."
  reference_cache="$admitted/$reference_id"
  reference_assets="$reference_cache"
  if retained_directory "$reference_cache" "The engine reference cache must use private storage."; then
    [[ "$(find "$reference_cache" -mindepth 1 -maxdepth 1 -printf x | wc -c)" == 2 ]] ||
      retained_incomplete "$reference_cache"
    stage "Rechecking the retained content release's engine selection."
  elif [[ -n "$discovery_assets" ]]; then
    reference_download="$discovery_assets"
    reference_assets="$discovery_assets"
  else
    reference_download="$staging/reference"
    mkdir -m 0700 "$reference_download"
    reference_assets="$reference_download"
    for asset in siteops-engine.json siteops-engine.json.attestation.jsonl; do
      limit=16384
      if [[ "$asset" == *.attestation.jsonl ]]; then limit=2097152; fi
      curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --tlsv1.2 --max-redirs 3 --max-time 180 --max-filesize "$limit" \
        -o "$reference_assets/$asset" "https://github.com/$repository/releases/download/$release/$asset" ||
        fail "The content release's signed engine reference is unavailable. Use that release's explicit engine installation instructions."
    done
  fi
  for asset in siteops-engine.json siteops-engine.json.attestation.jsonl; do
    limit=16384
    if [[ "$asset" == *.attestation.jsonl ]]; then limit=2097152; fi
    admit_file "$reference_assets/$asset" private && [[ -s "$reference_assets/$asset" ]] &&
      (( $(wc -c < "$reference_assets/$asset") <= limit )) ||
      fail "The engine reference or its proof is invalid or oversized."
  done
  stage "Checking the content release's engine reference."
  verify_release_asset "$reference_assets/siteops-engine.json" "$commit" "$source_ref" "$caller" _release-candidate.yaml
  prepare_runtime
  read_engine_reference "$reference_assets/siteops-engine.json" > "$staging/engine-selection" ||
    fail "The signed engine reference could not select an engine."
  mapfile -t selected_engine < "$staging/engine-selection"
  [[ ${#selected_engine[@]} == 9 ]] || fail "The engine selection is incomplete."
  engine_release="${selected_engine[0]}"
  engine_commit="${selected_engine[1]}"
  engine_ref="${selected_engine[2]}"
  engine_caller="${selected_engine[3]}"
  engine_version="${selected_engine[4]}"
  stage "Selected engine: $engine_version from $engine_release ($engine_commit)."
fi
selection_id="$(printf '%s\0' "$repository" "$engine_release" "$engine_commit" "$engine_ref" "$engine_caller" |
  sha256sum | cut -d ' ' -f 1)"
admit_directory "$data/install-downloads" private ||
  fail "The authenticated release cache must be private. Inspect it before retrying."
cache="$admitted/$selection_id"
encoded_release="${engine_release//\//%2F}"
url="https://github.com/$repository/releases/download/$encoded_release/"
assets="$staging"
if retained_directory "$cache" "The authenticated release cache must be private. Inspect it before retrying."; then
  [[ "$(find "$cache" -mindepth 1 -maxdepth 1 -printf x | wc -c)" == 2 ]] ||
    retained_incomplete "$cache"
  assets="$cache"
  stage "Rechecking the retained release without downloading its assets."
elif [[ -z "$discovery_assets" || -n "$content_release" ]]; then
  for asset in siteops-install.zip siteops-install.zip.attestation.jsonl; do
    limit=536870912
    if [[ "$asset" == *.attestation.jsonl ]]; then limit=2097152; fi
    stage "Downloading $asset anonymously."
    curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
      --tlsv1.2 --max-redirs 3 --max-time 180 --max-filesize "$limit" \
      -o "$staging/$asset" "$url$asset" || fail "A required release asset could not be downloaded."
    [[ -s "$staging/$asset" && $(wc -c < "$staging/$asset") -le $limit ]] ||
      fail "A required release asset is empty or exceeds its byte limit."
  done
fi
for asset in siteops-install.zip siteops-install.zip.attestation.jsonl; do
  limit=536870912
  if [[ "$asset" == *.attestation.jsonl ]]; then limit=2097152; fi
  admit_file "$assets/$asset" private && [[ -s "$assets/$asset" ]] &&
    (( $(wc -c < "$assets/$asset") <= limit )) ||
    fail "Retained release bytes are invalid or oversized."
done
if [[ -n "$content_release" ]]; then
  [[ "$(stat -c %s -- "$assets/siteops-install.zip")" == "${selected_engine[5]}" &&
     "$(sha256sum < "$assets/siteops-install.zip" | cut -d ' ' -f 1)" == "${selected_engine[6]}" &&
     "$(stat -c %s -- "$assets/siteops-install.zip.attestation.jsonl")" == "${selected_engine[7]}" &&
     "$(sha256sum < "$assets/siteops-install.zip.attestation.jsonl" | cut -d ' ' -f 1)" == "${selected_engine[8]}" ]] ||
    fail "The engine bundle or proof differs from the signed content selection."
fi
stage "Checking the bundle's source, signer, caller, and runner."
verify_release_asset "$assets/siteops-install.zip" "$engine_commit" "$engine_ref" "$engine_caller" _siteops-distribution.yaml

archive="$assets/siteops-install.zip"
bundle_id="$(sha256sum < "$archive" | cut -d ' ' -f 1)"
# Reading the archive needs the runtime. An engine that this bootstrap cannot install is refused before the
# maintenance uv, the bundle store, the tool or its command changes.
prepare_runtime
installer_helper="$(extract_installer_helper)" ||
  fail "The authenticated installer helper could not be prepared."
admit_file "$installer_helper" private ||
  fail "The authenticated installer helper could not be prepared."
read_helper_interface
(( helper_interface > 1 )) || earlier_engine
expose_uv
admit_directory "$data/bundles" private ||
  fail "The retained bundle store must be private. Inspect it before repair."
bundle="$admitted/$bundle_id"
if [[ -e "$bundle" || -L "$bundle" ]]; then
  admit_directory "$bundle" private existing &&
    unsafe="$(find "$bundle" -mindepth 1 \( ! -uid "$uid" -o ! \( -type f -o -type d \) -o -perm /022 \) \
      -print -quit 2>/dev/null)" && [[ -z "$unsafe" ]] ||
    fail "A retained installation directory must be owned by the current user and private."
fi

select_move
mode=install
if $replace; then mode=replace; fi
helper_status=0
} 9>&-
check_payload "$mode" "$archive" "$bundle" "$repository" "$engine_commit" "$engine_ref" \
  "$uv" "$tools" "$bin" "$earlier" > "$staging/installed.json" || helper_status=$?
{
case "$helper_status" in
  0) ;;
  2) fail "Another Site Ops selection is installed. Use --replace after review." ;;
  3) fail "The exposed command belongs to another installation. Remove it with its original manager." ;;
  4) tool_review "has Python startup files that its uv release does not write" ;;
  5) incomplete_tool ;;
  6) retained_incomplete "$bundle" ;;
  7) unrecognized_tool ;;
  8) tool_review "uses a runtime other than the selected one" ;;
  *) fail "$(helper_failure)" ;;
esac
(( $(wc -c < "$staging/installed.json") <= 4096 )) ||
  fail "The installer helper returned oversized results."
installed="$(< "$staging/installed.json")"
result='^\{"version": "([A-Za-z0-9][A-Za-z0-9.!+_-]{0,127})", "wheel": "wheels/[^/"]+\.whl"\}$'
[[ "$installed" =~ $result ]] || fail "The installer helper returned unsupported results."
version="${BASH_REMATCH[1]}"
[[ -z "$engine_version" || "$version" == "$engine_version" ]] ||
  fail "The installed version differs from the signed content selection."
siteops="$tools/siteops/bin/siteops"
[[ -L "$bin/siteops" && "$(readlink -- "$bin/siteops")" == "$siteops" ]] && admit_file "$siteops" ||
  fail "The exposed siteops command does not match the selected build."
admit_tool_tree "${python%/bin/*}"
# Site Ops reads no bytecode beside its verified sources and writes none.
siteops_env=(env "${python_unset[@]}" PYTHONPYCACHEPREFIX="$staging/pycache" PYTHONDONTWRITEBYTECODE=1)
[[ "$("${siteops_env[@]}" "$siteops" --version 2>/dev/null)" == "siteops $version" ]] ||
  fail "The exposed siteops command does not match the selected build."
# Retained files are kept before enrollment, so a failed enrollment leaves a complete installation.
if [[ "$assets" == "$staging" ]]; then
  publish_retained "$cache" "$staging/siteops-install.zip" "$staging/siteops-install.zip.attestation.jsonl" ||
    stage "The release download was not retained, so the next run downloads it again."
fi
if [[ -n "$reference_download" ]]; then
  publish_retained "$reference_cache" "$reference_download/siteops-engine.json" \
    "$reference_download/siteops-engine.json.attestation.jsonl" ||
    stage "The engine reference download was not retained, so the next run downloads it again."
fi
stage "Command directory: $bin."
path_steps
stage "Retained files: install-downloads, engine-references, bundles and tools in $data, reused by the next run."
stage "To remove Site Ops, run: $(removal_command)"
if [[ -n "$enroll_name" ]]; then
  # Enrollment keeps the narrowed PATH, so a command beside siteops cannot replace an admitted tool.
  if ! "${siteops_env[@]}" "$siteops" source enroll "$enroll_name" --source "github:$repository"; then
    # Site Ops is installed, so the outcome carries no failure prefix, and the run still exits 1.
    if [[ "${SITEOPS_REDACT_OUTPUT:-0}" == 1 ]]; then
      printf '%s\n' "Site Ops $version is installed, but the selected source was not enrolled. To retry, run $(quoted "$bin/siteops") source enroll with that source." >&2
    else
      printf '%s\n' "Site Ops $version is installed, but source $enroll_name was not enrolled. To retry, run: $(quoted "$bin/siteops") source enroll $enroll_name --source github:$repository" >&2
    fi
    exit 1
  fi
fi
if [[ -n "$enroll_name" ]]; then
  if [[ "${SITEOPS_REDACT_OUTPUT:-0}" == 1 ]]; then
    stage "Installed Site Ops $version with an approved source. Authenticate to Azure separately."
  else
    stage "Installed Site Ops $version with approved source $enroll_name. Authenticate to Azure separately."
  fi
else
  stage "Installed Site Ops $version. Next, authenticate to Azure and enroll a content source, for example siteops source enroll official."
fi
} 9>&-
