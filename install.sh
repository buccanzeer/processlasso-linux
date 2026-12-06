#!/bin/bash
# processlasso-linux installer
# Run from the directory containing this script, or from any directory.
# Usage: bash install.sh [--uninstall]

set -e

# PLL-STATUS-001: legacy install/uninstall must never bypass an installed shared-mode fence.
if [[ -e /etc/processlasso-linux/daemon-mode || -L /etc/processlasso-linux/daemon-mode || -e /var/lib/processlasso-linux-installer/current.json || -e /var/lib/processlasso-linux-installer/pending.json ]]; then
    printf 'Shared runtime is managed here. Use bash install-shared.sh (or --uninstall/--rollback).\n' >&2
    exit 1
fi

INSTALL_DIR="$HOME/.local/share/processlasso-linux"
LAUNCHER="/usr/local/bin/processlasso-linux"
GAME_LAUNCHER="/usr/local/bin/processlasso-linux-game"
LEGACY_LAUNCHER="/usr/local/bin/process-lasso"
PREVIOUS_LAUNCHER="/usr/local/bin/processlasso"
LEGACY_GAME_LAUNCHER="/usr/local/bin/process-lasso-game"
PREVIOUS_GAME_LAUNCHER="/usr/local/bin/processlasso-game"
DESKTOP="$HOME/.local/share/applications/processlasso-linux.desktop"
LEGACY_DESKTOP="$HOME/.local/share/applications/process-lasso.desktop"
PREVIOUS_DESKTOP="$HOME/.local/share/applications/processlasso.desktop"
SERVICE="$HOME/.config/systemd/user/processlasso-linux.service"
LEGACY_SERVICE="$HOME/.config/systemd/user/process-lasso.service"
PREVIOUS_SERVICE="$HOME/.config/systemd/user/processlasso.service"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
info()  { echo -e "${GREEN}[+]${NC} $*"; }
warn()  { echo -e "${YELLOW}[!]${NC} $*"; }
error() { echo -e "${RED}[!]${NC} $*"; exit 1; }

# ── Package manager detection ──────────────────────────────────────────────
_PKG_MGR=""
detect_pkg_manager() {
    command -v pacman &>/dev/null && _PKG_MGR=pacman && return
    command -v apt    &>/dev/null && _PKG_MGR=apt    && return
    command -v dnf    &>/dev/null && _PKG_MGR=dnf    && return
    command -v zypper &>/dev/null && _PKG_MGR=zypper && return
    _PKG_MGR=pip
}
pkg_hint() {   # pkg_hint <pacman> <apt> <dnf> <zypper> <pip>
    case "$_PKG_MGR" in
        pacman) echo "sudo pacman -S $1" ;;
        apt)    echo "sudo apt install python3-$2" ;;
        dnf)    echo "sudo dnf install python3-$3" ;;
        zypper) echo "sudo zypper install python3-$4" ;;
        *)      echo "pip install $5" ;;
    esac
}
detect_pkg_manager

# ── Uninstall ──────────────────────────────────────────────────────────────
if [[ "$1" == "--uninstall" ]]; then
    info "Stopping and disabling service..."
    if command -v systemctl &>/dev/null; then
        systemctl --user stop processlasso-linux.service processlasso.service process-lasso.service 2>/dev/null || true
        systemctl --user disable processlasso-linux.service processlasso.service process-lasso.service 2>/dev/null || true
    fi
    info "Removing files..."
    rm -f "$DESKTOP" "$LEGACY_DESKTOP" "$PREVIOUS_DESKTOP" "$SERVICE" "$LEGACY_SERVICE" "$PREVIOUS_SERVICE"
    sudo rm -f "$LAUNCHER" "$GAME_LAUNCHER" "$LEGACY_LAUNCHER" "$LEGACY_GAME_LAUNCHER" "$PREVIOUS_LAUNCHER" "$PREVIOUS_GAME_LAUNCHER" 2>/dev/null || warn "Could not remove launchers (run with sudo manually)"
    info "Config preserved at ~/.config/processlasso-linux/ — remove manually if desired."
    info "App files preserved at $INSTALL_DIR — remove manually if desired."
    if command -v systemctl &>/dev/null; then
        systemctl --user daemon-reload
    fi
    info "Uninstall complete."
    exit 0
