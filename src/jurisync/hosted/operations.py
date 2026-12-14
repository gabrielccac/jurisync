"""Offline operator reports. Never copy raw messages, arguments or certificate holders."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import ceil
from typing import Any

from jurisync.hosted.access import CertificateInfo


@dataclass
class _Group:
    durations: list[int] = field(default_factory=list)
    requests: int = 0
    measured: int = 0
    redirects: int = 0
    errors: int = 0
    cached: int = 0
    shared: int = 0
    logins: int = 0
    retries: int = 0
    hits: int = 0
    misses: int = 0

    def add(self, row):
        self.durations.append(row["duration_ms"])
        self.errors += row["ok"] is False
        if type(row.get("portal_requests")) is not int:
            return
        self.measured += 1
        self.requests += row["portal_requests"]
        self.cached += row.get("source") == "cache"
        self.shared += row.get("source") == "single_flight"

        def counter(key):
            value = row.get(key)
            return value if type(value) is int and value >= 0 else 0

        self.redirects += counter("http_redirects")
        self.logins += counter("logins")
        self.retries += counter("session_retries")
        self.hits += counter("session_cache_hits")
        self.misses += counter("session_cache_misses")

    def summary(self):
        ordered = sorted(self.durations)
        n = len(ordered)
        lookups = self.hits + self.misses
        return {
            "calls": n,
            "errors": self.errors,
            "mean_ms": round(sum(ordered) / n, 1),
            "p95_ms": ordered[ceil(n * 0.95) - 1],
            "measured_calls": self.measured,
            "http_redirects": self.redirects,
            "requests": self.requests if self.measured else None,
            "requests_per_call": round(self.requests / self.measured, 2) if self.measured else None,
            "cached": self.cached,
            "shared": self.shared,
            "logins": self.logins,
            "session_retries": self.retries,
            "session_hit_rate": round(self.hits / lookups, 4) if lookups else None,
        }


def report(lines: Iterable[str], tenant: str | None = None) -> list[dict[str, Any]]:
    """Group a bounded time window supplied by the operator. Older logs only supply latency and errors."""
    groups: dict[tuple[str, str], _Group] = {}
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("event") != "call" or (tenant and row.get("tenant") != tenant):
            continue
        if type(row.get("duration_ms")) is not int or row["duration_ms"] < 0 or type(row.get("ok")) is not bool:
            continue
        tool, portal = row.get("tool"), row.get("portal") or ""
        if not isinstance(tool, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,80}", tool):
            continue
        if not isinstance(portal, str) or not re.fullmatch(r"[a-z0-9-]{0,32}", portal):
            continue
        groups.setdefault((tool, portal), _Group()).add(row)
    results = [{"tool": tool, "portal": portal, **group.summary()} for (tool, portal), group in groups.items()]
    return sorted(results, key=lambda item: item["requests"] or 0, reverse=True)


def office_alerts(certificates: Iterable[tuple[str, CertificateInfo | None]], refusals: Iterable[dict[str, Any]]):
    today = datetime.now(UTC).date()
    alerts = []
    for name, info in certificates:
        if info is None:
            alerts.append({"certificate": name, "status": "unreadable"})
            continue
        days = (datetime.strptime(info.expires, "%d/%m/%Y").date() - today).days
        if info.expired or days <= 30:
            alerts.append({"certificate": name, "status": "expired" if info.expired else "expiring", "days": days})
    for row in refusals:
        alerts.append({"portal": row["portal"], "status": "refusal_recorded", "count": row["refusals"]})
    return alerts
