#!/bin/bash
# Starts a virtual display and runs the bot with the Windows Python under Wine.
export DISPLAY=:99
export WINEDEBUG=-all

rm -f /tmp/.X99-lock
Xvfb :99 -screen 0 1280x1024x24 -nolisten tcp >/dev/null 2>&1 &
sleep 2

# Safety net: if the build-time MT5 install is missing, try to install it now.
TERMINAL="/root/.wine/drive_c/Program Files/MetaTrader 5/terminal64.exe"
if [ ! -f "$TERMINAL" ]; then
  echo "MT5 terminal not found, installing at start-up..."
  wget -q -O /tmp/mt5setup.exe https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe
  timeout 900 wine /tmp/mt5setup.exe /auto || true
  wineserver -k || true
  sleep 2
fi

cd /app
exec wine "$WINE_PYTHON" -u -m bot.main