fi

# PLL-MAIN-001: uninstall exits above; deployments require pinned MFG source.
bash "$SCRIPT_DIR/scripts/prepare-mfg-source.sh"

# ── Dependency check ───────────────────────────────────────────────────────
info "Checking dependencies..."
python3 -c "import psutil" 2>/dev/null || error "python-psutil missing. Install: $(pkg_hint python-psutil psutil psutil psutil psutil)"
python3 -c "import PyQt6"  2>/dev/null || error "python-pyqt6 missing.  Install: $(pkg_hint python-pyqt6  pyqt6 PyQt6  python3-pyqt6 PyQt6)"
info "Dependencies OK."

PROCESS_NAME="$(PYTHONPATH="$SCRIPT_DIR" python3 -c 'import app_identity; print(app_identity.PROCESS_NAME)')"

# PLL-RENAME-001: no storage moves while a managed service can write state.
# Inspect one unit at a time so an absent legacy unit cannot hide stop failures.
if command -v systemctl &>/dev/null; then
    for unit in processlasso.service process-lasso.service processlasso-linux.service; do
        load_state="$(systemctl --user show --property=LoadState --value "$unit")" || error "Could not inspect $unit before migration."
        [[ "$load_state" == "not-found" ]] && continue
        active_state="$(systemctl --user show --property=ActiveState --value "$unit")" || error "Could not inspect activity of $unit."
        if ! systemctl --user stop "$unit"; then
            case "$active_state" in
                active|activating|deactivating|reloading) error "Could not stop $unit; migration aborted." ;;
                *) warn "Could not stop inactive $unit." ;;
            esac
        fi
        active_state="$(systemctl --user show --property=ActiveState --value "$unit")" || error "Could not verify $unit stopped."
        case "$active_state" in
            active|activating|deactivating|reloading) error "$unit is still running; migration aborted." ;;
        esac
    done
fi
info "Migrating legacy storage (app and managed games must be closed)..."
python3 "$SCRIPT_DIR/scripts/migrate-project-name.py"

