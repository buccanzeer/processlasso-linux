#!/usr/bin/env bash
# Assemble the shared runtime under a disposable package root for deployment checks.
set -euo pipefail

if [[ $# -ne 2 ]]; then
    printf 'Usage: %s EMPTY_PACKAGE_ROOT BUILT_BINARIES_DIR\n' "${0##*/}" >&2
    exit 2
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
binary_dir=$(realpath -e -- "$2")
for binary in processlasso-daemon processlasso-privileged; do
    if [[ ! -f "$binary_dir/$binary" || ! -x "$binary_dir/$binary" ]]; then
        printf 'Missing built executable: %s/%s\n' "$binary_dir" "$binary" >&2
        exit 1
    fi
done

mkdir -p -- "$1"
package_root=$(realpath -e -- "$1")
if [[ "$package_root" == / || -n $(find "$package_root" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
    printf 'Package root must be a dedicated empty directory: %s\n' "$package_root" >&2
    exit 1
fi

libexec="$package_root/usr/local/libexec/processlasso-linux"
client_dir="$package_root/usr/local/lib/processlasso-linux"
bin_dir="$package_root/usr/local/bin"
units_dir="$package_root/usr/local/lib/systemd/system"
sysusers_dir="$package_root/usr/local/lib/sysusers.d"
desktop_dir="$package_root/usr/local/share/applications"
install -d -m 0755 -- "$libexec" "$client_dir/gui" "$bin_dir" "$units_dir" "$sysusers_dir" "$desktop_dir"
install -m 0755 -t "$libexec" -- "$binary_dir/processlasso-daemon" "$binary_dir/processlasso-privileged"
# Stage only the desktop, launcher, migration tools and their shared dependencies.
client_modules=(
    app_identity.py config.py cpu_tools.py daemon_client.py daemon_launch.py feature_flags.py
    game_focus.py game_identity.py launch_options.py main.py mfg_auto.py mfg_deployment.py
    mfg_discovery.py mfg_game.py mfg_pe.py mfg_runtime.py mfg_supervision.py policy_models.py
    processlasso_linux_game.py processlasso_linux_settings.py settings_migration.py windows_theme.py
    gui/__init__.py gui/cpu_bars.py gui/daemon_bridge.py gui/daemon_settings.py gui/daemon_window.py
    gui/dialogs.py gui/games_page.py gui/mfg_dialog.py gui/process_rule_actions.py gui/process_tree.py gui/resource_summary.py gui/shared_settings_forms.py
)
for module in "${client_modules[@]}"; do
    install -m 0644 -- "$source_dir/$module" "$client_dir/$module"
done

for kind in daemon scheduler; do
    for type in service socket; do
        unit="processlasso-linux-$kind.$type"
        install -m 0644 -- "$source_dir/scripts/systemd/$unit" "$units_dir/$unit"
    done
done
install -m 0644 -- "$source_dir/scripts/systemd/processlasso-linux.conf" "$sysusers_dir/processlasso-linux.conf"

cat > "$bin_dir/processlasso-linux" <<'EOF'
#!/usr/bin/env bash
exec -a processlasso-linux /usr/bin/python3 /usr/local/lib/processlasso-linux/main.py "$@"
EOF
cat > "$bin_dir/processlasso-linux-game" <<'EOF'
#!/usr/bin/env bash
exec /usr/bin/python3 /usr/local/lib/processlasso-linux/processlasso_linux_game.py "$@"
EOF
cat > "$bin_dir/processlasso-linux-settings" <<'EOF'
#!/usr/bin/env bash
exec /usr/bin/python3 /usr/local/lib/processlasso-linux/processlasso_linux_settings.py "$@"
EOF
# PLL-STATUS-001: MFG uses the shared catalog while retaining account-local configuration.
cat > "$bin_dir/processlasso-linux-mfg" <<'EOF'
#!/usr/bin/env bash
exec /usr/bin/python3 /usr/local/lib/processlasso-linux/mfg_game.py "$@"
EOF
# PLL-STATUS-001: all recognized historical global names enter the shared desktop/game client.
for alias in processlasso process-lasso; do
    for suffix in '' -game; do
        printf '#!/usr/bin/env bash\nexec /usr/local/bin/processlasso-linux%s "$@"\n' "$suffix" > "$bin_dir/$alias$suffix"
        chmod 0755 -- "$bin_dir/$alias$suffix"
    done
done
chmod 0755 -- "$bin_dir/processlasso-linux-mfg"
chmod 0755 -- "$bin_dir/processlasso-linux" "$bin_dir/processlasso-linux-game" \
    "$bin_dir/processlasso-linux-settings"

cat > "$desktop_dir/processlasso-linux.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Process Lasso Linux
Exec=/usr/local/bin/processlasso-linux
Icon=utilities-system-monitor
Categories=System;Monitor;
StartupWMClass=processlasso-linux
EOF
chmod 0644 -- "$desktop_dir/processlasso-linux.desktop"

printf 'Shared runtime bundle staged at %s\n' "$package_root"
