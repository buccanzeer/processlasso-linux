#!/usr/bin/env bash
# Install the MFG launch integration for this user without restarting services.
set -euo pipefail
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
# PLL-MAIN-001: prepare pinned source before deployment side effects.
bash "$source_dir/scripts/prepare-mfg-source.sh"
install_dir="${XDG_DATA_HOME:-$HOME/.local/share}/processlasso-linux"
launcher_dir="$HOME/.local/bin"
[[ -f "$install_dir/game_identity.py" ]] || { echo 'Install processlasso-linux first.' >&2; exit 1; }
/usr/bin/python3 -c 'import psutil'
mkdir -p -- "$launcher_dir"
# Deploy launcher dependencies before replacing the launcher in an existing installation.
for module in app_identity.py feature_flags.py cpu_tools.py game_focus.py config.py game_identity.py daemon_client.py daemon_launch.py processlasso_linux_game.py mfg_game.py mfg_auto.py mfg_deployment.py mfg_supervision.py mfg_pe.py mfg_runtime.py mfg_discovery.py gui/mfg_dialog.py gui/game_mode_tab.py; do
    mkdir -p -- "$(dirname -- "$install_dir/$module")"
    temporary=$(mktemp "$install_dir/.mfg-install.XXXXXX")
    install -m 644 -- "$source_dir/$module" "$temporary"
    mv -f -- "$temporary" "$install_dir/$module"
done
# The helper configures the integrated feature; games still use processlasso-linux-game.
launcher_temporary=$(mktemp "$launcher_dir/.processlasso-linux-mfg.XXXXXX")
cat > "$launcher_temporary" <<'EOF'
#!/usr/bin/env bash
exec /usr/bin/python3 "${XDG_DATA_HOME:-$HOME/.local/share}/processlasso-linux/mfg_game.py" "$@"
EOF
chmod 755 "$launcher_temporary"
mv -f -- "$launcher_temporary" "$launcher_dir/processlasso-linux-mfg"
printf 'Installed MFG integration and %s/processlasso-linux-mfg\n' "$launcher_dir"
