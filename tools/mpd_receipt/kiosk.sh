#!/bin/sh
# Show the booth page full screen on the second display.
#
#   tools/mpd_receipt/kiosk.sh [URL]
#
# KIOSK_X / KIOSK_Y: top-left of the display (default 1920,0: ccity's XWAYLAND1, the
# 1920x720 Wisecoco right of the laptop panel; check with `xrandr`). Chrome runs with its own
# throwaway profile under /tmp, so the user's Chrome profile and settings are not touched.
# Works from an ssh session too (it finds the desktop's X display).
set -eu
URL=${1:-http://127.0.0.1:8094}
X=${KIOSK_X:-1920}
Y=${KIOSK_Y:-0}
W=${KIOSK_W:-1920}
H=${KIOSK_H:-720}
PROFILE=${KIOSK_PROFILE:-/tmp/mpd-receipt-kiosk}

if [ -z "${DISPLAY:-}" ]; then
  export DISPLAY=:0
fi
if [ -z "${XAUTHORITY:-}" ]; then
  # GNOME on Wayland: Xwayland's cookie lives in the user's runtime dir
  for f in /run/user/"$(id -u)"/.mutter-Xwaylandauth.*; do
    [ -e "$f" ] && export XAUTHORITY="$f" && break
  done
fi

exec google-chrome \
  --user-data-dir="$PROFILE" \
  --no-first-run --no-default-browser-check --disable-session-crashed-bubble \
  --noerrdialogs --password-store=basic --disable-features=Translate \
  --autoplay-policy=no-user-gesture-required \
  --simulate-outdated-no-au='Tue, 31 Dec 2099 23:59:59 GMT' \
  --ozone-platform=x11 \
  --window-position="$X,$Y" --window-size="$W,$H" \
  --kiosk --app="$URL"
