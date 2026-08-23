from bot.pipeline import run , seed , register , UnknownSourceError
from bot.health import send_health
import sys

if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else None
    if command == "seed":
        seed()
    elif command == "register":
        register()
    elif command == "health":
        send_health()
    elif command is None:
        run()
    else:
        # Any other argument names a source to run on its own: `main.py workday`.
        # An unrecognised name exits non-zero rather than fetching nothing, so a
        # typo'd cron entry fails loudly instead of looking like a quiet pass.
        try:
            run(only={command})
        except UnknownSourceError as e:
            print(f"error: {e}", file=sys.stderr)
            sys.exit(1)
