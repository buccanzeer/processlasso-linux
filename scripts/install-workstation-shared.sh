#!/usr/bin/env bash
# Build the standard shared bundle and run the local two-account cutover adapter.
set -euo pipefail

scripts_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
source_dir=$(dirname -- "$scripts_dir")

if [[ $# -gt 1 ]]; then
    printf 'Choose one operation. Run with --help for usage.\n' >&2
    exit 2
fi

case "${1:-}" in
    -h|--help)
        cat <<'HELP'
Usage: bash scripts/install-workstation-shared.sh [--check | --verify | --repair-bridges | --rollback | --uninstall]
Install or update the shared runtime for user and streaming on this workstation.
Use --repair-bridges to refresh the account launchers while the runtime is live.
Run as user from the local-runtime checkout. Sudo prompts in your terminal.
Quit both legacy Process Lasso desktops before the initial installation.
HELP
        exit 0
        ;;
    ''|--check|--verify|--repair-bridges|--rollback|--uninstall) ;;
    *)
        printf 'Unknown option: %s\n' "$1" >&2
        exit 2
        ;;
esac

if [[ $(id -un) != user ]]; then
    printf 'Run this script as the workstation account user.\n' >&2
    exit 2
fi

privileged=(sudo -- /usr/bin/python3 -I "$scripts_dir/install_workstation_shared.py")
if [[ $# -eq 1 ]]; then
    exec "${privileged[@]}" "$1"
fi

python3 -c 'import psutil, PyQt6'
staging=$(mktemp -d /tmp/processlasso-workstation.XXXXXX)
trap 'rm -rf -- "$staging"' EXIT
cargo build --release --locked --manifest-path "$source_dir/daemon/Cargo.toml" --target-dir "$staging/target"
bash "$scripts_dir/stage-shared-runtime.sh" "$staging/package" "$staging/target/release"
"${privileged[@]}" --stage "$staging/package"
