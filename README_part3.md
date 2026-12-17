# Movie Booking — Assignment 3: Load Balancing with Envoy

Extends A2. Three copies of the app (replicas **A, B, C**) run behind
**Envoy**. Each replica serves both HTTP (port 8000) and gRPC (port 50051).
Clients only talk to Envoy. Prometheus, Grafana, Filebeat, Elasticsearch and
Kibana from A1/A2 are used to observe what Envoy does.

`STAGES.md` explains every change in plain language, step by step.

All commands are for **Windows PowerShell** with Docker Desktop, run from the
project folder.

---

## 1. Setup

### One-time: remove the A2 containers
The A2 stack used fixed container names that clash with this one.
```powershell
docker rm -f movie-booking-api movie-booking-grpc prometheus node-exporter grafana elasticsearch kibana filebeat
```

### Start everything
```powershell
docker compose up -d --build
docker compose ps
```
Expect `movie-booking-app-1`, `-2`, `-3` (= replicas A, B, C), `envoy`,
`prometheus`, `grafana`, `elasticsearch`, `kibana`, `filebeat`, `node-exporter`.
Wait ~1 minute for Elasticsearch/Kibana.

| Tool | URL |
|------|-----|
| HTTP API (through Envoy) | http://localhost:8000/docs |
| gRPC (through Envoy) | localhost:50051 |
| Envoy admin / stats | http://localhost:9901 |
| Prometheus targets | http://localhost:9090/targets (expect 5 UP) |
| Grafana | http://localhost:3000 (admin/admin) → dashboard **"A3 - Load Balancing (per replica)"** |
| Kibana | http://localhost:5601 (data view `filebeat-*`) |

### Client tools (once, on the laptop)
```powershell
pip install -r clients/requirements.txt
python -m grpc_tools.protoc -I app --python_out=clients --grpc_python_out=clients app/booking.proto
```

### Quick check: who answers?
```powershell
python clients/check_routing.py        # 30 HTTP + 30 gRPC requests, counts per replica
```

---

## 2. Switching Envoy setups

Each routing setup is one file in `envoy/`. Envoy loads the file named by
`ENVOY_CONFIG` (default `a-only`). Only the Envoy container is recreated;
replicas keep running.

| `ENVOY_CONFIG` | Policy | Used in |
|----------------|--------|---------|
| `a-only` | all traffic → A | Part A, Part B baseline |
| `round-robin` | equal round robin A, B, C | Part C, and the "normal" state for Part D |
| `weighted` | weighted round robin A:B:C = 2:1:1 | Part D exp. 1 |
| `least-request` | least request (2 random choices) | Part D exp. 2 |
| `health-checks` | round robin + active health checks | Part D exp. 3 |

```powershell
$env:ENVOY_CONFIG = "round-robin"     # pick one from the table
docker compose up -d envoy
Start-Sleep -Seconds 10               # let Envoy settle before measuring
python clients/check_routing.py
```
The variable only lasts for the current PowerShell window.

---

## 3. Workload (same for every run)

`clients/loadgen.py` — fixed-rate, open-loop: **20 req/s per interface,
60 s**, HTTP `GET /showtimes/1` and gRPC `GetShowtime(1)` at the same time,
**no retries, no circuit breaker**, 5 s timeout. Prints and saves
(`results/<label>.json`): target/achieved rate, sent, OK, failed, failures by
status, client mean/p50/p95/max, replica counts/shares, UTC time range.

---

## 4. Experiments (in the order they were run)

### Part B — baseline (A only)
```powershell
$env:ENVOY_CONFIG = "a-only"; docker compose up -d envoy; Start-Sleep 10
python clients/loadgen.py --label B1-baseline-a-only
```

### Part C — round robin
```powershell
$env:ENVOY_CONFIG = "round-robin"; docker compose up -d envoy; Start-Sleep 10
python clients/loadgen.py --label C1-round-robin
```

### Part D1 — weighted 2:1:1
```powershell
$env:ENVOY_CONFIG = "weighted"; docker compose up -d envoy; Start-Sleep 10
python clients/loadgen.py --label D1-weighted-2-1-1
# restore
$env:ENVOY_CONFIG = "round-robin"; docker compose up -d envoy
```

### Part D2 — slow B: round robin vs least request
```powershell
docker exec movie-booking-app-2 python admin.py delay 0.2       # B +200 ms on every request

$env:ENVOY_CONFIG = "round-robin"; docker compose up -d envoy; Start-Sleep 10
python clients/loadgen.py --label D2a-rr-slowB

$env:ENVOY_CONFIG = "least-request"; docker compose up -d envoy; Start-Sleep 10
python clients/loadgen.py --label D2b-lr-slowB

# restore
docker exec movie-booking-app-2 python admin.py delay 0
$env:ENVOY_CONFIG = "round-robin"; docker compose up -d envoy
```

### Part D3 — failure and recovery (health checks)
Health checks: interval **2 s**, timeout **1 s**, unhealthy threshold **2**,
healthy threshold **2** (HTTP: `GET /healthz`; gRPC: `grpc.health.v1`).
```powershell
$env:ENVOY_CONFIG = "health-checks"; docker compose up -d envoy; Start-Sleep 10
python clients/failure_test.py --label D3-failure-recovery
#   sends the same 20 req/s for 90 s; runs `docker stop movie-booking-app-2` at t=20 s
#   and `docker start movie-booking-app-2` at t=50 s; prints a per-second timeline
```
Optional: watch Envoy's view of B every second while stopping it:
```powershell
docker stop movie-booking-app-2
1..12 | ForEach-Object {
  $t = Get-Date -Format "HH:mm:ss"
  $lines = (Invoke-WebRequest http://localhost:9901/clusters -UseBasicParsing).Content -split "`n" |
           Select-String "http_replicas::.*::(health_flags|hostname)::"
  "$t  " + ($lines -join " | "); Start-Sleep -Seconds 1 }
docker start movie-booking-app-2
```

### Recovery / back to normal after any experiment
```powershell
docker exec movie-booking-app-2 python admin.py delay 0    # remove the slow-B fault
docker start movie-booking-app-2                           # if B is stopped
$env:ENVOY_CONFIG = "round-robin"; docker compose up -d envoy
python clients/check_routing.py                            # expect ~33% each
```

---

## 5. Viewing results

**Grafana:** set an absolute time range from ~15 s before to ~30 s after the
run (times in `results/<label>.json` are UTC; Pakistan time = UTC+5) and set
refresh to Off. Rates and percentiles use a **30 s window**.

**Kibana (Discover, data view `filebeat-*`):**

- Envoy events for one interface: `log_type : "envoy_access" and interface : "http"`
- Envoy event + replica event for one request: `request_id : "<id>"` → 2 documents
- Per-replica counts from Envoy's log: `log_type : "envoy_access" and interface : "http" and replica : "A"`

---

## 6. Stop
```powershell
docker compose down       # keep data
docker compose down -v    # also delete data volumes
```

## Reused work
Builds on our A1/A2 code (FastAPI app, gRPC service, Prometheus/Grafana/ELK
setup). Envoy configuration follows the official Envoy documentation for
listeners, clusters, load-balancing policies and health checking.