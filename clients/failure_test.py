"""
Part D experiment 3: failure and recovery, with exact timing.

Sends the SAME fixed-rate traffic as loadgen.py (HTTP + gRPC, 20 req/s each)
for 90 s, and while it runs:
    at t = 20 s   stops replica B      (docker stop movie-booking-app-2)
    at t = 50 s   starts replica B     (docker start movie-booking-app-2)

Every request records the second it was sent, whether it worked, and which
replica answered. At the end it prints a per-second timeline and the key
moments:
    - first and last failed request after B was stopped  -> how long until
      Envoy stopped sending traffic to B (removal time)
    - first request answered by B after it was started     -> recovery time

Usage (from the project folder, with envoy/health-checks.yaml active):
    python clients/failure_test.py --label D3-failure-recovery
"""
import argparse
import asyncio
import collections
import datetime as dt
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import aiohttp
import grpc

import booking_pb2_grpc
from loadgen import TIMEOUT_S, grpc_call, http_call, percentile


async def timed(t0, coro):
    sent = time.perf_counter() - t0
    ok, status, replica, latency = await coro
    return {"t": sent, "ok": ok, "status": status, "replica": replica, "latency": latency}


async def traffic(make_call, rate, duration, t0):
    interval = 1.0 / rate
    tasks = []
    for i in range(int(rate * duration)):
        delay = t0 + i * interval - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        tasks.append(asyncio.create_task(timed(t0, make_call())))
    return await asyncio.gather(*tasks)


async def run_cmd_at(t0, at, cmd, events, name):
    delay = t0 + at - time.perf_counter()
    if delay > 0:
        await asyncio.sleep(delay)
    issued = time.perf_counter() - t0
    proc = await asyncio.create_subprocess_shell(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    await proc.wait()
    done = time.perf_counter() - t0
    events.append({"event": name, "cmd": cmd, "issued_at_s": round(issued, 2), "finished_at_s": round(done, 2),
                   "utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
    print(f"  t={issued:5.1f}s  {name}: {cmd}  (took {done - issued:.1f}s)", flush=True)


def analyse(name, results, stop_at, start_at):
    results.sort(key=lambda r: r["t"])
    fails_after_stop = [r for r in results if not r["ok"] and r["t"] >= stop_at]
    b_after_start = [r for r in results if r["ok"] and r["replica"] == "B" and r["t"] >= start_at]
    b_before_stop = [r for r in results if r["ok"] and r["replica"] == "B" and r["t"] < stop_at]
    lat = sorted(r["latency"] for r in results)
    failures = collections.Counter(r["status"] for r in results if not r["ok"])
    shares = collections.Counter(r["replica"] for r in results if r["ok"])
    ms = lambda v: None if v is None else round(v * 1000, 1)
    out = {
        "interface": name,
        "requests_sent": len(results),
        "successes": sum(r["ok"] for r in results),
        "failures": sum(not r["ok"] for r in results),
        "error_rate_pct": round(100 * sum(not r["ok"] for r in results) / len(results), 2),
        "failures_by_status": dict(failures),
        "client_mean_ms": ms(sum(lat) / len(lat)),
        "client_p95_ms": ms(percentile(lat, 95)),
        "replica_counts": dict(sorted(shares.items())),
        "last_B_success_before_stop_s": round(b_before_stop[-1]["t"], 2) if b_before_stop else None,
        "first_failure_after_stop_s": round(fails_after_stop[0]["t"], 2) if fails_after_stop else None,
        "last_failure_after_stop_s": round(fails_after_stop[-1]["t"], 2) if fails_after_stop else None,
        "first_B_success_after_start_s": round(b_after_start[0]["t"], 2) if b_after_start else None,
    }
    # per-second timeline: how many OK per replica, how many failed
    timeline = collections.defaultdict(lambda: collections.Counter())
    for r in results:
        sec = int(r["t"])
        timeline[sec][r["replica"] if r["ok"] else "FAIL"] += 1
    out["timeline"] = {s: dict(c) for s, c in sorted(timeline.items())}
    return out


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--rate", type=float, default=20)
    ap.add_argument("--duration", type=float, default=90)
    ap.add_argument("--stop-at", type=float, default=20)
    ap.add_argument("--start-at", type=float, default=50)
    ap.add_argument("--stop-cmd", default="docker stop movie-booking-app-2")
    ap.add_argument("--start-cmd", default="docker start movie-booking-app-2")
    ap.add_argument("--http-url", default="http://localhost:8000/showtimes/1")
    ap.add_argument("--grpc-target", default="localhost:50051")
    args = ap.parse_args()

    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S),
                                    connector=aiohttp.TCPConnector(limit=0))
    channel = grpc.aio.insecure_channel(args.grpc_target)
    stub = booking_pb2_grpc.BookingServiceStub(channel)

    events = []
    started_utc = dt.datetime.now(dt.timezone.utc)
    print(f"[{args.label}] {args.rate:g} req/s per interface for {args.duration:g}s; "
          f"stop B at {args.stop_at:g}s, start B at {args.start_at:g}s", flush=True)
    t0 = time.perf_counter()
    http_res, grpc_res, *_ = await asyncio.gather(
        traffic(lambda: http_call(session, args.http_url), args.rate, args.duration, t0),
        traffic(lambda: grpc_call(stub, 1), args.rate, args.duration, t0),
        run_cmd_at(t0, args.stop_at, args.stop_cmd, events, "STOP B"),
        run_cmd_at(t0, args.start_at, args.start_cmd, events, "START B"),
    )
    await session.close()
    await channel.close()

    summaries = [analyse("http", http_res, args.stop_at, args.start_at),
                 analyse("grpc", grpc_res, args.stop_at, args.start_at)]

    for s in summaries:
        print(f"\n== {s['interface'].upper()} ==")
        print(f"  sent / ok / failed      : {s['requests_sent']} / {s['successes']} / {s['failures']}"
              f"  (error rate {s['error_rate_pct']}%)  {s['failures_by_status'] or ''}")
        print(f"  client mean / p95       : {s['client_mean_ms']} / {s['client_p95_ms']} ms")
        print(f"  replica counts          : {s['replica_counts']}")
        print(f"  B stopped at            : {args.stop_at:g}s")
        print(f"  failures seen           : {s['first_failure_after_stop_s']}s -> {s['last_failure_after_stop_s']}s")
        print(f"  B started at            : {args.start_at:g}s")
        print(f"  first answer from B     : {s['first_B_success_after_start_s']}s")
        print("  timeline (second: OK per replica / FAIL):")
        line = []
        for sec, c in s["timeline"].items():
            if args.stop_at - 2 <= sec <= args.stop_at + 12 or args.start_at - 2 <= sec <= args.start_at + 15:
                line.append(f"    {sec:3d}s  " + "  ".join(f"{k}:{v}" for k, v in sorted(c.items())))
        print("\n".join(line))

    os.makedirs("results", exist_ok=True)
    path = os.path.join("results", f"{args.label}.json")
    with open(path, "w") as f:
        json.dump({"label": args.label, "started_at_utc": started_utc.isoformat(timespec="seconds"),
                   "settings": vars(args), "events": events, "runs": summaries}, f, indent=2)
    print(f"\nsaved {path}")


if __name__ == "__main__":
    asyncio.run(main())