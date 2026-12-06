# KSTS MT5 Bot

Python port of the TradingView indicator **Kalman SuperTrend Sentinel [WillyAlgoTrader] v5.3.2**.
It places real orders on MetaTrader 5 (Headway), runs under Wine on Railway, and sends Telegram alerts.

## How it trades (same as the indicator)
- Signal = SuperTrend flip on a **closed** candle, after the filters (chop, volatility expansion, min score, counter-slope, session, weekends).
- SL = 1.5 x ATR(13) (SL_MODE=ATR), TP1/TP2/TP3 = 1R/2R/3R (Balanced). TP3 is set on the broker. After TP1 is touched the stop moves to entry (break-even).
- An opposite flip closes the open trade and opens the new one. Filters never block a reversal.
- Only the last closed bar can trigger a trade. Nothing is traded from history at start-up.
- Position state comes from the real MT5 positions (your MAGIC_NUMBER), so restarts never duplicate trades.
- SL/TP levels are the indicator's absolute levels (based on the signal candle close), not recalculated from the fill price.

## Deploy
1. Create a GitHub repo and upload everything in this folder (the zip contents).
2. Railway -> New Project -> Deploy from GitHub repo. Railway builds the `Dockerfile` (first build takes several minutes; it installs Wine, Python and MT5).
3. Service -> Variables: copy the ones you need from `.env.example` (required: MT5_LOGIN, MT5_PASSWORD, MT5_SERVER, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, PAIRS).
4. Give the service enough memory (about 1.5 GB or more; MT5 under Wine is heavy).
5. Watch the deploy logs. A "KSTS bot started" message arrives in your Telegram bot chat when it is connected.

## Telegram
- Create the bot with @BotFather, put the token in `TELEGRAM_BOT_TOKEN`.
- Private chat: send /start to the bot, then run `python get_chat_id.py <TOKEN>` on your computer. Put the number in `TELEGRAM_CHAT_ID`. **All** alerts go here.
- Group: add the bot to the group, send `/start@YourBotName` in the group, run `get_chat_id.py` again and put the negative number (usually `-100...`) in `TELEGRAM_GROUP_ID`. Only **order alerts** go to the group: order opened, break-even move, order closed (SL / BE / TP3 / reversal / manual).
- Private chat only: start-up, blocked flips, errors, skipped signals, trailing-stop moves, reconnects, heartbeat.

## Telegram commands (owner only)
Only a message that **you** send in your **private** chat with the bot (the number in `TELEGRAM_CHAT_ID`) is accepted. Groups, other people, edited messages and messages older than 5 minutes are ignored, and messages sent while the bot was down are discarded.
- `/status` connection, account, pairs, pause state
- `/positions` open trades of this bot
- `/pause` / `/resume` stop / allow new trades and reversals (open trades keep SL/TP and break-even; pause is forgotten on restart)
- `/close SYMBOL` close this bot's trades on one symbol; `/close all` asks for confirmation, then `/close all confirm`
- `/help` the list
`TELEGRAM_CHAT_ID` must be your private chat id (a positive number) for commands to work.

## Pairs, timeframes, lots
`PAIRS=EURUSD,GBPUSD:H1,XAUUSD:M30:0.02`  ->  `SYMBOL[:TIMEFRAME[:LOT]]`.
Missing timeframe uses `TIMEFRAME`, missing lot uses `LOT_SIZE`. Use the exact Headway symbol names (suffixes included).
Limits: `MAX_OPEN_TRADES` (all pairs, 0 = unlimited) and `MAX_TRADES_PER_PAIR`.

## Troubleshooting
- **Cannot connect / authorization failed**: the bot tries `MT5_SERVER` first, then `MT5_SERVER_ADDRESS:MT5_SERVER_PORT`. Check login, password and server name.
- **Order retcode 10027**: algo trading is disabled in the terminal. The bot starts the terminal with algo trading enabled; if it still happens, the startup message says so.
- **Symbol not found**: wrong name or suffix; the startup message lists disabled pairs.
- **Few bars / warming up**: raise nothing, just wait; the bot needs at least about 110 bars of history per pair and asks for HISTORY_BARS (default 3000).
- Signals can differ slightly from TradingView because the price feed (broker candles) is different.

## Tests (no MT5 needed)
`python tests/test_trader.py` and `python tests/test_notifier.py`
