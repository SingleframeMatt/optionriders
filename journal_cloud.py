"""
Option Riders — Trade Journal (cloud backend)

Postgres-backed version of the analytics engine, used by the Vercel function
handlers under `api/journal-*.py`. The pure-Python analytics (trade building,
stats, calendar) live in trade_journal.py and are reused here.

Storage goes through Supabase PostgREST with the caller's Bearer token, so
Row-Level Security policies enforce per-user isolation automatically.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

import requests
from zoneinfo import ZoneInfo

# IBKR Flex reports timestamps in the account's execution-venue local time,
# which for US brokerage accounts is America/New_York. We display in UK time
# (same as Lisbon) — matches TradeZella's display and the user's locale.
_IBKR_TZ = ZoneInfo("America/New_York")
_DISPLAY_TZ = ZoneInfo("Europe/London")


def _fmt_display_time(iso_str: str | None) -> str:
    """Convert an IBKR-local ISO timestamp to HH:MM:SS in Europe/London."""
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError:
        # Fallback: return raw HH:MM:SS slice if we can't parse
        return iso_str[11:19]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_IBKR_TZ)
    return dt.astimezone(_DISPLAY_TZ).strftime("%H:%M:%S")

import trade_journal  # pure-Python analytics helpers


SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")


# ---------- auth ----------

def verify_user(bearer_token: str) -> str | None:
    """
    Resolve a Supabase access token to a user ID. Returns None on failure.
    """
    if not bearer_token or not SUPABASE_URL or not SUPABASE_ANON_KEY:
        return None
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/auth/v1/user",
            headers={
                "apikey": SUPABASE_ANON_KEY,
                "Authorization": f"Bearer {bearer_token}",
            },
            timeout=8,
        )
        if resp.status_code != 200:
            return None
        return resp.json().get("id") or None
    except Exception:
        return None


def _rest_headers(bearer_token: str, extra: dict | None = None) -> dict:
    """Headers for PostgREST calls. Uses the caller's JWT so RLS applies."""
    h = {
        "apikey": SUPABASE_ANON_KEY,
        "Authorization": f"Bearer {bearer_token}",
        "Content-Type": "application/json",
    }
    if extra:
        h.update(extra)
    return h


# ---------- storage ----------

# All NUMERIC columns come back as strings from PostgREST; coerce on read.
_NUMERIC_COLUMNS = (
    "quantity", "trade_price", "proceeds", "commission",
    "realized_pnl", "mtm_pnl", "multiplier", "strike",
    "cost_basis", "fx_rate_to_base",
)


def _coerce(row: dict) -> dict:
    for f in _NUMERIC_COLUMNS:
        v = row.get(f)
        if isinstance(v, str):
            try:
                row[f] = float(v)
            except ValueError:
                row[f] = None
    return row


# Supabase's hosted PostgREST caps responses at 1000 rows per request regardless
# of the `limit` query param. Paginate with Range headers to pull everything.
_PAGE_SIZE = 1000

# Columns the frontend tables and round-trip pair builder actually use.
# Default projection drops description, mtm_pnl, source, imported_at, currency,
# cost_basis — everything not consumed downstream. Option metadata
# (put_call, strike, expiry, multiplier) is included so the trade-detail
# modal can show "06-22-2026 207.5 CALL" instead of just the underlying.
_FILL_COLUMNS_MIN = (
    "id,user_id,account,symbol,underlying,asset_class,datetime,trade_date,source,"
    "quantity,trade_price,proceeds,commission,realized_pnl,fx_rate_to_base,"
    "open_close,buy_sell,put_call,strike,expiry,multiplier"
)
# Full projection — used when the caller really needs every column
# (admin export, debugging).
_FILL_COLUMNS_FULL = "*"


def _paginated_get(bearer_token: str, params: list[tuple[str, str]],
                   cap: int | None = None, timeout: int = 30,
                   columns: str = _FILL_COLUMNS_MIN) -> list[dict]:
    """GET /journal_fills in 1000-row pages until exhausted (or cap reached).

    `columns` controls PostgREST's `select=` projection. Defaults to the
    minimal column set so we don't blow egress on fields nobody reads.
    """
    # Inject the select projection. Keep params as a list so order is stable.
    if columns and not any(k == "select" for k, _ in params):
        params = [("select", columns), *params]
    out: list[dict] = []
    offset = 0
    while True:
        page_end = offset + _PAGE_SIZE - 1
        headers = _rest_headers(bearer_token, {
            "Range-Unit": "items",
            "Range": f"{offset}-{page_end}",
            "Prefer": "count=exact",
        })
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/journal_fills",
            headers=headers,
            params=params,
            timeout=timeout,
        )
        # 200 (exact fit) and 206 (partial content) are both success for Range reads.
        if resp.status_code not in (200, 206):
            raise RuntimeError(f"_paginated_get: {resp.status_code} {resp.text[:200]}")
        batch = resp.json()
        out.extend(_coerce(r) for r in batch)
        if len(batch) < _PAGE_SIZE:
            break
        offset += _PAGE_SIZE
        if cap is not None and len(out) >= cap:
            return out[:cap]
    return out


def _broker_rows(rows: list[dict], filters: dict | None) -> list[dict]:
    broker = (filters or {}).get("broker")
    if broker not in {"vest", "ibkr"}:
        return rows
    return [row for row in rows if (row.get("source") == "vest_csv") == (broker == "vest")]


def fetch_user_fills(bearer_token: str, filters: dict | None = None,
                     limit: int | None = None,
                     columns: str = _FILL_COLUMNS_MIN) -> list[dict]:
    """Read user's fills via PostgREST. RLS enforces user scoping."""
    params: list[tuple[str, str]] = []
    filters = filters or {}
    if filters.get("broker") == "vest":
        params.append(("source", "eq.vest_csv"))
    elif filters.get("broker") == "ibkr":
        params.append(("or", "(source.is.null,source.neq.vest_csv)"))
    if filters.get("from"):
        params.append(("trade_date", f"gte.{filters['from']}"))
    if filters.get("to"):
        params.append(("trade_date", f"lte.{filters['to']}"))
    if filters.get("asset_class"):
        params.append(("asset_class", f"eq.{filters['asset_class']}"))
    if filters.get("symbol"):
        # underlying match OR symbol match
        params.append(("or", f"(symbol.eq.{filters['symbol']},underlying.eq.{filters['symbol']})"))
    params.append(("order", "datetime.desc"))
    return _paginated_get(bearer_token, params, cap=limit, timeout=15, columns=columns)


# Warm-instance cache for fetch_all_user_fills. Vercel recycles between invocations
# so this is best-effort, but when warm it coalesces the four journal-page endpoints
# (stats/fills/equity/calendar) fired in parallel on every refresh. Keyed by bearer
# token — tokens rotate ~hourly so natural expiry is built in.
_FILLS_CACHE: dict[str, tuple[float, list[dict]]] = {}
_FILLS_CACHE_TTL = 60.0  # seconds


def fetch_all_user_fills(bearer_token: str) -> list[dict]:
    """Whole-history fetch (for round-trip matching). No date filter."""
    import time
    now = time.time()
    cached = _FILLS_CACHE.get(bearer_token)
    if cached and cached[0] > now:
        return cached[1]
    rows = _paginated_get(bearer_token, [("order", "datetime.asc")], timeout=30)
    _FILLS_CACHE[bearer_token] = (now + _FILLS_CACHE_TTL, rows)
    # Evict expired entries so the cache doesn't grow unbounded across rotations.
    for k in list(_FILLS_CACHE.keys()):
        if _FILLS_CACHE[k][0] <= now:
            _FILLS_CACHE.pop(k, None)
    return rows


