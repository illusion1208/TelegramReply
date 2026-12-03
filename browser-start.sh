#!/bin/bash
set -euo pipefail
trap 'kill $(jobs -pr) 2>/dev/null || true' EXIT
mkdir -p /home/seluser/threads-profile
# The old Chrome is stopped before this container starts; its profile is retained.
rm -f /home/seluser/threads-profile/SingletonLock /home/seluser/threads-profile/SingletonSocket /home/seluser/threads-profile/SingletonCookie
Xvfb :99 -screen 0 1280x900x24 -nolisten tcp &
for attempt in {1..50}; do
    [ -S /tmp/.X11-unix/X99 ] && break
    sleep 0.1
done
x11vnc -display :99 -forever -shared -nopw -listen 127.0.0.1 -rfbport 5900 &
websockify --web /usr/share/novnc 7900 127.0.0.1:5900 &
# CDP stays on the compose network; only noVNC is published to the LAN.
socat TCP-LISTEN:9223,fork,reuseaddr TCP:127.0.0.1:9222 &
google-chrome-stable --no-sandbox --disable-dev-shm-usage --remote-debugging-port=9222 --user-data-dir=/home/seluser/threads-profile --window-size=1280,900 https://www.threads.com/ &
wait -n
