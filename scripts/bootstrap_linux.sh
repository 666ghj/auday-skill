#!/bin/sh
# Linux entrypoint: prepare only the small pinned connection environment.
#
# The transport is pure Python TLS-PSK, so nothing is compiled and no
# Apple or Windows runtime is involved. Optional local models (semantic
# search, transcription) ship prebuilt only for macOS and Windows; this script
# never downloads them.
set -eu
umask 077

auday_script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
auday_data_home=${XDG_DATA_HOME:-$HOME/.local/share}
# Order matches platform_utils.default_home on Linux. A relative XDG value is
# ignored, as the specification requires.
case "$auday_data_home" in
    /*) ;;
    *) auday_data_home=$HOME/.local/share ;;
esac
auday_app_root=$auday_data_home/AudayWorkflow
auday_runtime_root=${AUDAY_RUNTIME_ROOT:-$auday_app_root}
auday_venv=$auday_runtime_root/runtime/linux-link/venv
auday_requirements=$auday_script_dir/requirements-windows-link.txt

auday_command=${1-}

auday_json_escape() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

auday_fail() {
    printf '{"ok":false,"error":"%s"}\n' "$1"
    exit 1
}

[ "$(uname -s)" = Linux ] || auday_fail linux_required

# Python 3.13 is the first release that exposes the ssl PSK client callback.
auday_python=""
for auday_candidate in python3.13 python3.14 python3; do
    auday_path=$(command -v "$auday_candidate" 2>/dev/null || true)
    [ -n "$auday_path" ] || continue
    if "$auday_path" -c 'import ssl, sys; raise SystemExit(0 if sys.version_info[:2] >= (3, 13) and getattr(ssl, "HAS_PSK", False) and hasattr(ssl.SSLContext, "set_psk_client_callback") else 1)' 2>/dev/null; then
        auday_python=$auday_path
        break
    fi
done
[ -n "$auday_python" ] || auday_fail python_313_with_tls_psk_required
auday_python_version=$("$auday_python" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')

# Optional helper for the Linux keyring backend; absence is reported, not fatal.
auday_secret_tool=false
command -v secret-tool >/dev/null 2>&1 && auday_secret_tool=true

if [ "$auday_command" = check ]; then
    printf '{"ok":true,"platform":"linux","python":"%s","tlsPSK":true,"secretServiceHelper":%s,"dataRoot":"%s","runtimeRoot":"%s","optionalLocalModels":false,"downloadsStarted":false,"nextStep":"run this entrypoint with doctor, then setup, then pair"}\n' \
        "$auday_python_version" "$auday_secret_tool" \
        "$(auday_json_escape "$auday_app_root")" "$(auday_json_escape "$auday_runtime_root")"
    exit 0
fi

/bin/mkdir -p "$auday_runtime_root/runtime"
if [ ! -x "$auday_venv/bin/python" ]; then
    printf '%s\n' '[Auday] Preparing private connection environment' >&2
    "$auday_python" -m venv "$auday_venv"
fi
# The pinned, hash-checked requirements keep discovery reproducible.
"$auday_venv/bin/python" -m pip install --quiet --disable-pip-version-check \
    --require-hashes -r "$auday_requirements" >&2

auday_venv_python=$auday_venv/bin/python
"$auday_venv_python" -c 'import ssl, sys, zeroconf; assert sys.version_info[:2] >= (3, 13); assert getattr(ssl, "HAS_PSK", False)' \
    || auday_fail private_environment_incomplete

# The client resolves its data root itself, so options such as --home and
# --profile pass straight through.
exec env AUDAY_RUNTIME_ROOT="$auday_runtime_root" "$auday_venv_python" "$auday_script_dir/auday.py" "$@"