def fetch_fills_window(bearer_token: str, from_iso: str,
                       to_iso: str | None = None) -> list[dict]:
    """
    Pull only fills in [from_iso, to_iso]. Used by day/week/calendar endpoints
    so we don't drag the user's entire history over the wire on every page
    refresh. The caller is responsible for picking a lookback generous enough
    to include the opening fills of any round-trip that closes inside the
    window — 180 days covers nearly all options and most stock swings.
    """
    params: list[tuple[str, str]] = [("trade_date", f"gte.{from_iso}")]
    if to_iso:
        params.append(("trade_date", f"lte.{to_iso}"))
    params.append(("order", "datetime.asc"))
    return _paginated_get(bearer_token, params, timeout=20)


def _latest_fill_datetime(bearer_token: str, user_id: str) -> str | None:
    """Cheapest possible 'where did we leave off' probe — one row, one column."""
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/journal_fills",
        headers=_rest_headers(bearer_token),
        params=[
            ("user_id", f"eq.{user_id}"),
            ("select", "datetime"),
            ("order", "datetime.desc"),
            ("limit", "1"),
        ],
        timeout=10,
    )
    if resp.status_code != 200:
        return None
    rows = resp.json() or []
    return (rows[0].get("datetime") if rows else None)


def insert_fills(bearer_token: str, user_id: str, rows: list[dict]) -> dict:
    """
    Bulk upsert. Uses return=minimal so we don't pay the egress of receiving
    every inserted row back. Returns {inserted, skipped, updated}; 'inserted'
    here means "sent to the server" since minimal doesn't tell us which were
    new vs merged — the caller filters duplicates beforehand anyway.
    """
    if not rows:
        return {"inserted": 0, "skipped": 0, "updated": 0}

    for r in rows:
        r["user_id"] = user_id

    CHUNK = 500
    posted = 0
    for i in range(0, len(rows), CHUNK):
        chunk = rows[i:i + CHUNK]
        # PostgREST (PGRST102) requires every row in a bulk insert to have the
        # exact same set of keys. Build the union and fill missing keys with None.
        all_keys: set[str] = set()
        for r in chunk:
            all_keys.update(r.keys())
        chunk = [{k: r.get(k) for k in all_keys} for r in chunk]
        resp = requests.post(
            f"{SUPABASE_URL}/rest/v1/journal_fills"
            "?on_conflict=user_id,trade_id,datetime,symbol,quantity,trade_price",
            headers=_rest_headers(bearer_token, {
                "Prefer": "return=minimal,resolution=merge-duplicates",
            }),
            data=json.dumps(chunk),
            timeout=60,
        )
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"insert_fills: {resp.status_code} {resp.text[:300]}")
        posted += len(chunk)

    return {"inserted": posted, "skipped": 0, "updated": 0}


def import_vest_csv(bearer_token: str, user_id: str, text: str) -> dict:
    rows, ignored = trade_journal.parse_vest_csv(text, user_id)
    # Query only this user's Vest identities; RLS remains in force.
    existing = _paginated_get(bearer_token,
        [("user_id", "eq." + user_id), ("source", "eq.vest_csv"), ("order", "id.asc")],
        columns="trade_id") if rows else []
    known = {r["trade_id"] for r in existing}
    fresh = [r for r in rows if r["trade_id"] not in known]
    inserted = 0
    for i in range(0, len(fresh), 500):
        response = requests.post(
            f"{SUPABASE_URL}/rest/v1/journal_fills?on_conflict=user_id,trade_id,datetime,symbol,quantity,trade_price&select=id",
            headers=_rest_headers(bearer_token, {"Prefer": "return=representation,resolution=ignore-duplicates"}),
            data=json.dumps(fresh[i:i + 500]), timeout=60)
        if response.status_code not in (200, 201):
            raise RuntimeError("Unable to import Vest trades. Retry the same file safely.")
        inserted += len(response.json())
    _FILLS_CACHE.pop(bearer_token, None)
    return {"ok": True, "broker": "Vest", "inserted": inserted,
            "skipped": len(rows) - inserted, "ignored": ignored,
            "accounts": len({r["account"] for r in rows})}


def delete_all_user_fills(bearer_token: str, user_id: str) -> int:
    resp = requests.delete(
        f"{SUPABASE_URL}/rest/v1/journal_fills",
        headers=_rest_headers(bearer_token, {"Prefer": "return=representation"}),
        params=[("user_id", f"eq.{user_id}")],
        timeout=30,
    )
    if resp.status_code not in (200, 204):
        raise RuntimeError(f"delete_all_user_fills: {resp.status_code} {resp.text[:200]}")
    return len(resp.json()) if resp.content else 0


# ---------- analytics (reuse pure-Python helpers from trade_journal.py) ----------

def _normalize_row_for_insert(raw: dict, user_id: str) -> dict:
    """Run IBKR's raw row through the shared normalizer and tag with user_id."""
    row = trade_journal._normalize_row(raw)
    row["user_id"] = user_id
    row["source"] = row.get("source") or "ibkr_flex"
    row["imported_at"] = datetime.now(timezone.utc).isoformat()
    return row


def _parse_flex_and_normalize(raw_text: str, user_id: str) -> list[dict]:
    """Auto-detect CSV vs XML, extract rows, normalize each for insertion."""
    stripped = raw_text.lstrip()
    out: list[dict] = []
    if stripped.startswith("<"):
        for raw in trade_journal._parse_flex_xml(raw_text):
            nr = _normalize_row_for_insert(raw, user_id)
            if nr.get("symbol") or nr.get("underlying"):
                out.append(nr)
    else:
        for raw in trade_journal._iter_csv_rows(raw_text):
            nr = _normalize_row_for_insert(raw, user_id)
            if nr.get("symbol") or nr.get("underlying"):
                out.append(nr)
    return out


def compute_stats(bearer_token: str, filters: dict | None = None) -> dict:
    """
    Aggregate stats for the dashboard. First tries the journal_stats RPC
    (server-side aggregation — ~1KB response). Falls back to the row-pull
    path if the RPC is unavailable (e.g. migration not yet applied).

    Note: the RPC computes aggregates over *close fills* (realized_pnl != 0)
    rather than building round-trip trades. For day-traders whose closes
    map 1:1 to trades this matches the trade-pair output to within a few
    cents. If exact round-trip pair matching is required, pass
    `filters['exact'] = True` to force the legacy row-pull path.
    """
    filters = filters or {}
    if not filters.get("exact") and not filters.get("broker"):
        rpc = _compute_stats_via_rpc(bearer_token, filters)
        if rpc is not None:
            return rpc
    rows = fetch_user_fills(bearer_token, filters, limit=100000)
    return _compute_stats_from_rows(rows)


def _compute_stats_via_rpc(bearer_token: str, filters: dict) -> dict | None:
    """Call journal_stats(p_from, p_to) RPC. Returns None on any failure so
    the caller can fall back to the row-pull path."""
    body = {
        "p_from": filters.get("from"),
        "p_to":   filters.get("to"),
    }
    try:
        resp = requests.post(
            f"{SUPABASE_URL}/rest/v1/rpc/journal_stats",
            headers=_rest_headers(bearer_token),
            data=json.dumps(body),
            timeout=10,
        )
        if resp.status_code != 200:
            return None
        out = resp.json()
        if not isinstance(out, dict):
            return None
        # Apply optional client-side filters that the RPC doesn't know about.
        # asset_class and symbol filters: degrade to row-pull path for now.
        if filters.get("asset_class") or filters.get("symbol"):
            return None
        return out
    except Exception:
        return None


def _vest_net_mode(rows: list[dict]) -> bool:
    return bool(rows) and all(r.get("source") == "vest_csv" for r in rows)


def _cash_totals(rows: list[dict]) -> tuple[float, float, float]:
    """Sum full-precision execution values; round only at display boundaries."""
    from math import fsum
    gross = fsum((r.get("realized_pnl") or 0.0) * (r.get("fx_rate_to_base") or 1.0) for r in rows)
    fees = fsum((r.get("commission") or 0.0) * (r.get("fx_rate_to_base") or 1.0) for r in rows)
    return gross, fees, gross + fees


