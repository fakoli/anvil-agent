"""CLI for running and validating the standalone Anvil Agent gateway and router."""

from __future__ import annotations

import argparse
import json
import shutil
import sys

from . import router, service


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anvil-agent-server",
        description="Run or validate the standalone Anvil Agent gateway (including MCP memomind_glasses) and real-time STT/LLM router.",
    )
    top = parser.add_subparsers(dest="component", required=True, metavar="{agent,router}")

    agent_p = top.add_parser("agent", help="Anvil Agent gateway and MCP memomind_glasses bridge")
    agent_sub = agent_p.add_subparsers(dest="action", required=True, metavar="{run,validate}")
    for action, help_text in (
        ("run", "run the Anvil Agent gateway in the foreground"),
        ("validate", "validate agent.toml offline without binding"),
    ):
        ap = agent_sub.add_parser(action, help=help_text)
        ap.add_argument("--config", metavar="PATH", help="Path to agent.toml (defaults to $ANVIL_AGENT_CONFIG)")

    router_p = top.add_parser("router", help="Real-time STT and LLM capability router")
    router_sub = router_p.add_subparsers(dest="action", required=True, metavar="{run,validate}")
    for action, help_text in (
        ("run", "run the real-time router in the foreground"),
        ("validate", "validate router.toml offline without binding"),
    ):
        rp = router_sub.add_parser(action, help=help_text)
        rp.add_argument("--config", required=True, metavar="PATH", help="Path to router.toml")

    return parser


def _run_agent(args) -> int:
    try:
        config = service.load_config(args.config)
    except service.ConfigError as exc:
        print(f"agent {args.action}: {exc}", file=sys.stderr)
        return 2
    if args.action == "validate":
        summary = service.config_summary(config)
        summary["ffmpeg"] = shutil.which("ffmpeg") is not None
        print("agent validate: " + json.dumps(summary, sort_keys=True))
        return 0
    if shutil.which("ffmpeg") is None:
        print("agent run: ffmpeg is required to decode Ogg Opus recordings", file=sys.stderr)
        return 2
    try:
        server = service.make_server(config)
    except (OSError, service.ConfigError) as exc:
        print(f"agent run: cannot start ({exc})", file=sys.stderr)
        return 1
    print(f"agent run: listening on http://{server.server_address[0]}:{server.server_address[1]}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _run_router(args) -> int:
    try:
        config = router.load_router_config(args.config)
    except router.RouterConfigError as exc:
        print(f"router {args.action}: {exc}", file=sys.stderr)
        return 2
    if args.action == "validate":
        print("router validate: " + json.dumps(router.router_config_summary(config), sort_keys=True))
        return 0
    try:
        server = router.make_router_server(config)
    except (OSError, router.RouterConfigError) as exc:
        print(f"router run: cannot start ({exc})", file=sys.stderr)
        return 1
    print(f"router run: listening on http://{server.server_address[0]}:{server.server_address[1]}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.component == "agent":
        return _run_agent(args)
    return _run_router(args)


if __name__ == "__main__":
    raise SystemExit(main())
