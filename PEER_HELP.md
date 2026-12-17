# A3 — what we did, step by step (plain language)

This is the walkthrough for explaining A3. Each step says **what** changed,
**why** the assignment needs it, and **which file**. At the end there are the
results and the questions we expect to be asked.

---

## The big picture

A2 had **one** copy of the app. A3 runs **three identical copies** (replicas
A, B, C) and puts **Envoy** in front. Envoy is a load balancer — a
receptionist that receives every request and passes it to one replica. The
rule it uses to choose is the **load-balancing policy** (round robin,
weighted, least request). We then use Grafana and Kibana to show what Envoy
actually did.

```
HTTP client ──:8000──►  ┌──────── Envoy ────────┐ ──► A  (HTTP :8000 + gRPC :50051)
gRPC client ──:50051─►  │ listener → route →     │ ──► B
                        │ cluster (policy)       │ ──► C
                        └────────────────────────┘
A, B, C ──► one SQLite file on the shared Docker volume
Prometheus ──► scrapes A, B, C and Envoy DIRECTLY (not through Envoy)
Filebeat ──► ships Envoy's and the replicas' JSON logs ──► Elasticsearch ──► Kibana
```

### Envoy vocabulary

| Envoy word | Plain meaning | Ours |
|---|---|---|
| listener | a door Envoy listens on | 8000 (HTTP), 50051 (gRPC) |
| route | where requests from that door go | everything → the cluster |
| cluster | a group of replicas + the rule to pick one (`lb_policy`) | `http_replicas`, `grpc_replicas` |
| endpoint | one replica's address | `movie-booking-app-1:8000` … |

---

## Part A — make the app work as 3 copies, put Envoy in front

| Step | What changed | Why | File(s) |
|---|---|---|---|
| 1 | Each replica works out its name (A/B/C). Compose names copies `movie-booking-app-1/2/3`; each replica asks Docker DNS for the IP of each name and the one matching its own IP is itself (1→A, 2→B, 3→C). | Brief: "give each replica an identifier in logs and metrics". (First version did a reverse lookup, but Docker's `/etc/hosts` answered with the container ID — fixed by doing forward lookups.) | `app/replica.py` |
| 2 | Every log line has `"replica": "A"`; time has milliseconds. | Filter logs by replica in Kibana; line up with Envoy's log. | `app/logging_setup.py` |
| 3 | New per-replica metrics: `http_requests_total` (with `status`), `http_in_flight_requests`, `grpc_in_flight_requests` (real Gauge), `replica` label everywhere; `endpoint` label = route **template** (`/bookings/{booking_id}/cancel`), never a real ID. `seats_held_current` now counted from the database. | Part B dashboard needs rate, share, active requests, latency, errors **per replica**. Brief: no unique IDs in labels. In-memory gauge would be wrong with 3 copies. | `app/metrics.py` |
| 4 | Middleware reuses Envoy's `x-request-id` (only makes a new one if missing), counts/times/logs every request, adds `X-Replica` and `X-Request-ID` headers. `/metrics` and `/healthz` not counted. | Same ID in Envoy's log and the replica's log → one search finds both (Part B). | `app/main.py` |
| 5 | Seat holds take SQLite's write lock first (`BEGIN IMMEDIATE`); WAL mode; seeding also locked. | With 3 replicas two could both see "seat free" and both hold it. **Measured: without the fix 18 of 20 seats were double-held; with it, 0 of 20.** | `app/db.py`, `app/main.py`, `app/grpc_server.py` |
| 6 | New read-only gRPC method `GetShowtime` (twin of `GET /showtimes/{id}`). | Brief: use read-only test traffic. `HoldSeats` would run out of 40 seats in 2 s. | `app/booking.proto` |
| 7 | gRPC server now starts **inside** the FastAPI process (`grpc_server.py`); old `grpc-service/` removed. `@observed` decorator = gRPC version of the middleware. Standard gRPC health service added. | Brief: each replica serves both HTTP and gRPC. One container = one replica. | `app/grpc_server.py`, `app/main.py`, `app/Dockerfile`, `app/requirements.txt` |
| 8 | Compose: one `app` service with `replicas: 3` (Compose scaling), `expose` instead of `ports`, fixed project name `movie-booking`. | Brief: three replicas via Compose scaling. Only Envoy is reachable from the laptop. | `docker-compose.yml` |
| 9 | Envoy added: HTTP listener (8000) and gRPC listener (50051, **HTTP/2 codec**), both → replica A only. JSON access log with `request_id` and `replica`. No retries; circuit-breaker limits set very high. Rate limiter now reads the real client IP from `X-Forwarded-For`. | Part A: route everything to A; B, C running but idle. HTTP/2 lets Envoy route **each gRPC call**, not each connection. Without `X-Forwarded-For` every user would share Envoy's IP for the rate limit. | `envoy/a-only.yaml`, `docker-compose.yml`, `app/main.py` |
| 10 | Prometheus scrapes `movie-booking-app-1/2/3:8000` and `envoy:9901` directly. Filebeat adds container names, **decodes the JSON log lines** (`decode_json_fields`) and uses the line's own `time` as the event time. Envoy flushes its log every 1 s. | Brief: scrape A, B, C and Envoy directly. (The A1/A2 `parsers:` setting was silently ignored by the `container` input, so fields were never parsed — found and fixed here.) | `prometheus/prometheus.yml`, `filebeat/filebeat.yml`, `docker-compose.yml` |

### Shared vs per-replica state (Part A question)

| State | Where | Shared? | Effect when traffic is spread |
|---|---|---|---|
| Movies, seats, bookings | SQLite file on volume `api_data` | **Yes** | Same data everywhere; the write lock stops double holds. |
| Rate-limit counters (5 holds/min per client IP) | Each replica's memory | **No** | Each replica counts only what it receives → with round robin over 3 a client gets ~15 holds/min before a 429; a restart resets that replica's count. A2 allowed single-instance limiting; A3 lets us keep it and explain this. |
| Idempotency (cancel) | `bookings.status` in SQLite | **Yes** | A repeated cancel sees `cancelled` on any replica → safe. |

---

## Part B — baseline: A only

- **Load client** `clients/loadgen.py`: fixed-rate **open loop** — a request
  every 50 ms (20/s) whether or not earlier ones have answered. A
  wait-for-each-answer client would slow down with the server and hide
  problems. HTTP and gRPC run together; gRPC uses one connection.
- **Dashboard** `grafana/provisioning/dashboards/a3-load-balancing.json`
  (loaded automatically, like the A1 dashboard): per replica, for HTTP and
  gRPC — request rate, share of total (33.3% line), active requests,
  p50/p95 (30 s window), errors by status; plus Envoy's view (forwarded vs
  counted, healthy hosts, failures). The JSON only defines the panels and
  queries; the numbers are live from Prometheus.
  - `or app_replica_info * 0` makes idle replicas show 0 instead of nothing.
  - Active requests has two lines: the sampled gauge (misses 3 ms requests)
    and the average from `rate(duration_sum)` (Little's law).
- **Result:** A 1200/1200, B 0, C 0 for both interfaces. Grafana and
  Envoy's counter agree (20 req/s).
- **Kibana:** `request_id : "<id>"` returns 2 events — Envoy's (`envoy`,
  `upstream_host`, 17 ms) and replica A's (`http request`, 12 ms). Same for
  gRPC (`GetShowtime`, `:50051`).