def _vest_daily_amounts(rows: list[dict]) -> dict[str, float]:
    from collections import defaultdict
    groups = defaultdict(list)
    for row in rows:
        groups[row.get("trade_date") or ""].append(row)
    return {day: _cash_totals(fills)[2] for day, fills in groups.items()}


def recent_net_trades(bearer_token: str, filters: dict | None = None) -> list[dict]:
    rows = fetch_user_fills(bearer_token, filters, limit=100000)
    trades = trade_journal._build_trades(rows)
    return sorted([t for t in trades if not t.get("is_open")],
                  key=lambda t: t.get("close_datetime") or "", reverse=True)[:40]


def _compute_stats_from_rows(rows: list[dict]) -> dict:
    if not rows:
        return {
            "net_pnl": 0.0, "net_pnl_after_comm": 0.0,
            "gross_profit": 0.0, "gross_loss": 0.0,
            "commissions": 0.0, "fill_count": 0, "trade_count": 0, "close_count": 0,
            "wins": 0, "losses": 0, "win_rate": 0.0, "profit_factor": 0.0,
            "avg_win": 0.0, "avg_loss": 0.0, "expectancy": 0.0,
            "best_trade": 0.0, "worst_trade": 0.0,
            "by_symbol": [], "by_day": [], "by_asset_class": [],
            "base_currency_applied": False,
        }
    net_mode = _vest_net_mode(rows)
    trades = trade_journal._build_trades(rows)
    has_fx = any((r.get("fx_rate_to_base") or 0) for r in rows)
    pnls = [t["net_pnl"] if net_mode else t["gross_pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_profit = sum(wins)
    gross_loss = sum(losses)
    commissions = sum(t["commission"] for t in trades)

    by_symbol: dict[str, dict[str, float]] = {}
    by_day: dict[str, float] = {}
    by_class: dict[str, float] = {}
    for t in trades:
        sym = t["underlying"] or t["symbol"] or "UNKNOWN"
        d = t["close_date"] or ""
        ac = t["asset_class"] or "UNKNOWN"
        pnl = t["net_pnl"] if net_mode else t["gross_pnl"]
        bucket = by_symbol.setdefault(sym, {"pnl": 0.0, "count": 0, "wins": 0})
        bucket["pnl"] += pnl
        bucket["count"] += 1
        if pnl > 0:
            bucket["wins"] += 1
        by_day[d] = by_day.get(d, 0.0) + pnl
        by_class[ac] = by_class.get(ac, 0.0) + pnl

    total_pnl = sum(pnls)
    after_comm = total_pnl + commissions
    if net_mode:
        _, commissions, total_pnl = _cash_totals(rows)
        after_comm = total_pnl
        by_day = _vest_daily_amounts(rows)
        # Totals include entry fees even on positions that remain open.
        for bucket in by_symbol.values():
            bucket["pnl"] = 0.0
        by_class = {}
        for row in rows:
            sym = row.get("underlying") or row.get("symbol") or "UNKNOWN"
            bucket = by_symbol.setdefault(sym, {"pnl": 0.0, "count": 0, "wins": 0})
            amount = _cash_totals([row])[2]
            bucket["pnl"] += amount
            ac = row.get("asset_class") or "UNKNOWN"
            by_class[ac] = by_class.get(ac, 0.0) + amount
    return {
        "net_pnl": round(total_pnl, 2),
        "net_pnl_after_comm": round(after_comm, 2),
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "commissions": round(commissions, 2),
        "fill_count": len(rows),
        "trade_count": len(trades),
        "close_count": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(trades) * 100, 2) if trades else 0.0,
        "profit_factor": round(gross_profit / abs(gross_loss), 3) if gross_loss else 0.0,
        "avg_win": round(gross_profit / len(wins), 2) if wins else 0.0,
        "avg_loss": round(gross_loss / len(losses), 2) if losses else 0.0,
        "expectancy": round(sum(pnls) / len(pnls), 2) if pnls else 0.0,
        "best_trade": round(max(pnls), 2) if pnls else 0.0,
        "worst_trade": round(min(pnls), 2) if pnls else 0.0,
        "by_symbol": sorted(
            [{"symbol": k, **v, "pnl": round(v["pnl"], 2)} for k, v in by_symbol.items()],
            key=lambda x: x["pnl"], reverse=True,
        ),
        "by_day": sorted(
            [{"date": k, "pnl": round(v, 2)} for k, v in by_day.items() if k],
            key=lambda x: x["date"],
        ),
        "by_asset_class": sorted(
            [{"asset_class": k, "pnl": round(v, 2)} for k, v in by_class.items()],
            key=lambda x: x["pnl"], reverse=True,
        ),
        "base_currency_applied": has_fx,
    }


def equity_curve(bearer_token: str, filters: dict | None = None) -> list[dict]:
    stats = compute_stats(bearer_token, filters)
    running = 0.0
    curve = []
    for pt in stats["by_day"]:
        running += pt["pnl"]
        curve.append({"date": pt["date"], "pnl": pt["pnl"], "equity": round(running, 2)})
    return curve


def calendar_month(bearer_token: str, year: int, month: int,
                   filters: dict | None = None) -> dict:
    import calendar as cal
    from datetime import date, timedelta

    first_day = datetime(year, month, 1).date().isoformat()
    last_day_num = cal.monthrange(year, month)[1]
    last_day = datetime(year, month, last_day_num).date().isoformat()
    cutoff = (date(year, month, 1) - timedelta(days=180)).isoformat()
    rows = _broker_rows(fetch_fills_window(bearer_token, cutoff, last_day), filters)
    trades = trade_journal._build_trades(rows)

    # Attribute each trade's realized P/L to the day the fill actually
    # occurred — not the day the position cycle ended. For multi-day
    # positions (e.g. a stock partial-closed over several days), the
    # legacy logic dumped the whole cycle's P/L onto close_date which
    # over-reported that day. Mirrors the fix applied in day_detail.
    per_day: dict[str, dict] = {}
    for t in trades:
        close_d = t["close_date"] or ""
        # Only consider cycles whose close lands in our month window —
        # this keeps us from re-attributing P/L from cycles that closed
        # in some prior month but had a partial close in this month.
        # (For those rare cross-month positions, the prior-month partial
        # close still won't appear here, matching how IBKR groups by
        # statement period anyway.)
        if not close_d or not (first_day <= close_d <= last_day):
            continue
        fills = _fills_for_trade(rows, t.get("account") or "", t["symbol"],
                                 t.get("open_datetime"), t.get("close_datetime"))
        for f in fills:
            fd = f.get("trade_date") or ""
            if not fd or not (first_day <= fd <= last_day):
                continue
            fx = f.get("fx_rate_to_base") or 1.0
            fill_pnl = (f.get("realized_pnl") or 0.0) * fx
            if fill_pnl == 0:
                continue
            bucket = per_day.setdefault(fd, {"pnl": 0.0, "trades": 0, "wins": 0,
                                             "_trade_keys": set()})
            bucket["pnl"] += fill_pnl
            # Count this trade once per day (a cycle with three closes on
            # the same day still counts as 1 trade for that day).
            tk = (t.get("account") or "", t["symbol"], t.get("close_datetime") or "")
            if tk not in bucket["_trade_keys"]:
                bucket["_trade_keys"].add(tk)
                bucket["trades"] += 1
                if fill_pnl > 0:
                    bucket["wins"] += 1
    # Drop the helper set before serialising.
    for b in per_day.values():
        b.pop("_trade_keys", None)

    if _vest_net_mode(rows):
        amounts = _vest_daily_amounts(rows)
        for day, amount in amounts.items():
            if first_day <= day <= last_day:
                bucket = per_day.setdefault(day, {"pnl": 0.0, "trades": 0, "wins": 0})
                bucket.update(pnl=amount, trades=0, wins=0)
        for trade in trades:
            fills = _fills_for_trade(rows, trade.get("account") or "", trade["symbol"],
                                     trade.get("open_datetime"), trade.get("close_datetime"))
            for day, amount in _vest_daily_amounts(fills).items():
                if day in per_day:
                    per_day[day]["trades"] += 1
                    per_day[day]["wins"] += int(amount > 0)

    days = []
    for day in range(1, last_day_num + 1):
        date_iso = datetime(year, month, day).date().isoformat()
        b = per_day.get(date_iso)
        if b:
            win_rate = (b["wins"] / b["trades"] * 100) if b["trades"] else 0.0
            days.append({
                "date": date_iso, "day": day,
                "pnl": round(b["pnl"], 2),
                "trades": b["trades"],
                "win_rate": round(win_rate, 2),
            })
        else:
            days.append({"date": date_iso, "day": day, "pnl": 0.0, "trades": 0, "win_rate": 0.0})

    weeks: list[dict] = []
    cal.setfirstweekday(cal.SUNDAY)
    for week in cal.monthcalendar(year, month):
        pnl = 0.0
        active = 0
        for d in week:
            if d == 0:
                continue
            b = per_day.get(datetime(year, month, d).date().isoformat())
            if b and (b["trades"] or b["pnl"]):
                pnl += b["pnl"]
                active += 1
        weeks.append({"pnl": round(pnl, 2), "active_days": active})

    first_weekday = datetime(year, month, 1).weekday()
    lead_blank = (first_weekday + 1) % 7

    month_pnl = round(sum(d["pnl"] for d in days), 2)
    if _vest_net_mode(rows):
        month_pnl = round(_cash_totals([r for r in rows if first_day <= (r.get("trade_date") or "") <= last_day])[2], 2)
    month_active = sum(1 for d in days if d["trades"])

    return {
        "year": year, "month": month,
        "month_name": cal.month_name[month],
        "days": days, "weeks": weeks,
        "month_pnl": month_pnl, "active_days": month_active,
        "lead_blank": lead_blank,
    }


def current_open_positions(bearer_token: str, filters: dict | None = None) -> dict:
    """
    Return every position that's still open (net qty != 0) at end-of-fills,
    globally — used by the "Open positions" tab.

    For each bucket we walk fills chronologically until the current cycle
    (last stretch from position=0 to whatever remains). The cycle's fills
    are summed into a floating P&L estimate using per-fill mtm_pnl in base
    currency. Excludes CASH/FX.
    """
    rows = _broker_rows(fetch_all_user_fills(bearer_token), filters)
    from collections import defaultdict
    buckets: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        if (r.get("asset_class") or "") == "CASH":
            continue
        key = ((r.get("account") or ""), (r.get("symbol") or r.get("underlying") or ""))
        if not key[1]:
            continue
        buckets[key].append(r)

    out: list[dict] = []
    for (account, symbol), fills in buckets.items():
        fills.sort(key=lambda x: (x.get("datetime") or "", x.get("id") or 0))
        position = 0.0
        cycle_fills: list[dict] = []
        cycle_open_fill = None
        for f in fills:
            qty = f.get("quantity") or 0.0
            if qty == 0:
                continue
            if position == 0:
                cycle_fills = []
                cycle_open_fill = f
            position += qty
            cycle_fills.append(f)
            if abs(position) < 1e-9:
                position = 0.0
                cycle_fills = []
                cycle_open_fill = None
        if cycle_open_fill and abs(position) >= 1e-9:
            mtm = 0.0
            cost_basis = 0.0
            for f in cycle_fills:
                fx = f.get("fx_rate_to_base") or 1.0
                mtm += (f.get("mtm_pnl") or 0.0) * fx
                # Signed cost basis in base ccy: qty × price × multiplier × fx
                qty = f.get("quantity") or 0.0
                price = f.get("trade_price") or 0.0
                mult = f.get("multiplier") or 1.0
                cost_basis += qty * price * mult * fx
            metrics = _trade_metrics(cycle_fills)
            out.append({
                "account": account,
                "symbol": symbol,
                "underlying": cycle_open_fill.get("underlying") or symbol,
                "asset_class": cycle_open_fill.get("asset_class"),
                "put_call": cycle_open_fill.get("put_call"),
                "strike": cycle_open_fill.get("strike"),
                "expiry": cycle_open_fill.get("expiry"),
                "multiplier": cycle_open_fill.get("multiplier"),
                "open_datetime": cycle_open_fill.get("datetime"),
                "open_date": cycle_open_fill.get("trade_date"),
                "fill_count": len(cycle_fills),
                "position_qty": round(position, 4),
                "avg_entry_price": metrics["avg_entry_price"],
                "cost_basis_base": round(cost_basis, 2),
                "floating_pnl": round(_cash_totals(cycle_fills)[2], 2) if _vest_net_mode(cycle_fills) else round(mtm, 2),
                "gross_pnl": round(_cash_totals(cycle_fills)[0], 2) if _vest_net_mode(cycle_fills) else round(mtm, 2),
                "commission": round(_cash_totals(cycle_fills)[1], 2) if _vest_net_mode(cycle_fills) else 0.0,
                "fills": [_fill_summary(f) for f in cycle_fills],
            })
    out.sort(key=lambda p: p.get("open_datetime") or "", reverse=True)
    return {"positions": out, "count": len(out)}


def _open_positions_opened_on(rows: list[dict], date_iso: str) -> list[dict]:
    """
    Return positions that are still open AND whose current cycle started on
    `date_iso`. Used to list in-progress trades alongside closed ones in the
    day detail view (TradeZella-style — "(open)" rows).

    A cycle is a stretch of fills starting from position=0 going non-zero. If
    the most recent cycle for a (account, symbol) bucket never returns to zero
    by the end of available fills, it's an "open" position. If its first fill
    lands on date_iso, we surface it for that day.
    """
    from collections import defaultdict
    buckets: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        if (r.get("asset_class") or "") == "CASH":
            continue
        key = ((r.get("account") or ""), (r.get("symbol") or r.get("underlying") or ""))
        if not key[1]:
            continue
        buckets[key].append(r)

    out: list[dict] = []
    for (account, symbol), fills in buckets.items():
        fills.sort(key=lambda x: (x.get("datetime") or "", x.get("id") or 0))
        position = 0.0
        cycle_fills: list[dict] = []
        cycle_open_fill = None
        for f in fills:
            qty = f.get("quantity") or 0.0
            if qty == 0:
                continue
            if position == 0:
                cycle_fills = []
                cycle_open_fill = f
            position += qty
            cycle_fills.append(f)
            if abs(position) < 1e-9:
                position = 0.0
                cycle_fills = []
                cycle_open_fill = None
        # After all fills: if position still non-zero, the last cycle is open.
        if cycle_open_fill and abs(position) >= 1e-9:
            open_date = cycle_open_fill.get("trade_date")
            if open_date == date_iso:
                mtm = 0.0
                for f in cycle_fills:
                    fx = f.get("fx_rate_to_base") or 1.0
                    mtm += (f.get("mtm_pnl") or 0.0) * fx
                out.append({
                    "account": account,
                    "symbol": symbol,
                    "underlying": cycle_open_fill.get("underlying") or symbol,
                    "asset_class": cycle_open_fill.get("asset_class"),
                    "open_datetime": cycle_open_fill.get("datetime"),
                    "open_date": open_date,
                    "fill_count": len(cycle_fills),
                    "position_qty": round(position, 4),
                    "floating_pnl": round(mtm, 2),
                })
    return out


def _fills_for_trade(rows: list[dict], account: str, symbol: str,
                     open_iso: str | None, close_iso: str | None) -> list[dict]:
    """Return the individual IBKR fills that make up a single trade cycle."""
    if not symbol:
        return []
    out = []
    for r in rows:
        if (r.get("account") or "") != (account or ""):
            continue
        row_sym = r.get("symbol") or r.get("underlying") or ""
        if row_sym != symbol:
            continue
        dt = r.get("datetime") or ""
        if open_iso and dt and dt < open_iso:
            continue
        if close_iso and dt and dt > close_iso:
            continue
        out.append(r)
    return out


def _fill_summary(fill: dict) -> dict:
    """Trim an IBKR fill down to the fields the trade-detail UI needs."""
    return {
        "datetime": fill.get("datetime"),
        "quantity": fill.get("quantity"),
        "trade_price": fill.get("trade_price"),
        "proceeds": fill.get("proceeds"),
        "commission": fill.get("commission"),
        "realized_pnl": fill.get("realized_pnl"),
        "mtm_pnl": fill.get("mtm_pnl"),
        "buy_sell": fill.get("buy_sell"),
        "open_close": fill.get("open_close"),
    }


def _trade_metrics(fills: list[dict]) -> dict:
    """Average entry / exit price, gross quantity, qty still held (signed).

    Buckets each fill as opening or closing using IBKR's `open_close` flag when
    present, falling back to "same sign as the first fill in the cycle" so short
    entries (sell-to-open then buy-to-close) compute correctly.
    """
    # Find the sign of the first non-zero fill — that's the cycle's entry side.
    entry_sign = 0
    for f in fills:
        q = f.get("quantity") or 0.0
        if q != 0:
            entry_sign = 1 if q > 0 else -1
            break

    open_qty = 0.0
    open_notional = 0.0
    close_qty = 0.0
    close_notional = 0.0
    net_qty = 0.0
    for f in fills:
        q = f.get("quantity") or 0.0
        p = f.get("trade_price") or 0.0
        net_qty += q
        oc = f.get("open_close")
        if oc in ("O", "C"):
            is_open = oc == "O"
        else:
            is_open = entry_sign == 0 or ((q > 0) == (entry_sign > 0))
        aq = abs(q)
        if is_open:
            open_qty += aq
            open_notional += aq * p
        else:
            close_qty += aq
            close_notional += aq * p
    avg_entry = (open_notional / open_qty) if open_qty else None
    avg_exit = (close_notional / close_qty) if close_qty else None
    return {
        "avg_entry_price": round(avg_entry, 4) if avg_entry is not None else None,
        "avg_exit_price": round(avg_exit, 4) if avg_exit is not None else None,
        "qty_opened": round(open_qty, 4),
        "qty_closed": round(close_qty, 4),
        "net_qty": round(net_qty, 4),
    }


def _entry_basis_base(trade_fills: list[dict]) -> float | None:
    """Entry cost of a round-trip in account-base currency, from opening fills.

    ROI must divide realized P/L (already converted to base currency by
    _build_trades) by the *entry* notional. The old code took the basis from a
    single `meta` fill, which for a closed option is the near-zero CLOSING fill
    (e.g. $0.08) — producing impossible ROIs like -63000%. Bucket open vs close
    exactly like _trade_metrics, then sum entry notional × multiplier × FX.
    """
    entry_sign = 0
    for f in trade_fills:
        q = f.get("quantity") or 0.0
        if q != 0:
            entry_sign = 1 if q > 0 else -1
            break
    basis = 0.0
    for f in trade_fills:
        q = f.get("quantity") or 0.0
        oc = f.get("open_close")
        if oc in ("O", "C"):
            is_open = oc == "O"
        else:
            is_open = entry_sign == 0 or ((q > 0) == (entry_sign > 0))
        if not is_open:
            continue
        price = f.get("trade_price") or 0.0
        mult = f.get("multiplier") or 1.0
        fx = f.get("fx_rate_to_base") or 1.0
        basis += abs(q) * price * mult * fx
    return basis or None


# Locked trading rules — see memory/feedback_trading_rules.md. We surface the
# behaviours that drained the account as badges on each trade so a rule-break is
# visible the moment it's reviewed. R5 (>2% OTM) and R7 (off-scan) need spot /
# the scan log and stay a live check.
RULE_MAX_POSITION_USD = 4000.0   # R2  max entry notional
RULE_STOP_PCT = -25.0            # R3  -25% premium stop
RULE_ADD_DOWN_TRIGGER = 0.98     # R1  later open <=98% of an earlier open
RULE_FIRST15_START = "09:30"     # R6  no entries in the first 15 minutes
RULE_FIRST15_END = "09:45"


def _rule_flags(trade_fills: list[dict], roi: float | None) -> list[str]:
    """Tag a round-trip with the locked-rule violations its fills reveal."""
    opens = [f for f in trade_fills if (f.get("open_close") or "").upper() == "O"]
    opens.sort(key=lambda f: f.get("datetime") or "")
    flags: list[str] = []

    # R1 — added to a loser (a later open filled below an earlier one)
    prices = [f.get("trade_price") or 0.0 for f in opens]
    if len(prices) > 1:
        peak = prices[0]
        for p in prices[1:]:
            if p and peak and p <= peak * RULE_ADD_DOWN_TRIGGER:
                flags.append("ADDED-DOWN")
                break
            peak = max(peak, p)

    # R2 — oversized (entry notional in instrument currency, i.e. USD)
    notional = sum(abs(f.get("quantity") or 0.0) * (f.get("trade_price") or 0.0)
                   * (f.get("multiplier") or 1.0) for f in opens)
    if notional > RULE_MAX_POSITION_USD:
        flags.append("OVERSIZED")

    # R3 — stop blown past -25%
    if roi is not None and roi < RULE_STOP_PCT:
        flags.append("STOP-BLOWN")

    # R4 — held overnight (fills span more than one trade date)
    dates = {f.get("trade_date") for f in trade_fills if f.get("trade_date")}
    if len(dates) > 1:
        flags.append("OVERNIGHT")

    # R6 — entered in the first 15 minutes
    if opens:
        dt0 = opens[0].get("datetime") or ""
        hhmm = dt0[11:16] if len(dt0) >= 16 else ""
        if RULE_FIRST15_START <= hhmm < RULE_FIRST15_END:
            flags.append("OPEN-CHASE")

    return flags


def _slice_pnl_for_day(trade_fills: list[dict], date_iso: str) -> tuple[float, float]:
    """
    Return (realized_pnl, commission) for the portion of a position cycle's
    fills that occurred on `date_iso`. Multi-day positions otherwise roll the
    entire cycle's P/L onto the close date, which over-reports the daily
    number. Values are in account-base currency.
    """
    realized = 0.0
    commission = 0.0
    for f in trade_fills:
        if (f.get("trade_date") or "") != date_iso:
            continue
        fx = f.get("fx_rate_to_base") or 1.0
        realized   += (f.get("realized_pnl") or 0.0) * fx
        commission += (f.get("commission")   or 0.0) * fx
    return realized, commission


def day_detail(bearer_token: str, date_iso: str, filters: dict | None = None) -> dict:
    # Windowed fetch: 180 days before the target date covers the opening fill
    # of any round-trip that closes on date_iso. _open_positions_opened_on
    # only surfaces positions whose cycle's first fill lands on date_iso, so
    # the window is sufficient for that path too.
    from datetime import date as _date, timedelta
    target = _date.fromisoformat(date_iso)
    cutoff = (target - timedelta(days=180)).isoformat()
    rows = _broker_rows(fetch_fills_window(bearer_token, cutoff, date_iso), filters)
    net_mode = _vest_net_mode(rows)
    trades = trade_journal._build_trades(rows)
    day_trades = [t for t in trades if t["close_date"] == date_iso]
    day_rows = [r for r in rows if r.get("trade_date") == date_iso and r.get("asset_class") != "CASH"]
    open_positions = _open_positions_opened_on(rows, date_iso)

    # Restrict each trade's reported P/L to the slice that landed on date_iso.
    # Position cycles that span multiple days (e.g. a stock partially closed
    # over a week) otherwise dump the entire cycle's realized P/L onto the
    # close date, over-reporting the day. Matches IBKR's per-day attribution.
    for t in day_trades:
        fills = _fills_for_trade(rows, t.get("account") or "", t["symbol"],
                                 t.get("open_datetime"), t.get("close_datetime"))
        day_pnl, day_comm = _slice_pnl_for_day(fills, date_iso)
        t["gross_pnl"] = day_pnl
        t["realized_pnl"] = day_pnl
        t["commission"] = day_comm
        t["net_pnl"] = round(day_pnl + day_comm, 2)
        t["is_win"] = day_pnl > 0

    pnls = [t["net_pnl"] if net_mode else t["gross_pnl"] for t in day_trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_profit = sum(wins)
    gross_loss = sum(losses)
    commissions = sum(t["commission"] for t in day_trades)
    volume = sum(abs(r.get("quantity") or 0.0) for r in day_rows)

    intraday = []
    running = 0.0
    for t in sorted(day_trades, key=lambda x: x["close_datetime"] or ""):
        running += t["gross_pnl"]
        intraday.append({"t": t["close_datetime"], "equity": round(running, 2)})

    if net_mode:
        intraday = []
        running = 0.0
        for fill in sorted(day_rows, key=lambda f: f.get("datetime") or ""):
            running += _cash_totals([fill])[2]
            intraday.append({"t": fill["datetime"], "equity": round(running, 2)})

    meta_by_symbol = {}
    for r in day_rows:
        meta_by_symbol.setdefault(r.get("symbol"), r)

    trades_out = []
    for t in day_trades:
        open_iso = t["open_datetime"] or t["close_datetime"] or ""
        time_str = _fmt_display_time(open_iso)
        meta = meta_by_symbol.get(t["symbol"], {})
        is_opt = meta.get("asset_class") in ("OPT", "FOP")
        side = (meta.get("put_call") or "").upper() if is_opt else ""
        if is_opt and side == "C":
            side = "CALL"
        elif is_opt and side == "P":
            side = "PUT"
        if not is_opt:
            side = (meta.get("buy_sell") or "").upper()
        strike = meta.get("strike")
        expiry = meta.get("expiry")
        if is_opt and expiry and strike is not None:
            y, m, d = str(expiry).split("-")
            strike_s = str(int(strike)) if float(strike).is_integer() else f"{strike:.2f}".rstrip("0").rstrip(".")
            pc = "PUT" if meta.get("put_call") == "P" else "CALL" if meta.get("put_call") == "C" else ""
            instrument = f"{m}-{d}-{y} {strike_s} {pc}".strip()
        else:
            instrument = t["underlying"] or t["symbol"]
        trade_fills = _fills_for_trade(
            rows, t.get("account") or "", t["symbol"],
            t.get("open_datetime"), t.get("close_datetime"),
        )
        tmetrics = _trade_metrics(trade_fills)
        # ROI = P/L ÷ ENTRY notional (opening fills), both in base currency.
        basis = _entry_basis_base(trade_fills)
        roi = ((t["net_pnl"] if net_mode else t["gross_pnl"]) / basis * 100.0) if basis else None
        trades_out.append({
            "time": time_str,
            "ticker": t["underlying"] or t["symbol"],
            "symbol": t["symbol"],
            "side": side,
            "instrument": instrument,
            "asset_class": meta.get("asset_class"),
            "strike": meta.get("strike"),
            "expiry": meta.get("expiry"),
            "put_call": meta.get("put_call"),
            "multiplier": meta.get("multiplier"),
            "currency": meta.get("currency"),
            "fill_count": t["fill_count"],
            "net_pnl": t["net_pnl"] if net_mode else t["gross_pnl"],
            "gross_pnl": t["gross_pnl"],
            "net_after_comm": t["net_pnl"],
            "realized_pnl": t["realized_pnl"],
            "commission": t["commission"],
            "net_roi": round(roi, 2) if roi is not None else None,
            "rule_flags": _rule_flags(trade_fills, roi),
            "is_open": False,
            "open_datetime": t.get("open_datetime"),
            "close_datetime": t.get("close_datetime"),
            "avg_entry_price": tmetrics["avg_entry_price"],
            "avg_exit_price": tmetrics["avg_exit_price"],
            "qty_opened": tmetrics["qty_opened"],
            "qty_closed": tmetrics["qty_closed"],
            "fills": [_fill_summary(f) for f in trade_fills],
        })

    for op in open_positions:
        open_iso = op.get("open_datetime") or ""
        time_str = _fmt_display_time(open_iso)
        meta = meta_by_symbol.get(op["symbol"], {})
        is_opt = op.get("asset_class") in ("OPT", "FOP")
        side = "CALL" if meta.get("put_call") == "C" else "PUT" if meta.get("put_call") == "P" else ""
        if not is_opt:
            side = (meta.get("buy_sell") or "").upper()
        strike = meta.get("strike")
        expiry = meta.get("expiry")
        if is_opt and expiry and strike is not None:
            y, m, d = str(expiry).split("-")
            strike_s = str(int(strike)) if float(strike).is_integer() else f"{strike:.2f}".rstrip("0").rstrip(".")
            instrument = f"{m}-{d}-{y} {strike_s} {side}".strip()
        else:
            instrument = op["underlying"] or op["symbol"]
        open_fills = _fills_for_trade(
            rows, op.get("account") or "", op["symbol"],
            op.get("open_datetime"), None,
        )
        omet = _trade_metrics(open_fills)
        trades_out.append({
            "time": time_str,
            "ticker": op["underlying"] or op["symbol"],
            "symbol": op["symbol"],
            "side": side,
            "instrument": instrument,
            "asset_class": op.get("asset_class"),
            "strike": meta.get("strike"),
            "expiry": meta.get("expiry"),
            "put_call": meta.get("put_call"),
            "multiplier": meta.get("multiplier"),
            "currency": meta.get("currency"),
            "fill_count": op["fill_count"],
            "net_pnl": round(_cash_totals(open_fills)[2], 2) if net_mode else op["floating_pnl"],
            "gross_pnl": round(_cash_totals(open_fills)[0], 2) if net_mode else op["floating_pnl"],
            "net_after_comm": round(_cash_totals(open_fills)[2], 2) if net_mode else op["floating_pnl"],
            "realized_pnl": round(_cash_totals(open_fills)[0], 2) if net_mode else 0.0,
            "commission": round(_cash_totals(open_fills)[1], 2) if net_mode else 0.0,
            "net_roi": None,
            "is_open": True,
            "position_qty": op["position_qty"],
            "open_datetime": op.get("open_datetime"),
            "close_datetime": None,
            "avg_entry_price": omet["avg_entry_price"],
            "avg_exit_price": omet["avg_exit_price"],
            "qty_opened": omet["qty_opened"],
            "qty_closed": omet["qty_closed"],
            "fills": [_fill_summary(f) for f in open_fills],
        })

    period_gross = sum(t["gross_pnl"] for t in day_trades)
    period_net = sum(pnls)
    after_comm = period_gross + commissions
    if net_mode:
        period_gross, commissions, period_net = _cash_totals(day_rows)
        after_comm = period_net

    return {
        "date": date_iso,
        "total_trades": len(day_trades) + len(open_positions),
        "open_count": len(open_positions),
        "fill_count": len(day_rows),
        "close_count": len(day_trades),
        "gross_pnl": round(period_gross, 2),
        "net_pnl": round(period_net, 2),
        "net_after_commissions": round(after_comm, 2),
        "commissions": round(commissions, 2),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(day_trades) * 100, 2) if day_trades else 0.0,
        "profit_factor": round(gross_profit / abs(gross_loss), 3) if gross_loss else 0.0,
        "volume": round(volume, 2),
        "intraday": intraday,
        "trades": trades_out,
    }


def week_detail(bearer_token: str, start_iso: str, filters: dict | None = None) -> dict:
    """Aggregate a Sun–Sat week for the Week view."""
    from datetime import timedelta

    start_dt = datetime.fromisoformat(start_iso).date()
    days_iso = [(start_dt + timedelta(days=i)).isoformat() for i in range(7)]
    end_iso = days_iso[-1]

    # Window = 180 days before the week start through the week end (same
    # rationale as day_detail — enough to see opens that closed this week).
    cutoff = (start_dt - timedelta(days=180)).isoformat()
    rows = _broker_rows(fetch_fills_window(bearer_token, cutoff, end_iso), filters)
    net_mode = _vest_net_mode(rows)
    trades = trade_journal._build_trades(rows)
    week_trades = [t for t in trades if t["close_date"] in days_iso]
    week_rows = [r for r in rows if r.get("trade_date") in days_iso and r.get("asset_class") != "CASH"]

    # Slice each trade's P/L to only the portion of its cycle that landed
    # inside this week (and on its respective day for the per-day breakdown).
    # Matches IBKR's per-day attribution — multi-day partial closes are no
    # longer rolled forward onto the close_date.
    per_day = {d: {"pnl": 0.0, "trades": 0, "wins": 0} for d in days_iso}
    for t in week_trades:
        fills = _fills_for_trade(rows, t.get("account") or "", t["symbol"],
                                 t.get("open_datetime"), t.get("close_datetime"))
        week_pnl_total = 0.0
        week_comm_total = 0.0
        for d in days_iso:
            d_pnl, d_comm = _slice_pnl_for_day(fills, d)
            if d_pnl == 0 and d_comm == 0:
                continue
            b = per_day[d]
            b["pnl"] += d_pnl + d_comm if net_mode else d_pnl
            b["trades"] += 1
            if (d_pnl + d_comm if net_mode else d_pnl) > 0:
                b["wins"] += 1
            week_pnl_total += d_pnl
            week_comm_total += d_comm
        # Override the cycle totals so downstream aggregates and the trade
        # list show only this week's slice.
        t["gross_pnl"] = round(week_pnl_total, 2)
        t["realized_pnl"] = round(week_pnl_total, 2)
        t["commission"] = round(week_comm_total, 2)
        t["net_pnl"] = round(week_pnl_total + week_comm_total, 2)
        t["is_win"] = week_pnl_total > 0

    if net_mode:
        for day, amount in _vest_daily_amounts(week_rows).items():
            per_day[day]["pnl"] = amount

    weekday_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    day_summaries = []
    for d in days_iso:
        dt = datetime.fromisoformat(d).date()
        b = per_day[d]
        win_rate = (b["wins"] / b["trades"] * 100) if b["trades"] else 0.0
        day_summaries.append({
            "date": d,
            "day": dt.day,
            "weekday": weekday_names[dt.weekday()],
            "pnl": round(b["pnl"], 2),
            "trades": b["trades"],
            "win_rate": round(win_rate, 2),
        })

    pnls = [t["net_pnl"] if net_mode else t["gross_pnl"] for t in week_trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_profit = sum(wins)
    gross_loss = sum(losses)
    commissions = sum(t["commission"] for t in week_trades)
    volume = sum(abs(r.get("quantity") or 0.0) for r in week_rows)
    max_profit = max(pnls) if pnls else 0.0
    max_loss = min(pnls) if pnls else 0.0

    meta_by_symbol = {}
    for r in week_rows:
        meta_by_symbol.setdefault(r.get("symbol"), r)

    trades_out = []
    for t in sorted(week_trades, key=lambda x: x["close_datetime"] or ""):
        open_iso = t["open_datetime"] or t["close_datetime"] or ""
        time_str = _fmt_display_time(open_iso)
        meta = meta_by_symbol.get(t["symbol"], {})
        is_opt = meta.get("asset_class") in ("OPT", "FOP")
        side = (meta.get("put_call") or "").upper() if is_opt else ""
        if is_opt and side == "C":
            side = "CALL"
        elif is_opt and side == "P":
            side = "PUT"
        if not is_opt:
            side = (meta.get("buy_sell") or "").upper()
        strike = meta.get("strike")
        expiry = meta.get("expiry")
        if is_opt and expiry and strike is not None:
            y, m, d = str(expiry).split("-")
            strike_s = str(int(strike)) if float(strike).is_integer() else f"{strike:.2f}".rstrip("0").rstrip(".")
            pc = "PUT" if meta.get("put_call") == "P" else "CALL" if meta.get("put_call") == "C" else ""
            instrument = f"{m}-{d}-{y} {strike_s} {pc}".strip()
        else:
            instrument = t["underlying"] or t["symbol"]
        trade_fills = _fills_for_trade(
            rows, t.get("account") or "", t["symbol"],
            t.get("open_datetime"), t.get("close_datetime"),
        )
        tmetrics = _trade_metrics(trade_fills)
        # ROI = P/L ÷ ENTRY notional (opening fills), both in base currency.
        basis = _entry_basis_base(trade_fills)
        roi = ((t["net_pnl"] if net_mode else t["gross_pnl"]) / basis * 100.0) if basis else None
        trades_out.append({
            "time": time_str,
            "trade_date": t["close_date"],
            "ticker": t["underlying"] or t["symbol"],
            "symbol": t["symbol"],
            "side": side,
            "instrument": instrument,
            "asset_class": meta.get("asset_class"),
            "strike": meta.get("strike"),
            "expiry": meta.get("expiry"),
            "put_call": meta.get("put_call"),
            "multiplier": meta.get("multiplier"),
            "currency": meta.get("currency"),
            "fill_count": t["fill_count"],
            "net_pnl": t["net_pnl"] if net_mode else t["gross_pnl"],
            "gross_pnl": t["gross_pnl"],
            "net_after_comm": t["net_pnl"],
            "realized_pnl": t["realized_pnl"],
            "commission": t["commission"],
            "net_roi": round(roi, 2) if roi is not None else None,
            "rule_flags": _rule_flags(trade_fills, roi),
            "is_open": False,
            "open_datetime": t.get("open_datetime"),
            "close_datetime": t.get("close_datetime"),
            "avg_entry_price": tmetrics["avg_entry_price"],
            "avg_exit_price": tmetrics["avg_exit_price"],
            "qty_opened": tmetrics["qty_opened"],
            "qty_closed": tmetrics["qty_closed"],
            "fills": [_fill_summary(f) for f in trade_fills],
        })

    period_gross = sum(t["gross_pnl"] for t in week_trades)
    period_net = sum(pnls)
    after_comm = period_gross + commissions
    if net_mode:
        period_gross, commissions, period_net = _cash_totals(week_rows)
        after_comm = period_net

    return {
        "start": start_iso,
        "end": end_iso,
        "days": day_summaries,
        "total_trades": len(week_trades),
        "gross_pnl": round(period_gross, 2),
        "net_pnl": round(period_net, 2),
        "commissions": round(commissions, 2),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(week_trades) * 100, 2) if week_trades else 0.0,
        "profit_factor": round(gross_profit / abs(gross_loss), 3) if gross_loss else 0.0,
        "volume": round(volume, 2),
        "max_profit": round(max_profit, 2),
        "max_loss": round(max_loss, 2),
        "trades": trades_out,
    }


# ---------- notes ----------

def get_trade_note(bearer_token: str, user_id: str, symbol: str, close_datetime: str) -> dict:
    """Read a trade's note via PostgREST. Returns empty body if none exists."""
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/journal_notes",
            headers=_rest_headers(bearer_token),
            params=[
                ("user_id", f"eq.{user_id}"),
                ("symbol", f"eq.{symbol}"),
                ("close_datetime", f"eq.{close_datetime}"),
                ("select", "body,updated_at"),
                ("limit", "1"),
            ],
            timeout=10,
        )
        if resp.status_code != 200:
            return {"symbol": symbol, "close_datetime": close_datetime,
                    "body": "", "updated_at": None,
                    "error": f"{resp.status_code}: {resp.text[:200]}"}
        rows = resp.json() or []
        row = rows[0] if rows else {}
        return {
            "symbol": symbol,
            "close_datetime": close_datetime,
            "body": row.get("body") or "",
            "updated_at": row.get("updated_at"),
        }
    except Exception as exc:
        return {"symbol": symbol, "close_datetime": close_datetime,
                "body": "", "updated_at": None, "error": str(exc)}


