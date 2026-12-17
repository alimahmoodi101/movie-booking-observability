"""
A3: works out which replica (A, B or C) this container is.

Docker Compose scaling names the copies movie-booking-app-1, -2, -3.
Each replica asks Docker's DNS for the IP of each of those names; the
name whose IP matches its own IP is this replica. 1 -> A, 2 -> B, 3 -> C.

(Why not just ask "what is the name for my IP?" - Docker puts
"my IP = container ID" in /etc/hosts, and that file is checked before
DNS, so the answer would be the container ID, not the name.)

REPLICA_ID can be set by hand when running outside Docker.
"""
import os
import socket
import time

_LETTERS = "ABCDEFGHIJ"
_NAME_PREFIX = os.getenv("REPLICA_NAME_PREFIX", "movie-booking-app")  # project name + service name


def _detect_replica_id() -> str:
    manual = os.getenv("REPLICA_ID")
    if manual:
        return manual

    my_ip = socket.gethostbyname(socket.gethostname())

    for _ in range(20):  # Docker DNS can take a moment at container start
        for n in range(1, len(_LETTERS) + 1):
            try:
                if socket.gethostbyname(f"{_NAME_PREFIX}-{n}") == my_ip:
                    return _LETTERS[n - 1]          # movie-booking-app-2 -> "B"
            except OSError:
                pass                                 # no container with that number
        time.sleep(0.5)

    return socket.gethostname()  # fallback: container ID, still unique


REPLICA_ID = _detect_replica_id()