## Part C — equal round robin

- `envoy/round-robin.yaml` = `a-only.yaml` + B and C endpoints.
- **Result:** exactly 400/400/400 for HTTP and gRPC; Grafana mean share
  33.4/33.2/33.4%. gRPC also splits evenly over one connection because the
  listener is HTTP/2. Each replica's average active requests fell to about a
  third of A's in the baseline.

## Part D — experiments

1. **Weighted 2:1:1** (`envoy/weighted.yaml`): 601/300/299 (HTTP),
   600/300/300 (gRPC). A twice as busy (active requests ~2–2.5×), latency
   unchanged because nobody was near capacity. Weight changes the split, not
   capacity.
2. **Slow B (+200 ms) — round robin vs least request**
   (`app/faults.py`, `app/admin.py`, `envoy/least-request.yaml`):
   B's share 33% → ~20%, client mean ~100 → ~48 ms, p95 ~250 → ~209 ms.
   p95 stays high because B still serves >5% of requests. Least request only
   sees "requests in progress", and at 20/s B is often idle between requests.
3. **Failure and recovery** (`envoy/health-checks.yaml`,
   `clients/failure_test.py`): health checks every 2 s, timeout 1 s,
   2 failures to remove, 2 passes to return. B stopped at 20 s → failures
   20.3–26.1 s (~40 per interface, ~2.2%), then A and C 10/s each with no
   errors. B started at 50 s → answers again at 55.3 s. Envoy's `/clusters`
   page showed B go `healthy` → `pending_dynamic_removal` (DNS stopped
   listing it, but Envoy keeps a healthy host) → `failed_active_hc`
   (timeout) → removed: **the health check decided**, ~2 × (2 s + 1 s).
- **Envoy log check:** for the weighted run, Kibana counted 1200 Envoy events:
  A 601, B 300, C 299 — identical to the client.

---

## Questions we expect

- **Why HTTP/2 for the gRPC listener?** gRPC sends every call over one
  connection. As plain TCP, Envoy chooses once per connection → all calls to
  one replica. As HTTP/2 it sees each call and picks per call.
- **Why scrape replicas directly, not through Envoy?** Through Envoy each
  scrape lands on a random replica, so the numbers would be a mix.
- **Why is client p95 higher than Grafana's p95?** Grafana measures inside
  the replica; the client measures laptop → Docker → Envoy → replica → back.
- **Why does least request not send B 0%?** It only sees in-progress
  requests. Between requests B has 0 in progress, the same as A and C.
- **What happens if Envoy stops?** Every request fails even though all
  replicas are fine — Envoy is a single point of failure. Improvement: run
  two Envoys behind a shared virtual IP/DNS name (or a cloud load balancer).
- **Is the rate limit still 5/min?** Per replica, yes; per client across 3
  replicas it becomes ~15/min, because the counters are not shared.