#!/bin/bash
#
# live-publisher install / upgrade.  Idempotent; run as root:
#
#   sudo ./install.sh [--yes]          install or upgrade
#   sudo ./install.sh --uninstall      remove the unit and the CLI link
#   ./install.sh --render-config-only DST
#                                      copy the example config to DST only when
#                                      DST is absent (what install and update do)
#
# Installs:
#   - uv (if missing), via sigmond's shared helper
#   - the venv at /opt/live-publisher/venv, from the committed uv.lock
#   - /usr/local/bin/live-publisher -> the venv's entry point
#   - /etc/live-publisher/live-publisher.toml, ONLY when absent: an operator's
#     `enabled = false` survives every update and align
#   - group `livefeed`: the service user and each feed's sending user (magrec,
#     livenoise) join it, so they can reach the feed socket and nobody else can
#   - user `livenoise`, a system user that runs the noise40 producer
#   - live-publisher.service, linked into /etc/systemd/system.  sigmond enables
#     and starts it (deploy.toml [systemd]); this script never starts it.
#   - live-noise.service (the noise40 producer), linked too but never enabled
#     or started here: the operator turns noise40 on, sets
#     `radiod = "<status address>"` under [feeds.noise40], and enables it.
#
# The service runs as hsupload, the user that owns the station key
# /etc/hs-uploader/keys/id_ed25519_host (hs-uploader's install makes the user;
# sigmond makes the key).
#
set -e

INSTALL_DIR="/opt/live-publisher"
CONFIG_DIR="/etc/live-publisher"
CONFIG_FILE="$CONFIG_DIR/live-publisher.toml"
SERVICE_USER="hsupload"
FEED_GROUP="livefeed"
FEED_SENDERS=("magrec" "livenoise")
NOISE_USER="livenoise"
REPO_ROOT="$(cd "$(dirname "$0")" && pwd)"
EXAMPLE="$REPO_ROOT/config/live-publisher.toml.example"

info()  { printf '[INFO]  %s\n' "$1"; }
warn()  { printf '[WARN]  %s\n' "$1"; }
error() { printf '[ERROR] %s\n' "$1" >&2; exit 1; }

# The one place the config file is written by an installer.  Never overwrites.
render_config() {
    local dst=$1
    if [[ -e "$dst" ]]; then
        info "$dst already present (kept as the operator left it)"
        return 0
    fi
    install -d -m 0755 "$(dirname "$dst")"
    install -m 0644 "$EXAMPLE" "$dst"
    info "rendered $dst"
}

if [[ "${1:-}" == "--render-config-only" ]]; then
    [[ -n "${2:-}" ]] || error "usage: $0 --render-config-only DST"
    render_config "$2"
    exit 0
fi

[[ $EUID -eq 0 ]] || error "Run as root (sudo)."

_ENSURE_UV_SH="/opt/git/sigmond/sigmond/scripts/install/ensure_uv.sh"
if [[ -r "$_ENSURE_UV_SH" ]]; then
    # shellcheck source=/dev/null
    source "$_ENSURE_UV_SH"
else
    # Inline fallback; keep in sync with sigmond/scripts/install/ensure_uv.sh.
    export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-/opt/uv/python}"
    _ensure_uv() {
        [[ -d "$UV_PYTHON_INSTALL_DIR" ]] || install -d -m 0755 "$UV_PYTHON_INSTALL_DIR" 2>/dev/null || true
        if command -v uv >/dev/null 2>&1; then
            printf '[INFO]  uv %s at %s\n' "$(uv --version 2>/dev/null | awk '{print $2}')" "$(command -v uv)"
            return 0
        fi
        printf '[INFO]  uv not found -- installing system-wide to /usr/local/bin\n'
        command -v curl >/dev/null || { printf '[ERROR] curl not found (apt install curl)\n' >&2; return 1; }
        curl -LsSf https://astral.sh/uv/install.sh | env XDG_BIN_HOME=/usr/local/bin UV_NO_MODIFY_PATH=1 sh || return 1
        command -v uv >/dev/null
    }
fi

