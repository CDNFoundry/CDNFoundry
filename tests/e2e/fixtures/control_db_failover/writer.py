"""Continuous committed inserts against whichever node accepts writes. One line per acknowledged commit."""

import itertools
import sys
import threading
import time

import psycopg

DSN = sys.argv[1]
MINIMUM, MAXIMUM = 4, 96
ids = itertools.count(1)
lock = threading.Lock()
busy: dict[int, float] = {}


def say(line: str) -> None:
    with lock:
        print(line, flush=True)


def write(worker: int) -> None:
    connection = None
    while True:
        busy[worker] = time.time()
        try:
            if connection is None or connection.closed:
                connection = psycopg.connect(DSN, autocommit=True, connect_timeout=2)
            number = next(ids)
            started = time.time()
            # No statement timeout: cancelling a wait for the synchronous standby reports a commit that exists only locally.
            connection.execute("INSERT INTO writes (id) VALUES (%s)", (number,))
            say(f"ack {number} {started:.3f} {time.time():.3f}")
        except Exception as error:
            say(f"failed {time.time():.3f} worker {worker}: {type(error).__name__} {str(error).strip()[:160]!r}")
            if connection is not None:
                connection.close()
            connection = None
        busy.pop(worker, None)
        time.sleep(0.04)


workers = 0
while True:
    now = time.time()
    stuck = sum(1 for since in list(busy.values()) if now - since > 2.5)
    while workers - stuck < MINIMUM and workers < MAXIMUM:
        workers += 1
        threading.Thread(target=write, args=(workers,), daemon=True).start()
    time.sleep(0.2)