def set_trade_note(bearer_token: str, user_id: str, symbol: str, close_datetime: str,
                   body: str, trade_date: str | None = None) -> dict:
    """Upsert a trade's note. Deletes when body is empty."""
    body = body or ""
    now_iso = datetime.now(timezone.utc).isoformat()

    if not body.strip():
        # Delete if empty
        resp = requests.delete(
            f"{SUPABASE_URL}/rest/v1/journal_notes",
            headers=_rest_headers(bearer_token),
            params=[
                ("user_id", f"eq.{user_id}"),
                ("symbol", f"eq.{symbol}"),
                ("close_datetime", f"eq.{close_datetime}"),
            ],
            timeout=10,
        )
        if resp.status_code not in (200, 204):
            raise RuntimeError(f"set_trade_note delete: {resp.status_code} {resp.text[:200]}")
        return {"ok": True, "body": "", "updated_at": None}

    payload = {
        "user_id": user_id,
        "symbol": symbol,
        "close_datetime": close_datetime,
        "trade_date": trade_date,
        "body": body,
        "updated_at": now_iso,
    }
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/journal_notes"
        "?on_conflict=user_id,symbol,close_datetime",
        headers=_rest_headers(bearer_token, {
            "Prefer": "return=representation,resolution=merge-duplicates",
        }),
        data=json.dumps(payload),
        timeout=10,
    )
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"set_trade_note upsert: {resp.status_code} {resp.text[:200]}")
    return {"ok": True, "body": body, "updated_at": now_iso}


