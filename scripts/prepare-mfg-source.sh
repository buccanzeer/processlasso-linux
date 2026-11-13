#!/usr/bin/env bash
# PLL-MAIN-001: prepare the recorded MFG gitlink, or explicitly refresh remote HEAD.
set -euo pipefail

source_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
mode=${1:-pinned}
[[ $# -eq 0 || ( $# -eq 1 && "$mode" == --refresh ) ]] || { echo "Usage: $0 [--refresh]" >&2; exit 2; }
submodule_path=vendor/mfg-unlocker
submodule_dir="$source_root/$submodule_path"

# PLL-MAIN-001: print a preparation error and stop before checkout.
fail() { printf 'MFG source preparation: %s\n' "$*" >&2; exit 1; }
# PLL-MAIN-001: inspect the source worktree and reject all local file changes.
check_clean() {
    local changes
    changes=$(git -C "$submodule_dir" status --porcelain --untracked-files=all --ignored=matching --ignore-submodules=none)
    [[ -z "$changes" ]] || fail "local changes in $submodule_path; preserve or resolve them before preparing."
}

[[ $(git -C "$source_root" rev-parse --show-toplevel) == "$source_root" ]] || fail 'script is outside the project Git root.'
[[ -f "$source_root/.gitmodules" ]] || fail 'missing .gitmodules declaration.'
declarations=$(git config --file "$source_root/.gitmodules" --get-regexp '^submodule\..*\.path$')
declaration_key=
while read -r key path; do
    if [[ "$path" == "$submodule_path" ]]; then
        [[ -z "$declaration_key" ]] || fail 'duplicate MFG submodule declaration.'
        declaration_key=${key%.path}
    fi
done <<< "$declarations"
[[ -n "$declaration_key" ]] || fail 'missing MFG submodule declaration.'
git config --file "$source_root/.gitmodules" --get "$declaration_key.url" >/dev/null || fail 'missing MFG submodule URL.'
gitlink=$(git -C "$source_root" ls-files --stage -- "$submodule_path")
[[ "$gitlink" =~ ^160000[[:space:]]([0-9a-f]+)[[:space:]]0[[:space:]]vendor/mfg-unlocker$ ]] || fail 'MFG path is not a tracked Git submodule.'
pinned=${BASH_REMATCH[1]}

if [[ ! -e "$submodule_dir/.git" ]]; then
    # An empty checkout can be initialized; files without Git metadata stay intact.
    if [[ -e "$submodule_dir" ]]; then
        [[ -d "$submodule_dir" && -z $(find "$submodule_dir" -mindepth 1 -print -quit) ]] || fail 'uninitialized MFG directory contains local files.'
    fi
    git -C "$source_root" submodule update --init -- "$submodule_path"
fi
[[ $(git -C "$submodule_dir" rev-parse --show-toplevel) == "$(cd -- "$submodule_dir" && pwd -P)" ]] || fail 'MFG directory is not its own Git worktree.'
check_clean
if [[ "$mode" == --refresh ]]; then
    # Fetch actual HEAD; a stale origin/HEAD must not choose the refresh target.
    git -C "$submodule_dir" fetch --no-tags --no-recurse-submodules origin HEAD
    target=$(git -C "$submodule_dir" rev-parse --verify 'FETCH_HEAD^{commit}')
else
    target=$pinned
    # Existing pinned objects allow default preparation with an offline origin.
    if ! git -C "$submodule_dir" cat-file -e "$target^{commit}" 2>/dev/null; then
        git -C "$submodule_dir" fetch --no-tags --no-recurse-submodules origin "$target"
    fi
fi
check_clean
git -C "$submodule_dir" checkout --detach "$target"
printf 'MFG source prepared: %s\n' "$target"
