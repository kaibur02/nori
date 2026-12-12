#!/usr/bin/env bash
# Run a private, isolated Nori for recording real demos. Nothing reaches your desktop or your installed Nori:
#  - a headless sway compositor of its own (no input devices, no Xwayland)
#  - Nori's state, config, runtime directory and control socket in $NORI_DEMO_DIR
#  - no D-Bus (no tray icon on your bar) and speech muted (nothing plays on your speakers)
#  - apps Nori opens start inside the headless session (see bin/systemd-run below), not on your desktop
#
# Needs sway, grim, qml6, ImageMagick, uv, and Nori's voice models installed (bin/setup-voice).
#   tools/record-demo/session.sh start          # build the overlay, start sway and Nori
#   tools/record-demo/session.sh cli text "Hi"  # any nori command, against the private instance
#   tools/record-demo/session.sh shoot DIR      # capture frames until DIR/../stop-shoot exists
#   tools/record-demo/session.sh stop
set -euo pipefail
S="${NORI_DEMO_DIR:-/tmp/nori-demo}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
UI="$S/ui/nori-companion"
WALLPAPER="${NORI_DEMO_WALLPAPER:-/usr/share/omarchy/themes/tokyo-night/backgrounds/1-winding-road.webp}"
PY=(uv run --no-project --python 3.12 --with-requirements "$REPO/requirements-voice.txt" python)

nori_env() {
  env XDG_RUNTIME_DIR="$S/rt" XDG_STATE_HOME="$S/state" XDG_CONFIG_HOME="$S/config" \
      WAYLAND_DISPLAY="$(cat "$S/wayland")" QT_QPA_PLATFORM=wayland \
      DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent NORI_UI="$UI" NORI_MODEL_CHECK=0 \
      PATH="$S/bin:$PATH" PYTHONPATH="$REPO" "$@"
}

case "${1:-}" in
start)
  mkdir -p "$S"/{rt,state,config/nori,ws/Notes,bin,ui} && chmod 700 "$S/rt"
  [ -x "$UI" ] || (cd "$S/ui" && qmake6 "$REPO/desktop/desktop.pro" -o Makefile >/dev/null && make -j4 >/dev/null)
  # Start apps detached inside the headless session instead of through your user manager.
  cat > "$S/bin/systemd-run" <<'EOF'
#!/bin/sh
while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do shift; done; shift
setsid -f "$@" >/dev/null 2>&1 </dev/null
EOF
  chmod +x "$S/bin/systemd-run"
  magick "$WALLPAPER" -resize 1600x900^ -gravity center -extent 1600x900 "$S/bg.png"
  cat > "$S/bg.qml" <<EOF
import QtQuick
import QtQuick.Window
Window { visible: true; title: "nori-demo-bg"; color: "black"
  Image { anchors.fill: parent; source: "file://$S/bg.png"; fillMode: Image.PreserveAspectCrop } }
EOF
  cat > "$S/sway.conf" <<EOF
output HEADLESS-1 resolution 1600x900
xwayland disable
default_border pixel 2
for_window [title="nori-demo-bg"] border none
for_window [title="^(?!nori-demo-bg$)"] floating enable, resize set 380 520, move position 560 300
EOF
  before=$(ls "/run/user/$UID" | grep -E '^wayland-[0-9]+$' || true)
  WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 SWAYSOCK="$S/sway.sock" nohup sway -c "$S/sway.conf" >"$S/sway.log" 2>&1 &
  echo $! > "$S/sway.pid"
  new=""
  for _ in $(seq 50); do
    after=$(ls "/run/user/$UID" | grep -E '^wayland-[0-9]+$' || true)
    new=$(comm -13 <(echo "$before" | sort) <(echo "$after" | sort) | head -1)
    [ -n "$new" ] && break; sleep 0.1
  done
  [ -n "$new" ] || { echo "sway did not start; see $S/sway.log" >&2; exit 1; }
  echo "/run/user/$UID/$new" > "$S/wayland"
  WAYLAND_DISPLAY="$(cat "$S/wayland")" QT_QPA_PLATFORM=wayland DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent \
    nohup qml6 "$S/bg.qml" >"$S/bg.log" 2>&1 &
  echo $! > "$S/bg.pid"
  printf 'projects_dir = "%s"\n' "$S/ws" > "$S/config/nori/config.toml"
  (cd "$REPO" && XDG_STATE_HOME="$S/state" PYTHONPATH="$REPO" "${PY[@]}" -c \
    "from nori.store import Store; s=Store(); s.set('workspace', '$S/ws/Notes'); s.set('muted', True)")
  cd "$REPO"
  nori_env nohup "${PY[@]}" -m nori.cli serve >"$S/nori.log" 2>&1 &
  echo $! > "$S/nori.pid"
  sleep 6
  nori_env "${PY[@]}" -m nori.cli state
  ;;
cli) shift; cd "$REPO"; nori_env "${PY[@]}" -m nori.cli "$@" ;;
shoot)
  rm -f "$S/stop-shoot"; mkdir -p "$2"; n=0
  while [ ! -e "$S/stop-shoot" ]; do
    WAYLAND_DISPLAY="$(cat "$S/wayland")" grim -t jpeg -q 92 -o HEADLESS-1 "$2/$(printf '%05d' "$n").jpg"
    n=$((n+1)); sleep 0.2
  done ;;
stop)
  for p in nori bg sway; do [ -f "$S/$p.pid" ] && kill "$(cat "$S/$p.pid")" 2>/dev/null || true; done
  pkill -f "$UI" 2>/dev/null || true
  echo stopped ;;
*) sed -n '2,13p' "$0"; exit 2 ;;
esac
