"""CLI: ``python -m homelab_control_plane serve|agent``. Both bind loopback only."""
from __future__ import annotations

import argparse
import logging
import sys

from .config import DEFAULT_AGENT_ADDRESS, MODES, ConfigError, Settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m homelab_control_plane")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the dashboard on 127.0.0.1")
    serve.add_argument("--mode", choices=MODES, default=None,
                       help="demo = bundled sample JSON (default); live = operator sources")
    serve.add_argument("--port", type=int, default=None)
    agent = sub.add_parser("agent", help="run the read-only gRPC lab agent on loopback")
    agent.add_argument("--address", default=DEFAULT_AGENT_ADDRESS)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    try:
        if args.command == "agent":
            from .agent import serve as serve_agent
            serve_agent(args.address)
            return 0
        settings = Settings.from_env(mode=args.mode, port=args.port)
    except (ConfigError, ValueError) as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    import uvicorn
    from .web import create_app
    banner = "DEMO MODE: bundled sample data, not live infrastructure" \
        if settings.mode == "demo" else "LIVE MODE: read-only operator sources"
    print(f"{banner}\ndashboard on http://127.0.0.1:{settings.port}/ (Ctrl-C to stop)", flush=True)
    uvicorn.run(create_app(settings), host="127.0.0.1", port=settings.port,
                proxy_headers=False, server_header=False, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
