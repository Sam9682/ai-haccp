#!/usr/bin/env python3
"""Load test for the MCP server (Req 26.1, 26.8).

Sends concurrent ``tools/call`` requests to ``POST /mcp`` and reports the 95th-percentile
latency per tool and overall. ``export_register`` is excluded from the target (Req 26.1).
Exits 1 when the overall p95 is at or above the target (default 500 ms), 2 on usage errors.

Usage:
  MCP_ACCESS_TOKEN=<bearer access token> python3 scripts/load_test.py \\
      --url http://localhost:8001/mcp --concurrency 8 --requests 400

Use a token for a test tenant. Only read-only tools are called by default, so the run
creates no records. Run it against the target MVP size (2 to 4 vCPU, 8 GB) to validate it (Req 26.8).
Standard library only.
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Sequence, Tuple

TARGET_P95_MS = 500.0
EXCLUDED_TOOLS = frozenset({"export_register"})
DEFAULT_TOOLS = ("get_user_context", "list_establishments", "get_daily_status")


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile, ``q`` in (0, 100]. Raises ValueError on empty input."""
    if not values:
        raise ValueError("no samples")
    if not 0 < q <= 100:
        raise ValueError("q must be in (0, 100]")
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100.0 * len(ordered)))
    return ordered[rank - 1]


def build_call(tool: str, request_id: int, arguments: Optional[dict] = None) -> bytes:
    return json.dumps({
        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments or {}},
    }).encode("utf-8")


def call_tool(url: str, token: str, tool: str, request_id: int, timeout: float) -> Tuple[float, bool]:
    """Return (elapsed milliseconds, success). A JSON-RPC error or tool error counts as failure."""
    req = urllib.request.Request(
        url, data=build_call(tool, request_id), method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    start = time.perf_counter()
    ok = False
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
            result = body.get("result") or {}
            ok = resp.status == 200 and "error" not in body and not result.get("isError", False)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        ok = False
    return (time.perf_counter() - start) * 1000.0, ok


def summarize(samples: Dict[str, List[float]]) -> Tuple[Dict[str, float], float]:
    per_tool = {t: percentile(v, 95) for t, v in samples.items() if v}
    everything = [x for v in samples.values() for x in v]
    return per_tool, percentile(everything, 95)


def run(url: str, token: str, tools: Sequence[str], total: int, concurrency: int,
        timeout: float, warmup: int) -> Tuple[Dict[str, List[float]], int]:
    cycle = itertools.cycle(tools)
    counter = itertools.count(1)
    lock = threading.Lock()
    samples: Dict[str, List[float]] = {t: [] for t in tools}
    failures = 0

    def worker(_: int) -> None:
        nonlocal failures
        with lock:
            tool, rid = next(cycle), next(counter)
        elapsed, ok = call_tool(url, token, tool, rid, timeout)
        with lock:
            if ok:
                if rid > warmup:
                    samples[tool].append(elapsed)
            else:
                failures += 1

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(worker, range(total + warmup)))
    return samples, failures


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=os.environ.get("MCP_URL", "http://localhost:8001/mcp"))
    p.add_argument("--tools", default=",".join(DEFAULT_TOOLS), help="comma-separated tool names")
    p.add_argument("--requests", type=int, default=400, help="measured requests")
    p.add_argument("--warmup", type=int, default=20, help="unmeasured requests sent first")
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument("--timeout", type=float, default=10.0, help="per-request timeout in seconds")
    p.add_argument("--target-ms", type=float, default=TARGET_P95_MS)
    args = p.parse_args(argv)

    token = os.environ.get("MCP_ACCESS_TOKEN", "")
    if not token:
        print("MCP_ACCESS_TOKEN is not set", file=sys.stderr)
        return 2
    tools = [t.strip() for t in args.tools.split(",") if t.strip()]
    excluded = [t for t in tools if t in EXCLUDED_TOOLS]
    tools = [t for t in tools if t not in EXCLUDED_TOOLS]
    if excluded:
        print(f"ignoring {', '.join(excluded)}: excluded from the latency target", file=sys.stderr)
    if not tools or args.requests < 1 or args.concurrency < 1:
        print("need at least one tool, one request and one worker", file=sys.stderr)
        return 2

    samples, failures = run(args.url, token, tools, args.requests, args.concurrency,
                            args.timeout, max(0, args.warmup))
    if not any(samples.values()):
        print(f"no successful call ({failures} failures)", file=sys.stderr)
        return 1
    per_tool, overall = summarize(samples)
    for tool, value in sorted(per_tool.items()):
        print(f"{tool:<28} n={len(samples[tool]):<5} p95={value:8.1f} ms")
    verdict = "PASS" if overall < args.target_ms and failures == 0 else "FAIL"
    print(f"overall p95={overall:.1f} ms (target < {args.target_ms:.0f} ms), failures={failures}: {verdict}")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