# ---------- IBKR sync ----------

def intraday_bars(symbol: str, date_iso: str, interval: str = "5min") -> dict:
    from journal_chart import intraday_bars as fetch_bars
    return fetch_bars(symbol, date_iso, interval)


def _enumerate_flex_sections(report: str) -> list[dict]:
    """
    Diagnostic helper: return a list of {tag, count, sample_attrs, sample_xml}
    for each distinct element in the root <FlexStatements> tree. Used once to
    discover what MTM / Realized summary rows look like in the user's account
    before writing a parser for them.
    """
    if not report.lstrip().startswith("<"):
        return []
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(report)
    except ET.ParseError:
        return []

    tags: dict[str, dict] = {}
    for el in root.iter():
        entry = tags.setdefault(el.tag, {
            "tag": el.tag,
            "count": 0,
            "attr_count": 0,
            "sample_attrs": {},
            "sample_xml": "",
        })
        entry["count"] += 1
        # Capture the first element with any attributes so the frontend can see
        # field names. Fall back to first element overall if nothing has attrs.
        if not entry["sample_attrs"]:
            if el.attrib:
                entry["attr_count"] = len(el.attrib)
                entry["sample_attrs"] = dict(list(el.attrib.items())[:60])
            if not entry["sample_xml"]:
                try:
                    xml_str = ET.tostring(el, encoding="unicode")
                    # Truncate huge elements but keep enough for attribute discovery
                    entry["sample_xml"] = xml_str[:1500]
                except Exception:
                    entry["sample_xml"] = ""
    return sorted(tags.values(), key=lambda x: -x["count"])[:60]


