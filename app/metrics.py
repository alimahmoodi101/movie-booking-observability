"""
Prometheus metrics for the movie booking app.

A1 metrics (business + four metric types) are kept as they were, except
seats_held_current (see below).

A3 changes, so the dashboard can compare replicas:
- every request metric has a `replica` label (A, B or C - only 3 values)
- HTTP requests are labelled with the route TEMPLATE (/showtimes/{showtime_id}),
  never the real path, so booking/showtime IDs never become label values
- new: http_requests_total (with status), http_in_flight_requests,
       grpc_in_flight_requests (a real Gauge - goes up and down)
- the gRPC metrics now live here too, because gRPC will run in the same
  process as HTTP (Step 7), so one /metrics page per replica shows both.
"""
from prometheus_client import Counter, Gauge, Histogram, Summary

from replica import REPLICA_ID

# ---- Replica identity ----
REPLICA_INFO = Gauge(
    "app_replica_info",
    "Always 1. Shows which replica this /metrics page belongs to",
    ["replica"],
)
REPLICA_INFO.labels(replica=REPLICA_ID).set(1)

# ---- Business metrics (Counters) - unchanged from A1 ----
BOOKINGS_TOTAL = Counter(
    "bookings_total",
    "Total number of confirmed bookings",
    ["showtime_id"],
)

BOOKING_FAILURES_TOTAL = Counter(
    "booking_failures_total",
    "Total number of failed booking attempts",
    ["reason"],  # e.g. sold_out, hold_expired, payment_failed
)

CANCELLATIONS_TOTAL = Counter(
    "cancellations_total",
    "Total number of cancelled bookings",
    ["showtime_id"],
)

# ---- Business metric (Gauge) ----
# A3: this used to be inc()/dec() in memory. With three replicas each copy
# would only see its own holds, so now every replica reads the real number
# from the shared database when Prometheus scrapes it (set up in main.py).
SEATS_HELD_CURRENT = Gauge(
    "seats_held_current",
    "Number of seats currently held, read from the shared database at scrape time",
)

# ---- HTTP request metrics (A3: per replica) ----
_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.75, 1.0, 2.5, 5.0)

HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "HTTP requests handled by this replica",
    ["replica", "endpoint", "method", "status"],
)

HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "Server-side duration of HTTP requests in seconds",
    ["replica", "endpoint", "method"],
    buckets=_LATENCY_BUCKETS,
)

HTTP_IN_FLIGHT = Gauge(
    "http_in_flight_requests",
    "HTTP requests currently being handled by this replica",
    ["replica"],
)

# ---- gRPC request metrics (moved here from grpc-service/server.py) ----
GRPC_REQUESTS_TOTAL = Counter(
    "grpc_requests_total",
    "gRPC calls handled by this replica, by method and gRPC status",
    ["replica", "method", "status"],
)

GRPC_REQUEST_DURATION = Histogram(
    "grpc_request_duration_seconds",
    "Server-side duration of gRPC calls in seconds",
    ["replica", "method"],
    buckets=_LATENCY_BUCKETS,
)

GRPC_IN_FLIGHT = Gauge(
    "grpc_in_flight_requests",
    "gRPC calls currently being handled by this replica",
    ["replica", "method"],
)

# ---- Payment metrics - unchanged from A1 ----
PAYMENT_DURATION_HISTOGRAM = Histogram(
    "payment_duration_seconds",
    "Duration of the mock payment step in seconds",
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 1.5, 2.0, 3.0),
)

# Python's Summary has no percentile support - average only.
PAYMENT_DURATION_SUMMARY = Summary(
    "payment_duration_summary_seconds",
    "Average duration of the mock payment step (no percentiles - Python Summary limitation)",
)

# A1 Part E.2 cardinality demo - kept so the A1 demo still works.
DEMO_REQUESTS_TOTAL = Counter(
    "demo_requests_total",
    "Demo counter used for the cardinality explosion experiment",
    ["request_id"],
)