# ── Copy app files ─────────────────────────────────────────────────────────
if [[ "$SCRIPT_DIR" != "$INSTALL_DIR" ]]; then
    info "Installing app to $INSTALL_DIR ..."
    mkdir -p "$INSTALL_DIR/gui"
    cp "$SCRIPT_DIR"/*.py "$INSTALL_DIR/"
    cp "$SCRIPT_DIR"/gui/*.py "$INSTALL_DIR/gui/"
    info "App files installed."
else
    info "Already running from $INSTALL_DIR — skipping copy."
fi

# ── Launcher ───────────────────────────────────────────────────────────────
info "Installing launcher to $LAUNCHER ..."
LAUNCHER_CONTENT="#!/bin/bash
exec -a $PROCESS_NAME python3 \"$INSTALL_DIR/main.py\" \"\$@\"
"
if command -v sudo &>/dev/null; then
    echo "$LAUNCHER_CONTENT" | sudo tee "$LAUNCHER" > /dev/null
    sudo chmod +x "$LAUNCHER"
    GAME_LAUNCHER_CONTENT="#!/bin/bash
exec python3 \"$INSTALL_DIR/processlasso_linux_game.py\" \"\$@\"
"
    echo "$GAME_LAUNCHER_CONTENT" | sudo tee "$GAME_LAUNCHER" > /dev/null
    sudo chmod +x "$GAME_LAUNCHER"
    # PLL-RENAME-001: compatibility commands preserve every positional argument.
    for alias in "$LEGACY_LAUNCHER" "$PREVIOUS_LAUNCHER"; do
        printf '#!/bin/bash\nexec "%s" "$@"\n' "$LAUNCHER" | sudo tee "$alias" > /dev/null
        sudo chmod +x "$alias"
    done
    for alias in "$LEGACY_GAME_LAUNCHER" "$PREVIOUS_GAME_LAUNCHER"; do
        printf '#!/bin/bash\nexec "%s" "$@"\n' "$GAME_LAUNCHER" | sudo tee "$alias" > /dev/null
        sudo chmod +x "$alias"
    done
    info "Launcher installed."
else
    warn "sudo not available. Manually create $LAUNCHER:"
    echo "  echo '$LAUNCHER_CONTENT' > $LAUNCHER && chmod +x $LAUNCHER"
fi

# ── Desktop entry ──────────────────────────────────────────────────────────
info "Installing desktop entry..."
mkdir -p "$(dirname "$DESKTOP")"
rm -f "$LEGACY_DESKTOP" "$PREVIOUS_DESKTOP"
cat > "$DESKTOP" << EOF
[Desktop Entry]
Name=processlasso-linux
Comment=Linux process manager with CPU affinity, nice priority, and ProBalance
Exec=$LAUNCHER
Icon=utilities-system-monitor
StartupWMClass=processlasso-linux
Terminal=false
Type=Application
Categories=System;Monitor;
StartupNotify=false
EOF
info "Desktop entry installed."

# ── Systemd service ────────────────────────────────────────────────────────
if command -v systemctl &>/dev/null; then
    info "Installing systemd user service..."
    mkdir -p "$(dirname "$SERVICE")"
    cat > "$SERVICE" << EOF
[Unit]
Description=processlasso-linux
After=graphical-session.target
PartOf=graphical-session.target

[Service]
ExecStart=$LAUNCHER --minimized
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
EOF

    systemctl --user disable processlasso.service process-lasso.service 2>/dev/null || true
    rm -f "$LEGACY_SERVICE" "$PREVIOUS_SERVICE"
    systemctl --user daemon-reload
    systemctl --user enable processlasso-linux.service
    info "Service enabled (starts automatically with graphical session)."
else
    warn "systemd not available — autostart not configured. Run 'processlasso-linux' manually or set up autostart via your DE."
fi

# ── CPU topology detection + privileged helper ─────────────────────────────
info "Detecting CPU topology..."
python3 -c "
import sys
sys.path.insert(0, '$INSTALL_DIR')
import cpu_tools
topo = cpu_tools.get_cpu_info().topology
print(topo.description)
if topo.has_asymmetry:
    pref_str = cpu_tools._fmt(topo.preferred)
    npref_str = cpu_tools._fmt(topo.non_preferred)
    print(f'  Preferred CPUs  (game):  {pref_str}')
    print(f'  Non-preferred   (background): {npref_str}')
    print('Asymmetric CPU topology controls will be available in Settings.')
else:
    print('Uniform CPU topology detected.')
"

info "Installing privileged sysfs helper (requires root)..."
python3 -c "
import sys, os, getpass
sys.path.insert(0, '$INSTALL_DIR')
import cpu_tools
username = os.environ.get('USER') or ''
password = getpass.getpass('Root password: ')
ok, msg = cpu_tools.install_helper_as_root(username=username, password=password)
print(msg)
if ok:
    print('Helper installed. sudo NOPASSWD rule created.')
else:
    print('WARNING: Helper install failed. Privileged CPU controls will not work.')
    print('You can retry from the Settings tab in the app.')
"

# ── Done ───────────────────────────────────────────────────────────────────
echo
echo -e "${GREEN}Installation complete!${NC}"
echo
echo "  Start now:      processlasso-linux"
echo "  Start service:  systemctl --user start processlasso-linux.service"
echo "  Usage:           processlasso-linux-game %command%"
echo "  Uninstall:      bash $INSTALL_DIR/install.sh --uninstall"
echo
echo "Asymmetric CPU controls (AMD X3D / Intel Hybrid):"
echo "  Settings → detected topology and AMD X3D preferred CCD"
echo
echo "Optional — background process isolation:"
echo "  Settings tab → Default CPU Affinity: non-preferred cpulist"
echo "  Rules tab    → steam (exact) → preferred cpulist"
