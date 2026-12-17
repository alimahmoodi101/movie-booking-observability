"""
A3 Part D helper, run INSIDE a replica container:

    docker exec movie-booking-app-2 python admin.py delay 0.2   # make B slow
    docker exec movie-booking-app-2 python admin.py delay 0     # back to normal

It calls this replica's own /admin/delay endpoint on localhost, so only
this one replica is affected.
"""
import json
import sys
import urllib.request

if len(sys.argv) != 3 or sys.argv[1] != "delay":
    sys.exit("usage: python admin.py delay <seconds>")

req = urllib.request.Request(
    f"http://127.0.0.1:8000/admin/delay?seconds={float(sys.argv[2])}", method="POST"
)
with urllib.request.urlopen(req, timeout=5) as resp:
    print(json.loads(resp.read()))