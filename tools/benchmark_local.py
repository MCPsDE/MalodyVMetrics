"""Opt-in, one-shot benchmarks without displaying response or command payloads."""

from __future__ import annotations

import argparse
import ipaddress
import json
import subprocess
import sys
import time
from typing import BinaryIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def loopback_url(base_url: str, path: str) -> str:
    base = urlsplit(base_url)
    if base.scheme not in {"http", "https"} or not base.hostname:
        raise ValueError("Base URL must use HTTP or HTTPS on a loopback address.")
    if base.username is not None or base.password is not None:
        raise ValueError("Base URL must not contain credentials.")
    if base.path not in {"", "/"} or base.query or base.fragment:
        raise ValueError("Base URL must contain only the scheme, host, and optional port.")
    host = "127.0.0.1" if base.hostname == "localhost" else base.hostname
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError("HTTP checks are restricted to loopback addresses.")
    if not path.startswith("/") or path.startswith("//") or "#" in path:
        raise ValueError("GET path must start with a single / and have no fragment.")
    authority = f"[{host}]" if ":" in host else host
    if base.port is not None:
        authority += f":{base.port}"
    return urlunsplit((base.scheme, authority, "", "", "")) + path


def count_bytes(stream: BinaryIO) -> int:
    return sum(len(chunk) for chunk in iter(lambda: stream.read(64 * 1024), b""))


def benchmark_get(url: str) -> int:
    opener = build_opener(ProxyHandler({}), NoRedirect())
    started = time.perf_counter()
    try:
        response = opener.open(Request(url, method="GET"))
    except HTTPError as error:
        response = error
    with response:
        status = response.code
        response_bytes = count_bytes(response)
    print(json.dumps({
        "mode": "http",
        "elapsed_seconds": round(time.perf_counter() - started, 6),
        "status": status,
        "response_bytes": response_bytes,
    }))
    return 0 if 200 <= status < 300 else 1


def benchmark_command(command: list[str]) -> int:
    started = time.perf_counter()
    with subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, shell=False,
    ) as process:
        try:
            with process.stdout:
                output_bytes = count_bytes(process.stdout)
            exit_code = process.wait()
        except KeyboardInterrupt:
            process.terminate()
            raise
    print(json.dumps({
        "mode": "command",
        "elapsed_seconds": round(time.perf_counter() - started, 6),
        "exit_code": exit_code,
        "output_bytes": output_bytes,
    }))
    return 0 if exit_code == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure one explicit GET or temporary-fixture command. "
        "No arguments performs no work. Payloads are counted, never printed.",
        epilog="Examples:\n"
        "  python tools/benchmark_local.py --get /api/health\n"
        "  python tools/benchmark_local.py --base-url http://[::1]:8010 --get /api/jobs?limit=20\n"
        "  python tools/benchmark_local.py --command python path/to/temporary_fixture.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--get", metavar="PATH", help="Request this API path once; no redirects.")
    mode.add_argument(
        "--command", nargs=argparse.REMAINDER, metavar="ARG",
        help="Run a caller-provided temporary-fixture command once, without a shell. Must be last.",
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8010", help="Loopback API origin.")
    args = parser.parse_args(argv)
    if args.get is None and args.command is None:
        parser.print_help()
        return 0
    if args.command == []:
        parser.error("--command requires an executable and optional arguments.")
    if args.get is not None:
        try:
            url = loopback_url(args.base_url, args.get)
        except ValueError as error:
            parser.error(str(error))
    try:
        return benchmark_get(url) if args.get is not None else benchmark_command(args.command)
    except (OSError, URLError, ValueError) as error:
        print(f"Benchmark failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Benchmark interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
