"""
A3 Part D: an artificial delay we can switch on for ONE replica at runtime.

With Compose scaling all replicas share the same environment variables, so
we cannot start just replica B with a delay. Instead each replica keeps this
setting in memory and has an admin endpoint (POST /admin/delay) to change it.
We call that endpoint on replica B only, from inside its own container:

    docker exec movie-booking-app-2 python admin.py delay 0.2

The delay is added to every application request (HTTP and gRPC), but NOT to
/healthz, /metrics or the gRPC health check - so a slow replica still looks
healthy to Envoy. That is the point the brief makes in Part D.
"""
import os

# seconds; 0 = no delay. Can also be set at start with the env var.
added_delay_seconds: float = float(os.getenv("ADDED_DELAY_SECONDS", "0"))