def _sync_period_days(cutoff: str | None, now: datetime) -> int | None:
    """Use a recent report for incremental sync; preserve full initial imports."""
    if not cutoff:
        return None
    try:
        latest_date = datetime.fromisoformat(cutoff.replace("Z", "+00:00")).date()
        days = max(7, (now.date() - latest_date).days + 7)
        # Never silently truncate an older journal's catch-up window.
        return days if days <= 365 else None
    except (TypeError, ValueError):
        return None


def sync_from_ibkr(bearer_token: str, user_id: str,
                   ibkr_token: str, ibkr_query_id: str,
                   diagnose: bool = False, report_job: dict | None = None) -> dict:
    if not ibkr_token or not ibkr_query_id:
        return {"ok": False, "error": "Missing IBKR credentials"}
    stage = "storage"
    try:
        started = datetime.now(timezone.utc)
        cutoff = _latest_fill_datetime(bearer_token, user_id)
        stage = "fetch"
        report = trade_journal.fetch_flex_report(
            ibkr_token, ibkr_query_id, max_wait=20, report_job=report_job,
            period_days=_sync_period_days(cutoff, started))
        stage = "parse"
        rows = _parse_flex_and_normalize(report, user_id)
        total_parsed = len(rows)

        # The broker period override reduces report generation and download
        # work; this cutoff also avoids reposting already imported fills.
        stage = "storage"
        if cutoff:
            rows = [r for r in rows if (r.get("datetime") or "") > cutoff]

        result = insert_fills(bearer_token, user_id, rows)
        out = {
            "ok": True,
            "inserted": result["inserted"],
            "skipped": total_parsed - result["inserted"],
            "updated": result["updated"],
            "format": "xml" if report.lstrip().startswith("<") else "csv",
            "fetched_at": started.isoformat(),
            "since": cutoff,
        }
        if diagnose:
            out["sections_found"] = _enumerate_flex_sections(report)
        return out
    except trade_journal.FlexPending as exc:
        return {"ok": False, "pending": True, "report_job": exc.job}
    except trade_journal.FlexError as exc:
        return {"ok": False, "error_code": exc.code}
    except TimeoutError:
        return {"ok": False, "error_code": "network_timeout" if stage == "fetch" else stage}
    except Exception:
        return {"ok": False, "error_code": stage}


