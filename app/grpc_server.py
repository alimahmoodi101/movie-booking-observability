"""
gRPC server for the movie booking app.

A2: this lived in its own container (grpc-service/server.py).
A3: the brief wants every replica to serve BOTH HTTP and gRPC, so it now
runs inside the same process as the FastAPI app (started from main.py on
port 50051). Same code, same database, same business rules as HTTP.

What changed from A2:
- new read-only RPC GetShowtime (test traffic for load balancing)
- request_id: reuse Envoy's x-request-id from the call metadata, so the
  Envoy access log and this log line share one ID
- every response sends back `x-replica` metadata so we (and Envoy's access
  log) can see which replica answered
- metrics have a `replica` label; in-flight is now a real Gauge
- seat holds use BEGIN IMMEDIATE so two replicas can't hold the same seat
- standard gRPC health service, used by Envoy's active health checks
"""
import functools
import os
import time
from concurrent import futures

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

import booking_pb2
import booking_pb2_grpc
import faults
from db import db_cursor
from logging_setup import log, new_request_id, request_id_ctx
from metrics import GRPC_IN_FLIGHT, GRPC_REQUEST_DURATION, GRPC_REQUESTS_TOTAL
from replica import REPLICA_ID

GRPC_PORT = int(os.getenv("GRPC_PORT", "50051"))
HOLD_TTL = 120


def observed(handler):
    """Wraps every RPC with: request ID, replica metadata, metrics, one log line."""
    method = handler.__name__

    @functools.wraps(handler)
    def wrapper(self, request, context):
        metadata = dict(context.invocation_metadata())
        request_id = metadata.get("x-request-id") or new_request_id()
        token = request_id_ctx.set(request_id)
        context.send_initial_metadata((("x-replica", REPLICA_ID), ("x-request-id", request_id)))

        in_flight = GRPC_IN_FLIGHT.labels(replica=REPLICA_ID, method=method)
        in_flight.inc()
        start = time.perf_counter()
        status = "OK"
        try:
            if faults.added_delay_seconds > 0:      # Part D slow-replica fault
                time.sleep(faults.added_delay_seconds)
            response = handler(self, request, context, request_id)
            code = context.code()
            if code is not None:
                status = code.name
            return response
        except Exception as e:
            status = "INTERNAL"
            log("ERROR", "grpc handler exception", error=str(e))
            context.set_code(grpc.StatusCode.INTERNAL)
            context.set_details(str(e))
            return None
        finally:
            duration = time.perf_counter() - start
            in_flight.dec()
            GRPC_REQUESTS_TOTAL.labels(replica=REPLICA_ID, method=method, status=status).inc()
            GRPC_REQUEST_DURATION.labels(replica=REPLICA_ID, method=method).observe(duration)
            log("INFO", "grpc request", interface="grpc", method=method,
                grpc_status=status, duration_ms=round(duration * 1000, 1))
            request_id_ctx.reset(token)

    return wrapper


def _expire_stale_holds(cur, now):
    stale = cur.execute(
        "SELECT id FROM seats WHERE status='held' AND held_at < ?",
        (now - HOLD_TTL,),
    ).fetchall()
    if stale:
        ids = [r["id"] for r in stale]
        placeholders = ",".join("?" for _ in ids)
        cur.execute(
            f"UPDATE seats SET status='free', held_at=NULL, held_by=NULL WHERE id IN ({placeholders})",
            ids,
        )


class BookingServicer(booking_pb2_grpc.BookingServiceServicer):

    @observed
    def HoldSeats(self, request, context, request_id):
        seat_ids = list(request.seat_ids)
        showtime_id = request.showtime_id
        user_id = request.user_id

        with db_cursor(commit=True, immediate=True) as cur:
            now = time.time()
            _expire_stale_holds(cur, now)

            placeholders = ",".join("?" for _ in seat_ids)
            rows = cur.execute(
                f"SELECT id, status FROM seats WHERE showtime_id=? AND id IN ({placeholders})",
                (showtime_id, *seat_ids),
            ).fetchall()

            if not seat_ids or len(rows) != len(seat_ids):
                log("WARNING", "grpc hold failed - seats not found", showtime_id=showtime_id)
                context.set_code(grpc.StatusCode.NOT_FOUND)
                context.set_details("one or more seats not found for this showtime")
                return booking_pb2.HoldResponse()

            unavailable = [r["id"] for r in rows if r["status"] != "free"]
            if unavailable:
                log("WARNING", "grpc hold failed - seats unavailable", seat_ids=unavailable)
                context.set_code(grpc.StatusCode.ALREADY_EXISTS)
                context.set_details(f"seats already held/booked: {unavailable}")
                return booking_pb2.HoldResponse()

            for sid in seat_ids:
                cur.execute(
                    "UPDATE seats SET status='held', held_at=?, held_by=? WHERE id=?",
                    (now, user_id, sid),
                )

        log("INFO", "grpc hold success", seat_ids=seat_ids, user_id=user_id)
        return booking_pb2.HoldResponse(
            held_seat_ids=seat_ids, expires_in_seconds=HOLD_TTL, request_id=request_id,
        )

    @observed
    def GetShowtime(self, request, context, request_id):
        with db_cursor() as cur:
            st = cur.execute("SELECT * FROM showtimes WHERE id=?", (request.showtime_id,)).fetchone()
            if not st:
                context.set_code(grpc.StatusCode.NOT_FOUND)
                context.set_details("showtime not found")
                return booking_pb2.GetShowtimeResponse()
            seats = cur.execute(
                "SELECT id, seat_label, status FROM seats WHERE showtime_id=?", (request.showtime_id,)
            ).fetchall()

        return booking_pb2.GetShowtimeResponse(
            showtime_id=st["id"],
            movie_id=st["movie_id"],
            starts_at=st["starts_at"],
            seats=[booking_pb2.Seat(id=s["id"], seat_label=s["seat_label"], status=s["status"]) for s in seats],
            request_id=request_id,
            replica=REPLICA_ID,
        )


def start_grpc_server() -> grpc.Server:
    """Called once from main.py at startup. Runs in background threads."""
    # 32 worker threads (A2 had 10): more calls can run at the same time,
    # which matters later when one replica is made slow on purpose.
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=32))
    booking_pb2_grpc.add_BookingServiceServicer_to_server(BookingServicer(), server)

    health_servicer = health.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)
    health_servicer.set("", health_pb2.HealthCheckResponse.SERVING)
    health_servicer.set("booking.BookingService", health_pb2.HealthCheckResponse.SERVING)

    server.add_insecure_port(f"[::]:{GRPC_PORT}")
    server.start()
    log("INFO", "grpc server started", port=GRPC_PORT)
    return server