uninstall() {
    systemctl disable --now live-noise.service live-publisher.service 2>/dev/null || true
    rm -f /etc/systemd/system/live-publisher.service /etc/systemd/system/live-noise.service \
          /usr/local/bin/live-publisher
    systemctl daemon-reload || true
    info "Removed the unit and the CLI link."
    info "Kept: $INSTALL_DIR, $CONFIG_DIR, group $FEED_GROUP, user $NOISE_USER."
}

setup_groups() {
    getent group "$FEED_GROUP" >/dev/null || groupadd --system "$FEED_GROUP"
    if ! id "$NOISE_USER" >/dev/null 2>&1; then
        useradd --system --user-group --no-create-home --home-dir /nonexistent \
                --shell /usr/sbin/nologin "$NOISE_USER"
        info "made system user $NOISE_USER (the noise40 producer)"
    fi
    # live-noise.service runs as Group=$NOISE_USER; a user made some other way may
    # lack that group, and the unit then dies at every start (216/GROUP).
    getent group "$NOISE_USER" >/dev/null || groupadd --system "$NOISE_USER"
    [[ "$(id -gn "$NOISE_USER" 2>/dev/null)" == "$NOISE_USER" ]] || usermod -g "$NOISE_USER" "$NOISE_USER"
    if id "$SERVICE_USER" >/dev/null 2>&1; then
        usermod -aG "$FEED_GROUP" "$SERVICE_USER"
    else
        warn "user $SERVICE_USER missing: install hs-uploader first (it owns the station key)"
    fi
    local u
    for u in "${FEED_SENDERS[@]}"; do
        if id "$u" >/dev/null 2>&1; then
            usermod -aG "$FEED_GROUP" "$u"
            info "$u joins $FEED_GROUP (takes effect at its service's next start)"
        fi
    done
}

install_application() {
    _ensure_uv || error "_ensure_uv failed"
    # A venv whose interpreter lives under /root is unreadable by the service user.
    if [[ -d "$INSTALL_DIR/venv" ]] && \
       [[ "$(readlink -f "$INSTALL_DIR/venv/bin/python" 2>/dev/null)" == /root/* ]]; then
        rm -rf "$INSTALL_DIR/venv"
    fi
    if [[ ! -d "$INSTALL_DIR/venv" ]]; then
        install -d -m 0755 "$INSTALL_DIR"
        uv venv "$INSTALL_DIR/venv" --python "$(command -v python3)" --seed --quiet
    fi
    rm -rf "$REPO_ROOT/src"/*.egg-info 2>/dev/null || true
    # The noise40 producer needs ka9q-python and hamsci-dsp, from the sibling
    # checkouts sigmond keeps beside this one.  A station without them installs
    # the service alone; `live-publisher noise` then says what it lacks.
    local extra=()
    if [[ -d "$REPO_ROOT/../ka9q-python" && -d "$REPO_ROOT/../hamsci-dsp" ]]; then
        extra=(--extra noise)
    else
        warn "no ka9q-python/hamsci-dsp checkout beside $REPO_ROOT: noise40 producer not installed"
    fi
    UV_PROJECT_ENVIRONMENT="$INSTALL_DIR/venv" \
        uv sync --project "$REPO_ROOT" --frozen --no-dev "${extra[@]}" --quiet
    ln -sfn "$INSTALL_DIR/venv/bin/live-publisher" /usr/local/bin/live-publisher
    info "live-publisher $(/usr/local/bin/live-publisher version)"
}

install_unit() {
    local u
    for u in live-publisher.service live-noise.service; do
        ln -sfn "$REPO_ROOT/systemd/$u" "/etc/systemd/system/$u"
    done
    systemctl daemon-reload
    # Restart only a running service, so an update loads the new code; never start one.
    for u in live-publisher.service live-noise.service; do
        if systemctl is-active --quiet "$u"; then
            systemctl restart "$u"
        fi
    done
}

case "${1:-}" in
    --uninstall) uninstall; exit 0 ;;
    ""|--yes|-y) ;;
    *) error "unknown option: $1" ;;
esac

command -v python3 >/dev/null || error "python3 not found"
setup_groups
install_application
render_config "$CONFIG_FILE"
install_unit
info "Install complete.  Feeds: live-publisher status"
