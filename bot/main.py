"""Entry point: python -m bot.main"""

from __future__ import annotations

import logging
import sys
import time

from .broker import MT5Broker
from .config import ConfigError, load_config
from .notifier import Notifier
from .trader import Trader


def setup_logging(level: str) -> None:
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)sZ %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def main() -> int:
    setup_logging("INFO")
    try:
        cfg = load_config()
    except ConfigError as e:
        logging.error("Configuration error: %s", e)
        return 2
    setup_logging(cfg.log_level)
    log = logging.getLogger("main")
    log.info("Starting KSTS bot: %d pair(s): %s", len(cfg.pairs),
             ", ".join(f"{p.symbol}/{p.timeframe}/{p.lot:g}" for p in cfg.pairs))

    notifier = Notifier(cfg.tg_token, cfg.tg_chat_id, cfg.tg_group_id)
    notifier.start_polling()   # Telegram commands: owner's private chat only
    broker = MT5Broker(cfg)
    trader = Trader(cfg, broker, notifier)
    try:
        trader.run()
    except KeyboardInterrupt:
        notifier.send("🛑 KSTS bot stopped")
        notifier.flush()
        return 0
    except SystemExit:
        raise
    except Exception as e:
        log.exception("Fatal error")
        notifier.send(f"❌ KSTS bot crashed: {e}\nRailway will restart it.")
        notifier.flush()
        return 1
    finally:
        broker.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