def recovery_reward(bearer_token: str) -> dict:
    """Return only earned image pieces, never an original-image URL or locked tiles."""
    import math
    import journal_security as security
    response = requests.get(
        f"{SUPABASE_URL}/auth/v1/user",
        headers=_rest_headers(bearer_token), timeout=8)
    if response.status_code != 200:
        raise security.SecurityError("Sign in to reveal your reward.", 401)
    prefs = response.json().get("user_metadata", {}).get("journal_recovery_target") or {}
    amount, rate = prefs.get("amount"), prefs.get("rate")
    if (isinstance(amount, bool) or isinstance(rate, bool)
            or not isinstance(amount, (int, float)) or not isinstance(rate, (int, float))
            or not math.isfinite(amount) or not math.isfinite(rate)
            or not 0 < amount <= 999999999.99 or not 0 < rate <= 1000):
        return {"complete": 0, "tiles": []}
    start = prefs.get("startDate")
    if start:
        start = security.valid_date(start)
    # Use the same daily realized results as the recovery panel, with caller RLS.
    points = equity_curve(bearer_token, {"broker": "vest"})
    profit = sum(p["pnl"] for p in points if not start or p["date"] >= start) * rate
    complete = min(100, max(0, math.floor(profit / (amount / 100) + 1e-9)))
    if not complete:
        return {"complete": 0, "tiles": []}
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    if not key:
        raise security.SecurityError("Reward image is temporarily unavailable.", 503)
    reward = requests.get(
        f"{SUPABASE_URL}/storage/v1/object/authenticated/journal-private-rewards/reveal-01.json",
        headers={"apikey": key, "Authorization": f"Bearer {key}"}, timeout=15)
    if reward.status_code != 200:
        raise security.SecurityError("Reward image is temporarily unavailable.", 503)
    pieces = reward.json()
    if not isinstance(pieces, list) or len(pieces) != 100:
        raise security.SecurityError("Reward image is temporarily unavailable.", 503)
    return {"complete": complete, "tiles": [
        {"tile": tile, "image": "data:image/webp;base64," + pieces[tile]}
        for tile in range(100) if (9 - tile // 10) * 10 + tile % 10 < complete
    ]}
