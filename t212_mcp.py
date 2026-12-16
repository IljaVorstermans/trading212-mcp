#!/usr/bin/env python3
"""
Read-only Trading 212 MCP server. Python standard library only, no dependencies.

Design rules:
- Only GET requests, only to https://live.trading212.com or https://demo.trading212.com.
- Only a fixed list of read endpoints. Orders and pies can only be read: there is no
  code to place, change or cancel orders, or to create, change or delete pies.
- HTTP redirects are refused, so the login header can never be sent to another host.
- Credentials are read from environment variables (or a credentials file) and are
  never logged or returned to the model.
- Everything the protocol needs goes over stdout; all logging goes to stderr.

Tool set and endpoint paths are based on paulaigue/t212-mcp v2.0.0
(https://github.com/paulaigue/t212-mcp), MIT License, Copyright (c) Paul Aigueperse.

Configuration (environment variables):
  T212_API_KEY        Trading 212 API key ID
  T212_API_SECRET     Trading 212 API secret
  T212_CREDENTIALS_FILE  optional: path to a JSON file {"api_key": "...", "api_secret": "..."}
                         used instead of the two variables above
  T212_ENVIRONMENT    "live" (default) or "demo"
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SERVER_NAME = "t212-readonly"
SERVER_VERSION = "1.0.0"
REQUEST_TIMEOUT_S = 30
INSTRUMENT_CACHE_S = 3600  # the instrument list is large and rarely changes
PIE_NAME_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pie_names.json")
PIE_NAME_REFRESH_S = 24 * 3600  # re-read all pie names once a day, so renames are picked up
PIE_RATE_LIMIT_MAX_WAIT_S = 10  # longest single wait on a rate-limited pie lookup
PIE_LOOKUP_BUDGET_S = 90  # stop looking up names after this long; the rest stay null
# Documented Trading 212 limits (docs.trading212.com/api), per account:
PIE_LIST_MIN_INTERVAL_S = 30  # GET equity/pies: 1 request / 30 s
PIE_DETAIL_MIN_INTERVAL_S = 5  # GET equity/pies/{id}: 1 request / 5 s
MAX_PAGE = 50
DEFAULT_PAGE = 20

# ---------------------------------------------------------------------------
# Logging (stderr only; stdout is reserved for the MCP protocol)
# ---------------------------------------------------------------------------


def log(msg: str) -> None:
    sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# Trading 212 API client (read-only)
# ---------------------------------------------------------------------------

ALLOWED_HOSTS = {"live": "live.trading212.com", "demo": "demo.trading212.com"}

# The only API paths this server will ever call.
ENDPOINTS = {
    "account_summary": "equity/account/summary",
    "positions": "equity/positions",
    "open_orders": "equity/orders",  # GET only: lists active (pending) orders
    "instruments": "equity/metadata/instruments",
    "exchanges": "equity/metadata/exchanges",
    "orders": "equity/history/orders",
    "dividends": "equity/history/dividends",
    "transactions": "equity/history/transactions",
    "exports": "equity/history/exports",
    "pies": "equity/pies",
    "pie_detail": "equity/pies/{pie_id}",  # pie_id must be a positive integer
}


class ApiError(Exception):
    pass


class RateLimited(ApiError):
    def __init__(self, msg: str, reset_at: int | None = None) -> None:
        super().__init__(msg)
        self.reset_at = reset_at  # unix time the limit resets, if Trading 212 said so


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse all redirects. urllib would otherwise copy the Authorization
    header to the redirect target, even on another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ApiError(f"Refused redirect (HTTP {code}) from Trading 212.")


def _load_credentials() -> tuple[str, str]:
    path = os.environ.get("T212_CREDENTIALS_FILE", "").strip()
    if path:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return str(data.get("api_key", "")), str(data.get("api_secret", ""))
        except (OSError, ValueError) as e:
            raise ApiError(f"Could not read credentials file: {type(e).__name__}")
    return os.environ.get("T212_API_KEY", ""), os.environ.get("T212_API_SECRET", "")


class T212Client:
    def __init__(self) -> None:
        env = os.environ.get("T212_ENVIRONMENT", "live").strip().lower()
        self.environment = "demo" if env == "demo" else "live"
        self.base = f"https://{ALLOWED_HOSTS[self.environment]}/api/v0/"
        # Only HTTPS, no proxies from odd places beyond the system default, no redirects.
        self._opener = urllib.request.build_opener(_NoRedirect())
        self._instrument_cache: tuple[float, list] | None = None
        self._pie_list_cache: tuple[float, list] | None = None
        self._last_pie_detail_at = 0.0

    def get(self, endpoint_key: str, params: dict | None = None, pie_id: int | None = None):
        if endpoint_key not in ENDPOINTS:
            raise ApiError("Unknown endpoint.")
        if endpoint_key == "pie_detail":
            # Pace pie detail calls to the documented limit instead of bursting.
            wait = self._last_pie_detail_at + PIE_DETAIL_MIN_INTERVAL_S - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last_pie_detail_at = time.time()
        path = ENDPOINTS[endpoint_key]
        if "{pie_id}" in path:
            if not isinstance(pie_id, int) or isinstance(pie_id, bool) or pie_id <= 0:
                raise ApiError("pie_id must be a positive whole number.")
            path = path.replace("{pie_id}", str(pie_id))
        key, secret = _load_credentials()
        if not key or not secret:
            raise ApiError("API key or secret is not set.")

        url = self.base + path
        clean = {k: str(v) for k, v in (params or {}).items() if v not in (None, "")}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)

        # Defence in depth: the final URL must still point at the fixed host and path.
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname != ALLOWED_HOSTS[self.environment]:
            raise ApiError("Refused request to unexpected host.")

        token = base64.b64encode(f"{key}:{secret}".encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Authorization": f"Basic {token}",
                "Accept": "application/json",
                "User-Agent": f"{SERVER_NAME}/{SERVER_VERSION}",
            },
        )
        try:
            with self._opener.open(req, timeout=REQUEST_TIMEOUT_S) as resp:
                body = resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 429:
                reset = e.headers.get("x-ratelimit-reset")
                hint = ""
                reset_at = None
                if reset and reset.isdigit():
                    reset_at = int(reset)
                    hint = " Resets at " + time.strftime(
                        "%H:%M:%S UTC", time.gmtime(reset_at)
                    ) + "."
                raise RateLimited(
                    "Rate limited by Trading 212. Wait and try again." + hint, reset_at
                )
            if e.code in (401, 403):
                raise ApiError(
                    f"Trading 212 refused access (HTTP {e.code}). Check the key, secret, "
                    "environment (live/demo), the key's permissions and its IP restriction."
                )
            raise ApiError(f"Trading 212 returned HTTP {e.code}.")
        except urllib.error.URLError as e:
            raise ApiError(f"Could not reach Trading 212: {e.reason}")
        except TimeoutError:
            raise ApiError(f"Request timed out after {REQUEST_TIMEOUT_S}s.")

        try:
            return json.loads(body.decode("utf-8")) if body else None
        except ValueError:
            raise ApiError("Trading 212 returned a response that is not JSON.")

    def instruments(self) -> list:
        now = time.time()
        if self._instrument_cache and now - self._instrument_cache[0] < INSTRUMENT_CACHE_S:
            return self._instrument_cache[1]
        data = self.get("instruments") or []
        self._instrument_cache = (now, data)
        return data

    def pies(self) -> tuple[list, float]:
        """The pie list and the time it was fetched. Reuses the last list for 30 s (the
        documented limit), and falls back to it if Trading 212 rate-limits anyway."""
        now = time.time()
        cached = self._pie_list_cache
        if cached and now - cached[0] < PIE_LIST_MIN_INTERVAL_S:
            return json.loads(json.dumps(cached[1])), cached[0]
        try:
            data = self.get("pies") or []
        except RateLimited:
            if cached:
                return json.loads(json.dumps(cached[1])), cached[0]
            raise
        if isinstance(data, list):
            self._pie_list_cache = (now, json.loads(json.dumps(data)))
        return data, now


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _limit(args: dict) -> int:
    try:
        n = int(args.get("limit", DEFAULT_PAGE))
    except (TypeError, ValueError):
        n = DEFAULT_PAGE
    return max(1, min(n, MAX_PAGE))


def _cursor_params(args: dict) -> dict:
    """Accept the nextPagePath from a previous response, but only reuse its
    'cursor' value. The path itself is ignored, so it cannot redirect the call."""
    raw = str(args.get("next_page_path", "") or "").strip()
    if not raw:
        return {}
    query = urllib.parse.urlsplit(raw).query or raw
    values = urllib.parse.parse_qs(query).get("cursor")
    return {"cursor": values[0]} if values else {}


def _text(obj) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}

PAGINATION_PROPS = {
    "limit": {
        "type": "integer",
        "description": f"Number of results (default {DEFAULT_PAGE}, max {MAX_PAGE}).",
    },
    "next_page_path": {
        "type": "string",
        "description": "The nextPagePath value from a previous response, to get the next page.",
    },
}

TICKER_PROP = {
    "type": "string",
    "description": "Trading 212 instrument ticker, e.g. AAPL_US_EQ. Use search_instruments to find it.",
}


def tool_account_summary(c: T212Client, a: dict):
    return c.get("account_summary")


def tool_open_positions(c: T212Client, a: dict):
    return c.get("positions", {"ticker": a.get("ticker")})


def tool_open_orders(c: T212Client, a: dict):
    orders = c.get("open_orders") or []
    ticker = str(a.get("ticker") or "").strip().upper()
    if ticker and isinstance(orders, list):
        orders = [
            o for o in orders
            if isinstance(o, dict)
            and ticker in (
                str(o.get("ticker") or "").upper(),
                str((o.get("instrument") or {}).get("ticker") or "").upper(),
            )
        ]
    return orders


def tool_search_instruments(c: T212Client, a: dict):
    q = str(a.get("query", "")).strip().lower()
    if not q:
        raise ApiError("A search query is required.")
    kind = str(a.get("type", "") or "").strip().upper()
    hits = []
    for i in c.instruments():
        fields = (i.get("ticker"), i.get("name"), i.get("shortName"), i.get("isin"))
        if any(q in str(f).lower() for f in fields if f):
            if not kind or str(i.get("type", "")).upper() == kind:
                hits.append(i)
    return {"total_matches": len(hits), "shown": min(len(hits), 50), "items": hits[:50]}


def tool_exchanges(c: T212Client, a: dict):
    return c.get("exchanges")


def tool_order_history(c: T212Client, a: dict):
    p = {"limit": _limit(a), "ticker": a.get("ticker"), **_cursor_params(a)}
    return c.get("orders", p)


def tool_dividend_history(c: T212Client, a: dict):
    p = {"limit": _limit(a), "ticker": a.get("ticker"), **_cursor_params(a)}
    return c.get("dividends", p)


def tool_transaction_history(c: T212Client, a: dict):
    p = {"limit": _limit(a), **_cursor_params(a)}
    return c.get("transactions", p)


def tool_exports(c: T212Client, a: dict):
    return c.get("exports")


def _load_pie_name_cache(environment: str) -> dict:
    """Cached pie names for one environment: {"refreshed_at": float, "names": {id: name}}."""
    try:
        with open(PIE_NAME_CACHE_FILE, "r", encoding="utf-8") as f:
            entry = json.load(f).get(environment) or {}
        names = {str(k): str(v) for k, v in (entry.get("names") or {}).items()}
        return {"refreshed_at": float(entry.get("refreshed_at") or 0), "names": names}
    except (OSError, ValueError, AttributeError, TypeError):
        return {"refreshed_at": 0.0, "names": {}}


def _save_pie_name_cache(environment: str, entry: dict) -> None:
    try:
        try:
            with open(PIE_NAME_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data[environment] = entry
        tmp = PIE_NAME_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, PIE_NAME_CACHE_FILE)
    except OSError as e:
        log(f"could not save pie name cache: {type(e).__name__}")


def _fetch_pie_name(c: T212Client, pie_id: int, deadline: float) -> tuple[str | None, str | None]:
    """One pie's name from its detail endpoint, as (name, problem). problem is None on
    success, else one of: rate_limited, timed_out, not_in_response, lookup_failed."""
    for attempt in range(2):
        if time.time() + PIE_DETAIL_MIN_INTERVAL_S > deadline:
            return None, "timed_out"
        try:
            detail = c.get("pie_detail", pie_id=pie_id)
        except RateLimited as e:
            wait = (e.reset_at - time.time() + 0.5) if e.reset_at else PIE_DETAIL_MIN_INTERVAL_S
            wait = max(1.0, min(wait, PIE_RATE_LIMIT_MAX_WAIT_S))
            if attempt == 1:
                return None, "rate_limited"
            if time.time() + wait > deadline:
                return None, "timed_out"
            time.sleep(wait)
            continue
        except ApiError as e:
            log(f"pie {pie_id} name lookup failed: {e}")
            return None, "lookup_failed"
        settings = detail.get("settings") if isinstance(detail, dict) else None
        name = settings.get("name") if isinstance(settings, dict) else None
        if not isinstance(name, str) or not name.strip():
            return None, "not_in_response"
        return name, None
    return None, "rate_limited"


def tool_pies(c: T212Client, a: dict):
    pies, fetched_at = c.pies()
    if not isinstance(pies, list):
        return pies

    now = time.time()
    cache = _load_pie_name_cache(c.environment)
    full_refresh = now - cache["refreshed_at"] >= PIE_NAME_REFRESH_S
    names = cache["names"]
    ids = [p["id"] for p in pies if isinstance(p, dict) and isinstance(p.get("id"), int)]
    to_fetch = ids if full_refresh else [i for i in ids if str(i) not in names]

    fetched: dict[str, str] = {}
    problems: dict[str, str] = {}
    deadline = now + PIE_LOOKUP_BUDGET_S
    for pie_id in to_fetch:
        name, problem = _fetch_pie_name(c, pie_id, deadline)
        if problem:
            problems[str(pie_id)] = problem
            if problem in ("timed_out", "rate_limited"):
                # Out of time or still limited: don't try the rest now.
                for rest in to_fetch[to_fetch.index(pie_id) + 1:]:
                    problems[str(rest)] = problem
                break
        else:
            fetched[str(pie_id)] = name
    complete = not problems

    if to_fetch:
        if full_refresh:
            # Keep only pies that still exist; keep old names for any not re-read this time.
            merged = {str(i): names[str(i)] for i in ids if str(i) in names}
            merged.update(fetched)
            # Only reset the 24h clock once every pie was re-read.
            refreshed_at = now if complete else cache["refreshed_at"]
        else:
            merged = dict(names)
            merged.update(fetched)
            refreshed_at = cache["refreshed_at"]
        _save_pie_name_cache(c.environment, {"refreshed_at": refreshed_at, "names": merged})
        names = merged

    as_of = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(fetched_at))
    for p in pies:
        if isinstance(p, dict) and "id" in p:
            key = str(p["id"])
            p["name"] = names.get(key)
            if p["name"] is None:
                # Say why, so a missing name is never read as "this pie has no name".
                p["name_status"] = problems.get(key, "lookup_failed")
            p["fetched_at"] = as_of
    return pies


def tool_pie_detail(c: T212Client, a: dict):
    raw = a.get("pie_id")
    try:
        pie_id = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ApiError("pie_id must be a positive whole number.")
    if str(pie_id) != str(raw).strip():
        raise ApiError("pie_id must be a positive whole number.")
    return c.get("pie_detail", pie_id=pie_id)


TOOLS = [
    {
        "name": "get_account_summary",
        "description": "Trading 212 account summary: total value, available cash, cash reserved "
        "for orders, invested value, total cost, and realized and unrealized profit/loss.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_account_summary,
    },
    {
        "name": "get_open_positions",
        "description": "All open positions with quantity, average price paid, current price, "
        "value, profit/loss and FX impact. Optionally filter on one ticker.",
        "inputSchema": {"type": "object", "properties": {"ticker": TICKER_PROP}},
        "handler": tool_open_positions,
    },
    {
        "name": "get_open_orders",
        "description": "Orders that are still active (pending): not yet filled, cancelled or "
        "expired. Shows ticker, order type (market, limit, stop, stop-limit), quantity "
        "(negative = sell), limit/stop price, filled quantity, status and creation time. "
        "Finished orders are in get_order_history instead. Optionally filter on one ticker. "
        "Read-only: cannot place, change or cancel orders.",
        "inputSchema": {"type": "object", "properties": {"ticker": TICKER_PROP}},
        "handler": tool_open_orders,
    },
    {
        "name": "search_instruments",
        "description": "Search the instruments available on Trading 212 by name, ticker or ISIN. "
        "Returns up to 50 matches, including the Trading 212 ticker needed by other tools.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Name, ticker or ISIN to search for."},
                "type": {
                    "type": "string",
                    "description": "Optional instrument type filter, e.g. STOCK or ETF.",
                },
            },
            "required": ["query"],
        },
        "handler": tool_search_instruments,
    },
    {
        "name": "get_exchanges",
        "description": "Exchanges available on Trading 212 with their opening and closing schedules.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_exchanges,
    },
    {
        "name": "get_order_history",
        "description": "Historical orders (buys and sells) with fill price, quantity and dates. "
        "Newest first, paginated. Optionally filter on one ticker.",
        "inputSchema": {
            "type": "object",
            "properties": {"ticker": TICKER_PROP, **PAGINATION_PROPS},
        },
        "handler": tool_order_history,
    },
    {
        "name": "get_dividend_history",
        "description": "Dividends paid out, with amount, amount per share, quantity and payment "
        "date. Paginated. Optionally filter on one ticker.",
        "inputSchema": {
            "type": "object",
            "properties": {"ticker": TICKER_PROP, **PAGINATION_PROPS},
        },
        "handler": tool_dividend_history,
    },
    {
        "name": "get_transaction_history",
        "description": "Cash transactions such as deposits and withdrawals. Paginated.",
        "inputSchema": {"type": "object", "properties": dict(PAGINATION_PROPS)},
        "handler": tool_transaction_history,
    },
    {
        "name": "list_exports",
        "description": "List existing CSV account export reports with status, period and "
        "download link. Does not create or download exports.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_exports,
    },
    {
        "name": "get_pies",
        "description": "All pies (Trading 212 portfolios of stocks and ETFs) with their id, "
        "name and value figures. Use the id with get_pie_details. Names are cached and "
        "refreshed once a day. If a name could not be loaded, name is null and name_status "
        "says why (rate_limited, timed_out, not_in_response or lookup_failed); this does not "
        "mean the pie is unnamed, so try again in a minute. fetched_at is when the values "
        "were read from Trading 212; repeat calls within 30 seconds reuse the last result. "
        "Note: Trading 212 marks the pies API as deprecated, so this may stop working.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_pies,
    },
    {
        "name": "get_pie_details",
        "description": "One pie's settings and the instruments it holds, with target and "
        "current shares. Note: Trading 212 marks the pies API as deprecated, so this may stop "
        "working.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pie_id": {"type": "integer", "description": "Pie id from get_pies."},
            },
            "required": ["pie_id"],
        },
        "handler": tool_pie_detail,
    },
]
for _t in TOOLS:
    _t["annotations"] = dict(READ_ONLY, title=_t["name"].replace("_", " ").capitalize())

TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}


# ---------------------------------------------------------------------------
# MCP over stdio (JSON-RPC 2.0, one JSON message per line)
# ---------------------------------------------------------------------------

DEFAULT_PROTOCOL = "2025-06-18"


class Server:
    def __init__(self) -> None:
        self.client = T212Client()

    def handle(self, msg: dict):
        method = msg.get("method")
        msg_id = msg.get("id")
        is_request = "id" in msg

        if method == "initialize":
            requested = (msg.get("params") or {}).get("protocolVersion") or DEFAULT_PROTOCOL
            return self._result(msg_id, {
                "protocolVersion": requested,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": "Read-only access to one Trading 212 account "
                f"({self.client.environment}). This server cannot place, change or cancel "
                "orders, and cannot create, change or delete pies.",
            })
        if method == "ping":
            return self._result(msg_id, {})
        if method == "tools/list":
            tools = [{k: v for k, v in t.items() if k != "handler"} for t in TOOLS]
            return self._result(msg_id, {"tools": tools})
        if method == "tools/call":
            return self._result(msg_id, self._call_tool(msg.get("params") or {}))
        if not is_request:
            return None  # notifications (e.g. notifications/initialized) need no reply
        return self._error(msg_id, -32601, f"Method not supported: {method}")

    def _call_tool(self, params: dict) -> dict:
        name = params.get("name")
        args = params.get("arguments") or {}
        tool = TOOLS_BY_NAME.get(name)
        if tool is None:
            return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
        if not isinstance(args, dict):
            args = {}
        try:
            data = tool["handler"](self.client, args)
            return {"content": [{"type": "text", "text": _text(data)}]}
        except ApiError as e:
            return {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True}
        except Exception as e:  # never crash the server on one bad call
            log(f"Unexpected error in {name}: {type(e).__name__}")
            return {"content": [{"type": "text", "text": "Error: unexpected server error."}],
                    "isError": True}

    @staticmethod
    def _result(msg_id, result):
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def _error(msg_id, code, message):
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _write(obj) -> None:
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def main() -> None:
    server = Server()
    log(f"running on stdio ({server.client.environment} environment)")
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except ValueError:
            _write({"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "Parse error"}})
            continue
        if isinstance(msg, list):  # JSON-RPC batch (older protocol versions)
            replies = [r for r in (server.handle(m) for m in msg if isinstance(m, dict)) if r]
            if replies:
                _write(replies)
            continue
        if isinstance(msg, dict):
            reply = server.handle(msg)
            if reply is not None:
                _write(reply)


if __name__ == "__main__":
    main()
