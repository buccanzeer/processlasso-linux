#!/usr/bin/env bash
# PLL-MAIN-001: explicitly opt in to upstream HEAD using shared source safety checks.
set -euo pipefail
source_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
bash "$source_root/scripts/prepare-mfg-source.sh" --refresh
