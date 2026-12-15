"""Run the bot with:  python -m kagari"""

import logging
import sys

import discord
from dotenv import load_dotenv

from kagari.bot import KagariBot
from kagari.config import ConfigError, load_settings


def main() -> None:
    load_dotenv()
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )
    bot = KagariBot(settings)
    # log_handler=None: logging is already set up above, so discord.py must not configure it again.
    try:
        bot.run(settings.token, log_handler=None)
    except discord.LoginFailure as exc:
        # One clear line instead of a long traceback. The token itself is never printed.
        print(
            "Login failed: Discord rejected the bot token (Improper token). Check DISCORD_TOKEN "
            "in .env, or press Reset Token in the Developer Portal and paste the new one.",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
