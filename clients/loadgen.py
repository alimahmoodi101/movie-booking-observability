"""
Fixed-rate load generator for A3 (Parts B, C, D).

"Open loop": requests are sent on a fixed timetable (e.g. every 50 ms for
20 req/s) WITHOUT waiting for the previous response. If a replica gets slow,
we keep sending at the same rate - just like real users, who don't wait for
each other. (A "closed loop" client waits for each answer before sending the
next one, so a slow server silently lowers the rate and hides the problem.)

No retries, no circuit breaker (the brief says to disable them during tests).
Each request has a 5 s timeout; a timeout counts as a failure.

Usage (from the project folder):
    python clients/loadgen.py --label baseline-a-only
    python clients/loadgen.py --label rr --rate 20 --duration 60
    python clients/loadgen.py --label rr-http --interface http

Test traffic:
    HTTP: GET  /showtimes/1             (read-only)
    gRPC: GetShowtime(showtime_id=1)   (read-only, one connection to Envoy)

At the end it prints, per interface: target rate, achieved rate, requests
sent, successes, failures (by status), client mean/p50/p95/max, and how many
responses came from each replica. It also saves the same summary as JSON in
results/<label>.json, including the exact start/end time (UTC) so the run
can be checked against Envoy's access logs for the same time range.
"""
import argparse
import asyncio
import collections
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # generated gRPC stubs live here

import aiohttp
import grpc

import booking_pb2
import booking_pb2_grpc

TIMEOUT_S = 5.0


# ---------- one request each, returns (ok, status, replica, latency_s) ----------

async def http_call(session: aiohttp.ClientSession, url: str):
    start = time.perf_counter()
    try:
        async with session.get(url) as resp:
            await resp.read()
            latency = time.perf_counter() - start
            return resp.status == 200, str(resp.status), resp.headers.get("X-Replica", "-"), latency
    except asyncio.TimeoutError:
        return False, "timeout", "-", time.perf_counter() - start
    except aiohttp.ClientError as e:
        return False, type(e).__name__, "-", time.perf_counter() - start


async def grpc_call(stub, showtime_id: int):
    start = time.perf_counter()
    try:
        resp = await stub.GetShowtime(booking_pb2.GetShowtimeRequest(showtime_id=showtime_id),
                                      timeout=TIMEOUT_S)
        return True, "OK", resp.replica, time.perf_counter() - start
    except grpc.aio.AioRpcError as e:
        return False, e.code().name, "-", time.perf_counter() - start


# ---------- the fixed-rate timetable ----------

async def run_fixed_rate(name: str, make_call, rate: float, duration: float):
    """Fire make_call() at exactly `rate` per second for `duration` seconds,
    without waiting for responses. Returns per-request results + timing."""
    total = int(rate * duration)
    interval = 1.0 / rate
    tasks = []
    t0 = time.perf_counter()
    started_at = dt.datetime.now(dt.timezone.utc)

    for i in range(total):
        send_at = t0 + i * interval
        delay = send_at - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        tasks.append(asyncio.create_task(make_call()))   # fire, don't wait

    send_seconds = time.perf_counter() - t0
    results = await asyncio.gather(*tasks)               # now collect the answers
    ended_at = dt.datetime.now(dt.timezone.utc)
    return name, results, started_at, ended_at, send_seconds


def percentile(sorted_values, p):
    if not sorted_values:
        return None
    k = max(0, min(len(sorted_values) - 1, round(p / 100 * len(sorted_values) + 0.5) - 1))
    return sorted_values[k]


