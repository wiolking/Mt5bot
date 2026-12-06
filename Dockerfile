# MetaTrader 5 + Windows Python running under Wine, for Railway.
FROM ubuntu:22.04

# WINEDLLOVERRIDES stops Wine from opening the "download Mono / Gecko" dialogs, which hang forever
# in a headless build (that hang is what broke the previous build).
ENV DEBIAN_FRONTEND=noninteractive \
    WINEARCH=win64 \
    WINEPREFIX=/root/.wine \
    WINEDEBUG=-all \
    WINEDLLOVERRIDES="mscoree,mshtml=" \
    DISPLAY=:99 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    WINE_PYTHON=C:\\Python311\\python.exe

# 1) Wine (official WineHQ stable) + Xvfb (MT5 needs a display, even headless)
RUN dpkg --add-architecture i386 \
 && apt-get update \
 && apt-get install -y --no-install-recommends wget curl ca-certificates gnupg2 xvfb xauth cabextract unzip procps \
 && mkdir -pm755 /etc/apt/keyrings \
 && wget -O /etc/apt/keyrings/winehq-archive.key https://dl.winehq.org/wine-builds/winehq.key \
 && wget -NP /etc/apt/sources.list.d/ https://dl.winehq.org/wine-builds/ubuntu/dists/jammy/winehq-jammy.sources \
 && apt-get update \
 && apt-get install -y --install-recommends winehq-stable \
 && apt-get clean && rm -rf /var/lib/apt/lists/*

# 2) Initialise the Wine prefix, force Windows 10 mode, and prove Wine can run a program
RUN timeout 600 xvfb-run -a wineboot --init \
 && wineserver -w \
 && xvfb-run -a wine reg add 'HKEY_CURRENT_USER\Software\Wine' /v Version /t REG_SZ /d win10 /f \
 && wineserver -w \
 && xvfb-run -a wine cmd /c echo wine-ok \
 && wineserver -w

# 3) Windows Python 3.11 (embeddable zip, no installer needed) + pip + the bot's dependencies
COPY requirements.txt /app/requirements.txt
RUN set -eux; \
    PYDIR="$WINEPREFIX/drive_c/Python311"; \
    mkdir -p "$PYDIR"; \
    wget -q -O /tmp/python-embed.zip https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip; \
    unzip -tq /tmp/python-embed.zip; \
    unzip -q /tmp/python-embed.zip -d "$PYDIR"; \
    rm /tmp/python-embed.zip; \
    sed -i 's/^#import site/import site/' "$PYDIR/python311._pth"; \
    printf 'Lib\\site-packages\nZ:\\app\n' >> "$PYDIR/python311._pth"; \
    cat "$PYDIR/python311._pth"; \
    cd "$PYDIR"; \
    wget -q -O get-pip.py https://bootstrap.pypa.io/get-pip.py; \
    xvfb-run -a wine python.exe get-pip.py --no-warn-script-location; \
    xvfb-run -a wine python.exe -m pip install --no-cache-dir --no-warn-script-location -r Z:/app/requirements.txt; \
    xvfb-run -a wine python.exe -c "import MetaTrader5, numpy, requests, zoneinfo; print('python deps ok', MetaTrader5.__version__)"; \
    wineserver -w

# 4) MetaTrader 5 terminal (official installer, silent). The build fails loudly if it did not install.
RUN set -eux; \
    wget -q -O /tmp/mt5setup.exe https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe; \
    ls -l /tmp/mt5setup.exe; \
    cd /tmp; \
    (timeout 900 xvfb-run -a wine mt5setup.exe /auto || true); \
    (wineserver -k || true); \
    sleep 2; \
    find "$WINEPREFIX/drive_c" -iname terminal64.exe; \
    test -n "$(find "$WINEPREFIX/drive_c" -iname terminal64.exe | head -n 1)"; \
    rm -f /tmp/mt5setup.exe

WORKDIR /app
COPY bot /app/bot
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

CMD ["/app/entrypoint.sh"]
