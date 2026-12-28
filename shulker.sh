#!/usr/bin/env bash
# Shulker DevSpace runner: installs uv and cloudflared, then keeps the app and
# the Cloudflare Tunnel running. Usage: bash shulker.sh

cd "$(dirname "$(readlink -f "$0")")" || exit 1

TOOLS="$PWD/.tools"
CLOUDFLARED="$TOOLS/cloudflared"
RESTART_DELAY="${RESTART_DELAY:-5}"

log() { echo "[shulker] $*"; }

# Environment first, then config.env
read_token() {
    if [ -z "$CF_TUNNEL_TOKEN" ] && [ -f config.env ]; then
        CF_TUNNEL_TOKEN=$(sed -n 's/^[[:space:]]*CF_TUNNEL_TOKEN[[:space:]]*=[[:space:]]*//p' config.env \
            | tail -n 1 | tr -d "\"' \r")
    fi
}

install_uv() {
    command -v uv >/dev/null 2>&1 && return 0
    export PATH="$TOOLS/venv/bin:$HOME/.local/bin:$PATH"
    command -v uv >/dev/null 2>&1 && return 0
    log "Installing uv..."
    if python3 -m venv "$TOOLS/venv" && "$TOOLS/venv/bin/pip" install -q uv; then
        return 0
    fi
    rm -rf "$TOOLS/venv"
    python3 -m pip install -q --user --break-system-packages uv
    command -v uv >/dev/null 2>&1
}

install_cloudflared() {
    [ -x "$CLOUDFLARED" ] && return 0
    case "$(uname -m)" in
        x86_64|amd64)  arch=amd64 ;;
        aarch64|arm64) arch=arm64 ;;
        *) log "Unsupported CPU: $(uname -m)"; return 1 ;;
    esac
    url="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$arch"
    log "Installing cloudflared..."
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL -o "$CLOUDFLARED.part" "$url" || return 1
    else
        wget -qO "$CLOUDFLARED.part" "$url" || return 1
    fi
    chmod +x "$CLOUDFLARED.part" && mv "$CLOUDFLARED.part" "$CLOUDFLARED"
}

run_app() {
    while true; do
        uv run update.py && uv run -m Backend
        log "App stopped (exit $?). Restarting in ${RESTART_DELAY}s..."
        sleep "$RESTART_DELAY"
    done
}

run_tunnel() {
    until install_cloudflared; do
        log "cloudflared download failed. Retrying in 30s..."
        sleep 30
    done
    while true; do
        TUNNEL_TOKEN="$CF_TUNNEL_TOKEN" "$CLOUDFLARED" tunnel --no-autoupdate run
        log "Tunnel stopped (exit $?). Restarting in ${RESTART_DELAY}s..."
        sleep "$RESTART_DELAY"
    done
}

# Reads /proc directly: the DevSpace has no pgrep/pkill
kill_tree() {
    local stat line parent
    for stat in /proc/[0-9]*/stat; do
        read -r line 2>/dev/null < "$stat" || continue
        read -r _ parent _ <<< "${line##*) }"
        [ "$parent" = "$1" ] && kill_tree "${line%% *}"
    done
    [ "$1" = "$$" ] || kill "$1" 2>/dev/null
}

# Wrapped in main() so an update that replaces this file cannot break a running copy
main() {
    mkdir -p "$TOOLS"
    if command -v flock >/dev/null 2>&1; then
        exec 9>"$TOOLS/lock"
        flock -n 9 || { log "Already running (PID $(cat "$TOOLS/pid" 2>/dev/null)). Stop it with: kill $(cat "$TOOLS/pid" 2>/dev/null)"; exit 1; }
    fi
    echo "$$" > "$TOOLS/pid"
    install_uv || { log "Could not install uv. Is python3 available?"; exit 1; }
    read_token
    trap 'kill_tree $$; exit 0' INT TERM
    if [ -n "$CF_TUNNEL_TOKEN" ]; then
        run_tunnel &
    else
        log "CF_TUNNEL_TOKEN is not set, starting without a tunnel."
    fi
    run_app &
    wait
}

main "$@"; exit
