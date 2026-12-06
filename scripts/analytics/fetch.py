#!/usr/bin/env python3
"""Fetch aggregate GoatCounter stats and write data/analytics.json.

Reads GOATCOUNTER_TOKEN from the environment. The token is sent only as an
Authorization header and is never printed or written to disk.

GoatCounter answers 401 when the token is missing or unknown, and 403 when it
lacks the Read statistics permission. Those fail immediately. 404, 429, and
5xx are retried with backoff: a 404 body is always {"error":"not found"}
(unmatched routes and empty query results share that text), and the API rate
limit is 4 requests/second plus 500/hour. The output file is replaced only
after a complete fetch, so a failed run leaves the last good copy in place.
"""

from __future__ import annotations

import io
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
# GoatCounter APIPermStats (Read statistics). See goatcounter/api_token.go.
STATS_PERMISSION = 64
MAX_ATTEMPTS = 6
RETRY_STATUSES = {404, 408, 425, 429, 500, 502, 503, 504}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        body = fp.read() if fp is not None else b""
        if fp is not None:
            fp.close()
        raise urllib.error.HTTPError(
            req.full_url, code, msg, headers, io.BytesIO(body)
        )


def urlopen(request, timeout=60):
    opener = urllib.request.build_opener(_NoRedirect)
    return opener.open(request, timeout=timeout)


def sleep(seconds: float) -> None:
    time.sleep(seconds)


class GoatCounterError(Exception):
    pass

SIZE_LABELS = {
    "phone": "Phone",
    "largephone": "Large phone",
    "tablet": "Tablet",
    "desktop": "Desktop",
    "desktophd": "Large desktop",
    "unknown": "Unknown",
}


def redact(text: str, token: str) -> str:
    if token and token in text:
        return text.replace(token, "***")
    return text


def header(headers, name: str) -> str | None:
    if headers is None:
        return None
    value = headers.get(name)
    if value is None:
        return None
    return str(value)


def retry_wait(headers, delay: float) -> float:
    raw = header(headers, "Retry-After")
    if raw:
        try:
            return min(30.0, max(delay, float(raw)))
        except ValueError:
            pass
    return min(30.0, delay)


def auth_message(status: int, detail: str) -> str:
    if status == 401:
        return (
            "GoatCounter returned 401. The GOATCOUNTER_TOKEN secret is missing, "
            "revoked, or not an API token. Create a key in GoatCounter under the "
            "username menu → API, enable Read statistics, and store only the token "
            f"value. Detail: {detail}"
        )
    return (
        "GoatCounter returned 403. GOATCOUNTER_TOKEN does not have the access this "
        "sync needs. Edit that API key and enable Read statistics (stats). "
        f"Detail: {detail}"
    )


def perform(url: str, token: str) -> tuple[int, object, bytes]:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urlopen(request, timeout=60) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.headers, exc.read()
        finally:
            exc.close()


def get(path: str, token: str, params: dict | None = None) -> dict:
    query = urllib.parse.urlencode(params or {}, doseq=True)
    url = f"{API}{path}"
    if query:
        url = f"{url}?{query}"
    delay = 1.0
    last_status = 0
    last_detail = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            status, headers, raw = perform(url, token)
        except urllib.error.URLError as exc:
            status, headers = 0, None
            raw = str(exc.reason).encode("utf-8", errors="replace")
        detail = redact(raw.decode("utf-8", errors="replace")[:300], token)
        if 200 <= status < 300:
            try:
                payload = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError as exc:
                raise GoatCounterError(
                    f"GoatCounter {path} returned {status} with a body that is not JSON. "
                    "data/analytics.json was not modified."
                ) from exc
            if isinstance(payload, dict) and (payload.get("error") or payload.get("errors")):
                message = payload.get("error") or payload.get("errors")
                raise GoatCounterError(
                    f"GoatCounter {path} error: {message}. data/analytics.json was not modified."
                )
            sleep(PAUSE)
            return payload
        last_status, last_detail = status, detail
        if 300 <= status < 400:
            raise GoatCounterError(
                f"GoatCounter {path} returned {status} redirect and it was not followed. "
                "Send the API token as Authorization: Bearer, not as a cookie. "
                "data/analytics.json was not modified."
            )
        if status in (401, 403):
            raise GoatCounterError(auth_message(status, detail))
        if status not in RETRY_STATUSES and status != 0:
            raise GoatCounterError(
                f"GoatCounter {path} returned {status}: {detail}. "
                "data/analytics.json was not modified."
            )
        if attempt == MAX_ATTEMPTS:
            break
        wait = retry_wait(headers, delay)
        print(
            f"GoatCounter {path} returned {status or 'network error'}; "
            f"retry {attempt}/{MAX_ATTEMPTS - 1} in {wait:.1f}s",
            file=sys.stderr,
        )
        sleep(wait)
        delay = min(delay * 2, 16.0)
    kind = last_status or "network error"
    raise GoatCounterError(
        f"GoatCounter {path} returned {kind} after {MAX_ATTEMPTS} attempts: {last_detail}. "
        "data/analytics.json was not modified."
    )


def ensure_access(token: str) -> None:
    payload = get("/me", token)
    raw = (payload.get("token") or {}).get("permissions") if isinstance(payload, dict) else None
    try:
        permissions = int(raw)
    except (TypeError, ValueError):
        permissions = 0
    if (permissions & STATS_PERMISSION) == 0:
        raise GoatCounterError(
            "GOATCOUNTER_TOKEN does not include the Read statistics permission. "
            "In GoatCounter, open the username menu → API, edit this key, and enable "
            "Read statistics. data/analytics.json was not modified."
        )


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


def write_output(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    try:
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def dry_run() -> int:
    token = os.environ.get("GOATCOUNTER_TOKEN", "").strip()
    print(f"dry-run: api={API}")
    print(f"dry-run: GOATCOUNTER_TOKEN length={len(token)}")
    print(
        "dry-run: would GET /me, then /stats/total, /stats/hits, "
        "/stats/locations, /stats/toprefs, /stats/browsers, /stats/systems, "
        "/stats/sizes for 7d, 30d, and 12m"
    )
    print("dry-run: no request sent, analytics.json not modified")
    return 0


def main(argv: list[str] | None = None, out_path: Path | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--dry-run" in args:
        return dry_run()
    token = os.environ.get("GOATCOUNTER_TOKEN", "").strip()
    if not token:
        print(
            "GOATCOUNTER_TOKEN is not set. Add a repository secret named "
            "GOATCOUNTER_TOKEN containing a GoatCounter API key with the "
            "Read statistics permission (username menu → API).",
            file=sys.stderr,
        )
        return 1
    print(f"GOATCOUNTER_TOKEN length={len(token)}", file=sys.stderr)
    destination = out_path or OUT
    try:
        ensure_access(token)
        payload = build(token)
    except GoatCounterError as exc:
        print(redact(str(exc), token), file=sys.stderr)
        return 1
    write_output(destination, payload)
    try:
        shown = destination.relative_to(destination.parents[2])
    except (ValueError, IndexError):
        shown = destination
    print(f"wrote {shown}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
