# MetaTrader 5 + Windows Python running under Wine, for Railway.
FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive \
    WINEARCH=win64 \
    WINEPREFIX=/root/.wine \
    WINEDEBUG=-all \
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

# 2) Initialise the Wine prefix and force Windows 10 mode
RUN xvfb-run -a wineboot --init \
 && xvfb-run -a wine reg add "HKEY_CURRENT_USER\\Software\\Wine" /v Version /t REG_SZ /d win10 /f \
 && wineserver -w

# 3) Windows Python 3.11 inside Wine, then the bot's dependencies
RUN wget -q -O /tmp/python-installer.exe https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe \
 && xvfb-run -a wine /tmp/python-installer.exe /quiet InstallAllUsers=1 PrependPath=1 Include_test=0 TargetDir=C:\\Python311 \
 && wineserver -w \
 && rm /tmp/python-installer.exe
COPY requirements.txt /app/requirements.txt
RUN xvfb-run -a wine C:\\Python311\\python.exe -m pip install --no-cache-dir --upgrade pip \
 && xvfb-run -a wine C:\\Python311\\python.exe -m pip install --no-cache-dir -r /app/requirements.txt \
 && wineserver -w

# 4) MetaTrader 5 terminal (official installer, silent). The build fails loudly if it did not install.
RUN wget -q -O /tmp/mt5setup.exe https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe \
 && (timeout 900 xvfb-run -a wine /tmp/mt5setup.exe /auto || true) \
 && (wineserver -k || true) \
 && sleep 2 \
 && test -f "/root/.wine/drive_c/Program Files/MetaTrader 5/terminal64.exe" \
 && rm /tmp/mt5setup.exe

WORKDIR /app
COPY bot /app/bot
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

CMD ["/app/entrypoint.sh"]
