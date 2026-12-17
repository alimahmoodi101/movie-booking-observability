import time
import asyncio
import random
import os
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

import faults
from db import init_db, db_cursor
from metrics import (
    BOOKINGS_TOTAL,
    BOOKING_FAILURES_TOTAL,
    CANCELLATIONS_TOTAL,
    SEATS_HELD_CURRENT,
    HTTP_REQUESTS_TOTAL,
    HTTP_REQUEST_DURATION,
    HTTP_IN_FLIGHT,
    PAYMENT_DURATION_HISTOGRAM,
    PAYMENT_DURATION_SUMMARY,
    DEMO_REQUESTS_TOTAL,
)
from logging_setup import setup_logging, new_request_id, request_id_ctx, log
from replica import REPLICA_ID
from grpc_server import start_grpc_server

HOLD_TTL_SECONDS = 120

# --- Fault injection controls for Part E.1 (reproduce a problem) ---
# When enabled, every Nth confirm request gets an extra artificial delay
# added to the payment step, simulating a slow payment provider.
FAULT_ENABLED = os.getenv("FAULT_ENABLED", "false").lower() == "true"
FAULT_EVERY_N = int(os.getenv("FAULT_EVERY_N", "5"))
FAULT_DELAY_SECONDS = float(os.getenv("FAULT_DELAY_SECONDS", "0.5"))
_confirm_call_count = 0

setup_logging()
app = FastAPI(title="Movie Booking API")


