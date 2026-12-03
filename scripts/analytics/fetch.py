#!/usr/bin/env python3
"""Fetch aggregate GoatCounter stats and write data/analytics.json.

Reads GOATCOUNTER_TOKEN from the environment. The token is sent only as an
Authorization header and is never printed or written to disk.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://emmanueltekle.goatcounter.com/api/v0"
OUT = Path(__file__).resolve().parents[2] / "data" / "analytics.json"
LIMIT = 8
PAUSE = 0.3

SIZE_LABELS = {
    "phone": "Phone",
    "largephone": "Large phone",
    "tablet": "Tablet",
    "desktop": "Desktop",
    "desktophd": "Large desktop",
    "unknown": "Unknown",
}


def get(path: str, token: str, params: dict | None = None) -> dict:
    query = urllib.parse.urlencode(params or {}, doseq=True)
    url = f"{API}{path}"
    if query:
        url = f"{url}?{query}"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise SystemExit(f"GoatCounter {path} returned {exc.code}: {detail}") from exc
    time.sleep(PAUSE)
    if isinstance(payload, dict) and payload.get("error"):
        raise SystemExit(f"GoatCounter {path} error: {payload['error']}")
    return payload


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def day_span(start: datetime, end: datetime) -> list[str]:
    days = []
    cursor = start.date()
    last = end.date()
    while cursor <= last:
        days.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return days


def clean_referrer(name: str) -> str:
    name = (name or "").strip()
    if "?" in name:
        name = name.split("?", 1)[0]
    return name


def rows_from_stats(payload: dict, label_for=None) -> list[dict]:
    rows = []
    for item in payload.get("stats") or []:
        count = int(item.get("count") or 0)
        if count <= 0:
            continue
        raw = (item.get("name") or item.get("id") or "").strip()
        if not raw:
            continue
        name = label_for(raw) if label_for else raw
        rows.append({"name": name, "count": count})
    rows.sort(key=lambda row: (-row["count"], row["name"]))
    return rows[:LIMIT]


def fetch_hits(token: str, start: str, end: str) -> list[dict]:
    hits = []
    excluded: list[str] = []
    for _ in range(30):
        params = {"start": start, "end": end, "limit": 100, "daily": "true"}
        if excluded:
            params["exclude_paths"] = ",".join(excluded)
        payload = get("/stats/hits", token, params)
        batch = payload.get("hits") or []
        hits.extend(batch)
        excluded.extend(str(item.get("path_id")) for item in batch if item.get("path_id"))
        if not payload.get("more") or not batch:
            break
    return hits


def pages_from_hits(hits: list[dict]) -> list[dict]:
    pages = []
    for hit in hits:
        if hit.get("event"):
            continue
        path = (hit.get("path") or "").strip()
        if not path or path.strip() == "TOTAL":
            continue
        title = (hit.get("title") or "").strip() or path
        pages.append({"path": path, "title": title, "count": int(hit.get("count") or 0)})
    pages.sort(key=lambda row: (-row["count"], row["path"]))
    return pages[:LIMIT]


def days_from_hits(hits: list[dict], start: datetime, end: datetime) -> list[dict]:
    totals = {day: 0 for day in day_span(start, end)}
    for hit in hits:
        if hit.get("event"):
            continue
        for stat in hit.get("stats") or []:
            day = stat.get("day")
            if day in totals:
                totals[day] += int(stat.get("daily") or 0)
    return [{"day": day, "visitors": totals[day]} for day in totals]


def size_label(name: str) -> str:
    return SIZE_LABELS.get(name, name)


def period(token: str, start: datetime, end: datetime) -> dict:
    start_s, end_s = iso(start), iso(end)
    total_payload = get("/stats/total", token, {"start": start_s, "end": end_s})
    hits = fetch_hits(token, start_s, end_s)
    days = days_from_hits(hits, start, end)
    total = int(total_payload.get("total") or 0)
    span = max(len(days), 1)
    busiest = max(days, key=lambda row: (row["visitors"], row["day"])) if days else None
    if not busiest or busiest["visitors"] <= 0:
        busiest = None
    params = {"start": start_s, "end": end_s, "limit": LIMIT}
    return {
        "start": start.date().isoformat(),
        "end": end.date().isoformat(),
        "total": total,
        "daily_average": round(total / span, 1),
        "busiest": busiest,
        "days": days,
        "pages": pages_from_hits(hits),
        "countries": rows_from_stats(get("/stats/locations", token, params)),
        "referrers": [
            {"name": clean_referrer(row["name"]), "count": row["count"]}
            for row in rows_from_stats(get("/stats/toprefs", token, params))
            if clean_referrer(row["name"])
        ],
        "browsers": rows_from_stats(get("/stats/browsers", token, params)),
        "systems": rows_from_stats(get("/stats/systems", token, params)),
        "sizes": rows_from_stats(get("/stats/sizes", token, params), size_label),
    }


def build(token: str) -> dict:
    end = datetime.now(timezone.utc).replace(hour=23, minute=59, second=59, microsecond=0)
    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ranges": {
            "7d": period(token, (end - timedelta(days=6)).replace(hour=0, minute=0, second=0), end),
            "30d": period(token, (end - timedelta(days=29)).replace(hour=0, minute=0, second=0), end),
            "12m": period(token, (end - timedelta(days=364)).replace(hour=0, minute=0, second=0), end),
        },
    }


def main() -> int:
    token = os.environ.get("GOATCOUNTER_TOKEN", "").strip()
    if not token:
        print("GOATCOUNTER_TOKEN is not set", file=sys.stderr)
        return 1
    payload = build(token)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {OUT.relative_to(OUT.parents[2])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
