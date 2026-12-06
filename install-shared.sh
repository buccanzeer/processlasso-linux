#!/usr/bin/env bash
# PLL-STATUS-001: build/stage as the caller, then request one interactive administrator session.
set -euo pipefail
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
if [[ $EUID -eq 0 ]]; then
    printf 'Run bash install-shared.sh as your ordinary local account; sudo prompts once after staging.\n' >&2
    exit 2
fi
operation=install
account=$(id -un)
while [[ $# -gt 0 ]]; do
    case "$1" in
        --verify|--rollback|--uninstall)
            [[ $operation == install ]] || { echo 'Choose one operation.' >&2; exit 2; }
            operation=${1#--}; shift ;;
        --enroll)
            [[ $# -ge 2 && $2 != -* ]] || { echo '--enroll requires a local account.' >&2; exit 2; }
            [[ $operation == install ]] || { echo 'Choose one operation.' >&2; exit 2; }
            operation=enroll; account=$2; shift 2 ;;
        -h|--help)
            echo 'Usage: bash install-shared.sh [--enroll ACCOUNT | --verify | --rollback | --uninstall]'
            echo 'Requires Rust/cargo, Python 3 with psutil and PyQt6, systemd, sudo, and a local administrator.'
            exit 0 ;;
        *) printf 'Unknown argument: %s\n' "$1" >&2; exit 2 ;;
    esac
done
if [[ $operation == enroll ]]; then
    exec sudo -- /usr/bin/python3 -I "$source_dir/scripts/install_shared_runtime.py" --enroll "$account"
fi
if [[ $operation != install ]]; then
    exec sudo -- /usr/bin/python3 -I "$source_dir/scripts/install_shared_runtime.py" "--$operation" --account "$account"
fi
python3 -c 'import psutil, PyQt6'
staging=$(mktemp -d /tmp/processlasso-install.XXXXXX)
trap 'rm -rf -- "$staging"' EXIT
cargo build --release --locked --manifest-path "$source_dir/daemon/Cargo.toml" --target-dir "$staging/target"
bash "$source_dir/scripts/stage-shared-runtime.sh" "$staging/package" "$staging/target/release"
sudo -- /usr/bin/python3 -I "$source_dir/scripts/install_shared_runtime.py" --stage "$staging/package" --account "$account"