def client_ip(request: Request) -> str:
    """A3: behind Envoy, the connection always comes from Envoy's IP, which
    would put every user into ONE rate-limit bucket. Envoy adds the real
    client IP in the X-Forwarded-For header, so we use that when present."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return get_remote_address(request)


# Rate limit counters are kept in this replica's memory (same as A2).
# With 3 replicas each one counts separately - see the A3 report.
limiter = Limiter(key_func=client_ip)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


def _count_held_seats() -> int:
    with db_cursor() as cur:
        return cur.execute("SELECT COUNT(*) c FROM seats WHERE status='held'").fetchone()["c"]


@app.on_event("startup")
async def on_startup():
    init_db()
    # A3: gauge is read from the shared DB at scrape time (was in-memory +/-)
    SEATS_HELD_CURRENT.set_function(_count_held_seats)
    # A3: gRPC runs in this same process, so each replica serves HTTP + gRPC
    app.state.grpc_server = start_grpc_server()
    log("INFO", "app started", fault_enabled=FAULT_ENABLED)
    asyncio.create_task(_hold_expiry_loop())


async def _hold_expiry_loop():
    """Background task: releases expired seat holds every 15s, independent
    of incoming traffic, so the seats_held_current gauge stays accurate."""
    while True:
        await asyncio.sleep(15)
        try:
            with db_cursor(commit=True) as cur:
                _expire_stale_holds(cur, time.time())
        except Exception as e:
            log("ERROR", "hold expiry loop failed", error=str(e))


# Paths that are not application traffic: Prometheus scrapes and Envoy
# health checks. Not counted in request metrics, not logged, never delayed.
_INFRA_PATHS = {"/metrics", "/healthz"}


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    if request.url.path in _INFRA_PATHS:
        return await call_next(request)

    # A3: reuse Envoy's request ID so Envoy's log and ours can be joined
    rid = request.headers.get("x-request-id") or new_request_id()
    token = request_id_ctx.set(rid)
    in_flight = HTTP_IN_FLIGHT.labels(replica=REPLICA_ID)
    in_flight.inc()
    start = time.perf_counter()
    status = 500
    try:
        if faults.added_delay_seconds > 0:          # Part D slow-replica fault
            await asyncio.sleep(faults.added_delay_seconds)
        response = await call_next(request)
        status = response.status_code
    finally:
        duration = time.perf_counter() - start
        in_flight.dec()
        # route TEMPLATE, e.g. /bookings/{booking_id}/cancel - never the real ID
        route = request.scope.get("route")
        endpoint = route.path if route is not None else "unmatched"
        HTTP_REQUESTS_TOTAL.labels(replica=REPLICA_ID, endpoint=endpoint,
                                   method=request.method, status=str(status)).inc()
        HTTP_REQUEST_DURATION.labels(replica=REPLICA_ID, endpoint=endpoint,
                                     method=request.method).observe(duration)
        log("INFO", "http request", interface="http", method=request.method,
            endpoint=endpoint, status=status, duration_ms=round(duration * 1000, 1))
        request_id_ctx.reset(token)
    response.headers["X-Request-ID"] = rid
    response.headers["X-Replica"] = REPLICA_ID
    return response


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/healthz")
def healthz():
    return {"status": "ok", "replica": REPLICA_ID}


# ---------- A3 Part D: slow-replica switch ----------
# Only meant to be called from inside the container (see admin.py).

@app.post("/admin/delay")
def set_delay(seconds: float = 0.0):
    if seconds < 0 or seconds > 10:
        raise HTTPException(400, "seconds must be between 0 and 10")
    faults.added_delay_seconds = seconds
    log("WARNING", "added delay changed", added_delay_seconds=seconds)
    return {"replica": REPLICA_ID, "added_delay_seconds": seconds}


# ---------- Browsing ----------

@app.get("/movies")
def list_movies():
    with db_cursor() as cur:
        rows = cur.execute("SELECT id, title FROM movies").fetchall()
        return [dict(r) for r in rows]


@app.get("/showtimes/{showtime_id}")
def get_showtime(showtime_id: int):
    with db_cursor() as cur:
        st = cur.execute("SELECT * FROM showtimes WHERE id=?", (showtime_id,)).fetchone()
        if not st:
            raise HTTPException(404, "showtime not found")
        seats = cur.execute(
            "SELECT id, seat_label, status FROM seats WHERE showtime_id=?", (showtime_id,)
        ).fetchall()
        return {"showtime": dict(st), "seats": [dict(s) for s in seats]}


# ---------- Holding seats ----------

class HoldRequest(BaseModel):
    seat_ids: list[int]
    user_id: str


@app.post("/showtimes/{showtime_id}/hold")
@limiter.limit("5/minute")
def hold_seats(showtime_id: int, req: HoldRequest, request: Request):
    now = time.time()
    # A3: immediate=True -> no other replica can check/hold seats until we finish
    with db_cursor(commit=True, immediate=True) as cur:
        _expire_stale_holds(cur, now)

        placeholders = ",".join("?" for _ in req.seat_ids)
        rows = cur.execute(
            f"SELECT id, status FROM seats WHERE showtime_id=? AND id IN ({placeholders})",
            (showtime_id, *req.seat_ids),
        ).fetchall()

        if len(rows) != len(req.seat_ids):
            BOOKING_FAILURES_TOTAL.labels(reason="invalid_seat").inc()
            raise HTTPException(400, "one or more seats not found")

        unavailable = [r["id"] for r in rows if r["status"] != "free"]
        if unavailable:
            BOOKING_FAILURES_TOTAL.labels(reason="sold_out").inc()
            log("WARNING", "seat hold failed - sold out", showtime_id=showtime_id, seat_ids=unavailable)
            raise HTTPException(409, f"seats already held/booked: {unavailable}")

        for sid in req.seat_ids:
            cur.execute(
                "UPDATE seats SET status='held', held_at=?, held_by=? WHERE id=?",
                (now, req.user_id, sid),
            )
        log("INFO", "seats held", showtime_id=showtime_id, seat_ids=req.seat_ids, user_id=req.user_id)
        return {"held_seat_ids": req.seat_ids, "expires_in_seconds": HOLD_TTL_SECONDS}

def _expire_stale_holds(cur, now):
    """Release holds older than HOLD_TTL_SECONDS. Called opportunistically
    on requests, and also by the background task above."""
    stale = cur.execute(
        "SELECT id FROM seats WHERE status='held' AND held_at < ?",
        (now - HOLD_TTL_SECONDS,),
    ).fetchall()
    if stale:
        ids = [r["id"] for r in stale]
        placeholders = ",".join("?" for _ in ids)
        cur.execute(f"UPDATE seats SET status='free', held_at=NULL, held_by=NULL WHERE id IN ({placeholders})", ids)
        log("INFO", "seat holds expired", seat_ids=ids)


# ---------- Confirming a booking (this is where we inject the payment fault) ----------

class ConfirmRequest(BaseModel):
    showtime_id: int
    seat_ids: list[int]
    user_id: str


async def _mock_payment() -> float:
    """Simulate a payment provider call. Returns the duration actually taken."""
    global _confirm_call_count
    _confirm_call_count += 1

    base_delay = random.uniform(0.05, 0.2)
    extra_delay = 0.0
    if FAULT_ENABLED and _confirm_call_count % FAULT_EVERY_N == 0:
        extra_delay = FAULT_DELAY_SECONDS

    total_delay = base_delay + extra_delay
    await asyncio.sleep(total_delay)
    return total_delay


@app.post("/bookings/confirm")
async def confirm_booking(req: ConfirmRequest):
    with db_cursor(commit=True) as cur:
        placeholders = ",".join("?" for _ in req.seat_ids)
        rows = cur.execute(
            f"SELECT id, status, held_by FROM seats WHERE showtime_id=? AND id IN ({placeholders})",
            (req.showtime_id, *req.seat_ids),
        ).fetchall()

        bad = [r["id"] for r in rows if r["status"] != "held" or r["held_by"] != req.user_id]
        if bad:
            BOOKING_FAILURES_TOTAL.labels(reason="hold_expired").inc()
            log("WARNING", "confirm failed - hold expired or not owned", seat_ids=bad, user_id=req.user_id)
            raise HTTPException(409, f"seats not held by you or hold expired: {bad}")

    # Payment happens outside the DB transaction
    payment_start = time.time()
    with PAYMENT_DURATION_HISTOGRAM.time():
        with PAYMENT_DURATION_SUMMARY.time():
            actual_delay = await _mock_payment()
    payment_duration = time.time() - payment_start

    # Simple mock failure mode: payment "fails" occasionally at random
    if random.random() < 0.02:
        BOOKING_FAILURES_TOTAL.labels(reason="payment_failed").inc()
        log("ERROR", "payment failed", showtime_id=req.showtime_id, seat_ids=req.seat_ids, user_id=req.user_id)
        raise HTTPException(402, "payment failed, please try again")

    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO bookings (showtime_id, user_id, seat_ids, status, created_at) VALUES (?, ?, ?, 'confirmed', ?)",
            (req.showtime_id, req.user_id, ",".join(map(str, req.seat_ids)), time.time()),
        )
        booking_id = cur.lastrowid
        placeholders = ",".join("?" for _ in req.seat_ids)
        cur.execute(f"UPDATE seats SET status='booked' WHERE id IN ({placeholders})", req.seat_ids)

    BOOKINGS_TOTAL.labels(showtime_id=str(req.showtime_id)).inc()
    log(
        "INFO",
        "booking confirmed",
        booking_id=booking_id,
        showtime_id=req.showtime_id,
        seat_ids=req.seat_ids,
        user_id=req.user_id,
        payment_duration_seconds=round(payment_duration, 3),
    )
    return {"booking_id": booking_id, "status": "confirmed", "payment_duration_seconds": round(payment_duration, 3)}


# ---------- Cancelling ----------

@app.post("/bookings/{booking_id}/cancel")
def cancel_booking(booking_id: int):
    with db_cursor(commit=True) as cur:
        booking = cur.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
        if not booking:
            raise HTTPException(404, "booking not found")
        if booking["status"] == "cancelled":
            # Idempotent: already cancelled, return same result safely
            return {"booking_id": booking_id, "status": "cancelled", "idempotent": True}

        seat_ids = [int(x) for x in booking["seat_ids"].split(",")]
        placeholders = ",".join("?" for _ in seat_ids)
        cur.execute(f"UPDATE seats SET status='free', held_at=NULL, held_by=NULL WHERE id IN ({placeholders})", seat_ids)
        cur.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (booking_id,))

    CANCELLATIONS_TOTAL.labels(showtime_id=str(booking["showtime_id"])).inc()
    log("INFO", "booking cancelled", booking_id=booking_id, showtime_id=booking["showtime_id"], seat_ids=seat_ids)
    return {"booking_id": booking_id, "status": "cancelled", "idempotent": False}


# ---------- Part E.2: cardinality explosion demo endpoint ----------

@app.post("/demo/cardinality-bad")
def demo_cardinality_bad():
    """Each call creates a NEW label value (request_id) -> new time series.
    Use this to demonstrate cardinality explosion, then stop at ~100 calls."""
    rid = new_request_id()
    DEMO_REQUESTS_TOTAL.labels(request_id=rid).inc()
    return {"request_id": rid}