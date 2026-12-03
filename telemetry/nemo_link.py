"""
Internet and Starlink reachability, checked from the cart.

A check is one TCP handshake to a public address. The time it takes is the
round trip reported as link latency. The dish answers on a fixed local address
from behind a Starlink router only, which tells Starlink apart from a hotspot.
"""

import socket
import threading
import time

PUBLIC = (("1.1.1.1", 443), ("8.8.8.8", 443))
DISH = ("192.168.100.1", 9200)


def handshake_ms(address, timeout):
    start = time.perf_counter()
    with socket.create_connection(address, timeout=timeout):
        return (time.perf_counter() - start) * 1000.0


class LinkMonitor(threading.Thread):
    def __init__(self, period=5.0, timeout=3.0, on_change=None):
        super().__init__(daemon=True)
        self.period = period
        self.timeout = timeout
        self.on_change = on_change
        self.stopping = False
        self.online = None
        self.rtt_ms = None
        self.dish = None
        self.checks = 0
        self.failures = 0
        self.since = time.time()
        self.outages = []           # [start, end] wall-clock times; end is None while down

    def run(self):
        n = 0
        while not self.stopping:
            started = time.time()
            self.check()
            if n % 6 == 0:
                self.check_dish()
            n += 1
            wait = self.period - (time.time() - started)
            while wait > 0 and not self.stopping:
                time.sleep(min(wait, 0.2))
                wait -= 0.2

    def check(self):
        rtt = None
        for address in PUBLIC:
            try:
                rtt = handshake_ms(address, self.timeout)
                break
            except OSError:
                continue
        online = rtt is not None
        now = time.time()
        self.checks += 1
        if not online:
            self.failures += 1
        if online != self.online:
            if self.online is not None or not online:
                if online:
                    if self.outages and self.outages[-1][1] is None:
                        self.outages[-1][1] = now
                else:
                    self.outages.append([now, None])
            self.since = now
            if self.on_change:
                self.on_change(online)
        self.online = online
        self.rtt_ms = rtt

    def check_dish(self):
        try:
            handshake_ms(DISH, 1.0)
            self.dish = True
        except OSError:
            self.dish = False

    @property
    def availability(self):
        if not self.checks:
            return None
        return 100.0 * (self.checks - self.failures) / self.checks

    def snapshot(self):
        return {
            "online": self.online,
            "rtt_ms": self.rtt_ms,
            "dish": self.dish,
            "checks": self.checks,
            "failures": self.failures,
            "availability": self.availability,
            "since": self.since,
        }
