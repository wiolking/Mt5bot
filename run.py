"""Entry script used by start.sh (runs as Z:\\app\\run.py under Wine)."""
import os
import sys

# Make sure the folder this script lives in is importable, whatever the Python path file says.
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    from bot.main import main
except ImportError:
    print("IMPORT ERROR. Script folder:", HERE)
    print("Folder content:", sorted(os.listdir(HERE)))
    bot_dir = os.path.join(HERE, "bot")
    print("bot/ content:", sorted(os.listdir(bot_dir)) if os.path.isdir(bot_dir) else "bot/ folder is MISSING")
    print("sys.path:", sys.path)
    raise

if __name__ == "__main__":
    sys.exit(main())
