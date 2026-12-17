"""
Quick check: which replica answers? Sends N HTTP and N gRPC requests through
Envoy, one after another, and counts the replica that answered each one.

    python clients/check_routing.py          # 30 of each
    python clients/check_routing.py 90

HTTP: replica comes from the X-Replica response header.
gRPC: replica comes from the GetShowtime response (one channel = one
      connection to Envoy, like a real gRPC client).
This is NOT the load test - that comes in Part B.
"""
import collections
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # generated stubs live here

import grpc
import requests

import booking_pb2
import booking_pb2_grpc

N = int(sys.argv[1]) if len(sys.argv) > 1 else 30
HTTP_URL = "http://localhost:8000/showtimes/1"
GRPC_TARGET = "localhost:50051"

http_counts = collections.Counter()
with requests.Session() as s:
    for _ in range(N):
        r = s.get(HTTP_URL, timeout=5)
        http_counts[r.headers.get("X-Replica", f"status {r.status_code}")] += 1

grpc_counts = collections.Counter()
with grpc.insecure_channel(GRPC_TARGET) as channel:
    stub = booking_pb2_grpc.BookingServiceStub(channel)
    for _ in range(N):
        try:
            resp = stub.GetShowtime(booking_pb2.GetShowtimeRequest(showtime_id=1), timeout=5)
            grpc_counts[resp.replica] += 1
        except grpc.RpcError as e:
            grpc_counts[e.code().name] += 1

for name, counts in (("HTTP", http_counts), ("gRPC", grpc_counts)):
    parts = ", ".join(f"{k}: {v} ({100 * v / N:.0f}%)" for k, v in sorted(counts.items()))
    print(f"{name:5s} {parts}")