def summarise(name, results, started_at, ended_at, send_seconds, rate, duration):
    sent = len(results)
    ok_latencies = sorted(r[3] for r in results if r[0])
    all_latencies = sorted(r[3] for r in results)
    failures = collections.Counter(r[1] for r in results if not r[0])
    replicas = collections.Counter(r[2] for r in results if r[0])
    ms = lambda v: None if v is None else round(v * 1000, 1)
    return {
        "interface": name,
        "target_rps": rate,
        "duration_s": duration,
        "achieved_send_rps": round(sent / send_seconds, 2) if send_seconds else None,
        "requests_sent": sent,
        "successes": len(ok_latencies),
        "failures": sum(failures.values()),
        "error_rate_pct": round(100 * sum(failures.values()) / sent, 2) if sent else 0,
        "failures_by_status": dict(failures),
        # client-side latency, measured from send to full response, all requests
        "client_mean_ms": ms(sum(all_latencies) / len(all_latencies)) if all_latencies else None,
        "client_p50_ms": ms(percentile(all_latencies, 50)),
        "client_p95_ms": ms(percentile(all_latencies, 95)),
        "client_max_ms": ms(all_latencies[-1] if all_latencies else None),
        "replica_counts": dict(sorted(replicas.items())),
        "replica_share_pct": {k: round(100 * v / len(ok_latencies), 1)
                              for k, v in sorted(replicas.items())} if ok_latencies else {},
        "started_at_utc": started_at.isoformat(timespec="seconds"),
        "ended_at_utc": ended_at.isoformat(timespec="seconds"),
    }


async def main():
    ap = argparse.ArgumentParser(description="Fixed-rate (open-loop) load generator")
    ap.add_argument("--label", required=True, help="name of this run, e.g. baseline-a-only")
    ap.add_argument("--interface", choices=["http", "grpc", "both"], default="both")
    ap.add_argument("--rate", type=float, default=20, help="requests per second, per interface")
    ap.add_argument("--duration", type=float, default=60, help="seconds")
    ap.add_argument("--http-url", default="http://localhost:8000/showtimes/1")
    ap.add_argument("--grpc-target", default="localhost:50051")
    args = ap.parse_args()

    jobs = []
    session = channel = None

    if args.interface in ("http", "both"):
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S),
                                        connector=aiohttp.TCPConnector(limit=0))
        jobs.append(run_fixed_rate("http", lambda: http_call(session, args.http_url),
                                   args.rate, args.duration))

    if args.interface in ("grpc", "both"):
        channel = grpc.aio.insecure_channel(args.grpc_target)   # ONE connection to Envoy
        stub = booking_pb2_grpc.BookingServiceStub(channel)
        jobs.append(run_fixed_rate("grpc", lambda: grpc_call(stub, 1), args.rate, args.duration))

    print(f"[{args.label}] sending {args.rate:g} req/s for {args.duration:g}s "
          f"({args.interface}) ...", flush=True)
    outcomes = await asyncio.gather(*jobs)

    if session:
        await session.close()
    if channel:
        await channel.close()

    summaries = [summarise(*o, args.rate, args.duration) for o in outcomes]

    for s in summaries:
        shares = ", ".join(f"{k} {v}%" for k, v in s["replica_share_pct"].items()) or "-"
        print(f"\n== {s['interface'].upper()} ==")
        print(f"  target / achieved send rate : {s['target_rps']:g} / {s['achieved_send_rps']} req/s")
        print(f"  sent / ok / failed          : {s['requests_sent']} / {s['successes']} / {s['failures']}"
              f"  (error rate {s['error_rate_pct']}%)")
        if s["failures_by_status"]:
            print(f"  failures by status          : {s['failures_by_status']}")
        print(f"  client mean / p50 / p95 / max : {s['client_mean_ms']} / {s['client_p50_ms']} / "
              f"{s['client_p95_ms']} / {s['client_max_ms']} ms")
        print(f"  replica shares              : {shares}")
        print(f"  time range (UTC)            : {s['started_at_utc']} -> {s['ended_at_utc']}")

    os.makedirs("results", exist_ok=True)
    path = os.path.join("results", f"{args.label}.json")
    with open(path, "w") as f:
        json.dump({"label": args.label, "runs": summaries}, f, indent=2)
    print(f"\nsaved {path}")


if __name__ == "__main__":
    asyncio.run(main())