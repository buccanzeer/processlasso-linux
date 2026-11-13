#!/usr/bin/env bash
# PLL-MAIN-001: prepare pinned sources; this project has no compilation stage.
set -euo pipefail
source_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
bash "$source_root/scripts/prepare-mfg-source.sh"
