"""Command-line entry point: ``agent <command>`` and ``python -m agent``."""

import argparse
import sys

from agent.config.settings import load_env

load_env()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="power-aiops", description="power-aiops, the Power-Aware AIOps Agent")
    sub = parser.add_subparsers(dest="command")

    bot = sub.add_parser("bot", help="Run the Discord bot")
    bot.set_defaults(func=_run_bot)

    api = sub.add_parser("api", help="Run the HTTP API")
    api.add_argument("--host", default=None)
    api.add_argument("--port", type=int, default=None)
    api.set_defaults(func=_run_api)

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        sys.exit(1)
    return args.func(args)


def _run_bot(_args):
    from agent.bot.client import run_bot

    run_bot()


def _run_api(args):
    import ipaddress

    import uvicorn

    from agent.config.settings import settings

    host = args.host or settings.api_host
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback and not settings.api_key:
        # The API can change the mode and approve actions, and trusts X-Operator as far as the key.
        sys.exit(f"power-aiops api: refusing to listen on {host} without API_KEY. "
                 "Set API_KEY, or set API_HOST=127.0.0.1.")
    uvicorn.run("agent.api:app", host=host, port=args.port or settings.api_port)


if __name__ == "__main__":
    main()
