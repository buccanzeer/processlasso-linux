#!/usr/bin/env bash
# PLL-SHARED-ONLY: preserve the normal entrypoint and forward every shared operation.
set -euo pipefail
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
exec bash "$source_dir/install-shared.sh" "$@"
