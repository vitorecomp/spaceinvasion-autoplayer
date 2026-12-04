#!/usr/bin/env bash
set -euo pipefail

wipe_browser_profile_if_flagged() {
  local profile_dir="${1:-}"
  local flag_file="${2:-}"
  if [[ -z "$flag_file" || ! -f "$flag_file" ]]; then
    return 0
  fi
  if [[ -z "$profile_dir" || "$profile_dir" != /* || -L "$profile_dir" ]]; then
    echo "[BROWSER] Refusing unsafe profile wipe path: ${profile_dir:-<empty>}" >&2
    return 1
  fi
  if [[ ! -d "$profile_dir" ]]; then
    return 0
  fi
  local resolved_profile
  resolved_profile="$(cd -- "$profile_dir" 2>/dev/null && pwd -P)" || return 1
  if [[ -z "$resolved_profile" || "$resolved_profile" == "/" || ! "$resolved_profile" =~ ^/.+/.+ ]]; then
    echo "[BROWSER] Refusing to wipe unsafe resolved profile path: ${resolved_profile:-<empty>}" >&2
    return 1
  fi
  find "$resolved_profile" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
  echo "[BROWSER] Fresh-login mode enabled ($flag_file): emptied browser profile $resolved_profile."
}

browser_entrypoint_main() {
  ACCOUNT_NAME="${SPACEINVASION_ACCOUNT:-default}"
  PROFILE_DIR="/data/browser_profile/${ACCOUNT_NAME}"
  SESSIONS_DIR="/data/sessions"
  START_URL="${SPACEINVASION_START_URL:-https://spaceinvasion.bitmeup.com/?locale=en}"

  # Never run Chromium as UID 0 so Chromium's native sandbox runs cleanly
  # without --no-sandbox or --disable-setuid-sandbox.
  if [[ "$(id -u)" -eq 0 ]]; then
    mkdir -p "$PROFILE_DIR" "$SESSIONS_DIR" /tmp/browser-home
    chown -R chrome:chrome /data/browser_profile "$SESSIONS_DIR" /tmp/browser-home 2>/dev/null || true
    exec su -s /bin/bash chrome -c "/usr/local/bin/browser-entrypoint.sh"
  fi

  export DISPLAY=:99
  export HOME="${HOME_DIR:-/tmp/browser-home}"

  mkdir -p "$PROFILE_DIR" "$SESSIONS_DIR" "$HOME/.fluxbox" "$HOME/.config" "$HOME/.cache" "$HOME/.pki"
  chmod 700 /data/browser_profile "$PROFILE_DIR" "$SESSIONS_DIR" 2>/dev/null || true

  SAFE_ACCOUNT="${ACCOUNT_NAME//[^A-Za-z0-9._-]/_}"
  if [[ -z "$SAFE_ACCOUNT" || "$SAFE_ACCOUNT" == "." || "$SAFE_ACCOUNT" == ".." ]]; then
    SAFE_ACCOUNT="default"
  fi
  RESTART_REQ_FILE="$SESSIONS_DIR/.browser_restart_${SAFE_ACCOUNT}.req"
  BOOT_ID_FILE="$SESSIONS_DIR/.browser_container_boot_id_${SAFE_ACCOUNT}"
  FRESH_LOGIN_FLAG_FILE="$SESSIONS_DIR/.browser_fresh_login_${SAFE_ACCOUNT}"

  # Empty browser profile at container startup when fresh-login mode is armed.
  wipe_browser_profile_if_flagged "$PROFILE_DIR" "$FRESH_LOGIN_FLAG_FILE"

  # Configure Fluxbox without toolbar or background wallpaper popups
  cat > "$HOME/.fluxbox/init" <<EOF
session.screen0.rootCommand: true
session.screen0.toolbar.visible: false
EOF

  # Clean stale Chromium profile locks left across container restarts
  rm -f "$PROFILE_DIR/SingletonLock" "$PROFILE_DIR/SingletonCookie" "$PROFILE_DIR/SingletonSocket"
  rm -f /tmp/.X99-lock /tmp/.X11-unix/X99

  echo "[BROWSER] Starting Xvfb on :99 (1440x900x24) as UID $(id -u)..."
  Xvfb :99 -screen 0 1440x900x24 -ac +extension GLX +render -noreset >/dev/null 2>&1 &
  XVFB_PID=$!

  for _ in $(seq 1 30); do
    if xdpyinfo -display :99 >/dev/null 2>&1; then
      break
    fi
    sleep 0.2
  done

  fluxbox -display :99 >/dev/null 2>&1 &
  FLUXBOX_PID=$!
  x11vnc -display :99 -forever -shared -nopw -rfbport 5900 -quiet >/dev/null 2>&1 &
  X11VNC_PID=$!
  websockify --web=/usr/share/novnc 0.0.0.0:7900 127.0.0.1:5900 >/dev/null 2>&1 &
  WEBSOCKIFY_PID=$!

  # Forward container CDP 0.0.0.0:9222 -> local Chromium 127.0.0.1:9223 (TCP_NODELAY avoids 40ms Nagle/Delayed-ACK stalls)
  socat TCP-LISTEN:9222,fork,reuseaddr,nodelay,bind=0.0.0.0 TCP:127.0.0.1:9223,nodelay &
  SOCAT_PID=$!

  CHROMIUM_BIN="/usr/lib/chromium/chromium"
  if [[ ! -x "$CHROMIUM_BIN" ]]; then
    CHROMIUM_BIN="$(command -v chromium)"
  fi

  BOOT_ID="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || printf '%s-%s' "$(date +%s)" "$$")"
  printf '%s\n' "$BOOT_ID" > "$BOOT_ID_FILE"
  chmod 0644 "$BOOT_ID_FILE" 2>/dev/null || true
  rm -f "$RESTART_REQ_FILE"

  echo "[BROWSER] noVNC ready at http://127.0.0.1:7900/vnc.html?autoconnect=true&resize=scale | CDP at 0.0.0.0:9222 (boot_id=$BOOT_ID)"

  shutdown_services() {
    pkill -TERM -f chromium 2>/dev/null || true
    kill -TERM "$SOCAT_PID" "$WEBSOCKIFY_PID" "$X11VNC_PID" "$FLUXBOX_PID" "$XVFB_PID" 2>/dev/null || true
  }

  term_handler() {
    echo "[BROWSER] Shutting down Chromium and display services..."
    shutdown_services
    exit 0
  }
  trap term_handler SIGINT SIGTERM

  while true; do
    wipe_browser_profile_if_flagged "$PROFILE_DIR" "$FRESH_LOGIN_FLAG_FILE"
    rm -f "$PROFILE_DIR/SingletonLock" "$PROFILE_DIR/SingletonCookie" "$PROFILE_DIR/SingletonSocket"
    echo "[BROWSER] Launching Chromium with native sandbox and persistent profile $PROFILE_DIR..."
    rc=0
    "$CHROMIUM_BIN" \
      --disable-gpu \
      --password-store=basic \
      --disable-features=WebUIOmniboxPopup,OmniboxAimPopup \
      --no-first-run \
      --no-default-browser-check \
      --window-position=0,0 \
      --window-size=1440,900 \
      --remote-debugging-address=127.0.0.1 \
      --remote-debugging-port=9223 \
      --user-data-dir="$PROFILE_DIR" \
      "$START_URL" || rc=$?
    if [[ -f "$RESTART_REQ_FILE" ]]; then
      echo "[BROWSER] Requested restart complete (chromium rc=$rc); exiting PID 1 so Podman restarts container..."
      rm -f "$RESTART_REQ_FILE"
      shutdown_services
      exit 0
    fi
    echo "[BROWSER] Chromium exited (rc=$rc); restarting in 2s..."
    sleep 2
  done
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  browser_entrypoint_main "$@"
fi
