"""Fail-closed Robinhood Trading MCP connector.

Targets ``https://agent.robinhood.com/mcp/trading`` via an injectable
``MCPTransport`` protocol. Enforces all Trading Council safety boundaries:

1. Domain isolation: zero ``neuros`` imports (pure Python stdlib + ``src.policy``).
2. Read-only portfolio sync normalized for ``data.json`` and
   ``workflows/_position_helpers.py``.
3. Fail-closed write path:
   - ``PolicyEngine.evaluate(intent, account)`` runs first; any violation aborts
     before any MCP call.
   - Duplicate-order check via ``get_recent_orders()`` (COUNCIL.md rules 4 & 6).
   - ``review_equity_order`` / ``review_option_order`` ALWAYS runs before any
     ``place_*_order``; any review error or rejection aborts immediately.
   - Live writes are disabled by default (``live_writes_enabled=False`` and
     ``dry_run=True``). Only when BOTH ``dry_run=False`` AND
     ``self.live_writes_enabled=True`` AND policy + duplicate + review checks
     all succeed will ``place_*_order`` be invoked.
"""

from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, Sequence, runtime_checkable

from src.policy import (
    AccountState,
    InstrumentType,
    OrderIntent,
    PolicyDecision,
    PolicyEngine,
    WashSaleRecord,
    _normalize_ticker,
)

DEFAULT_ROBINHOOD_MCP_URL = "https://agent.robinhood.com/mcp/trading"

_OPTION_INSTRUMENTS = frozenset(
    {
        InstrumentType.LONG_OPTION,
        InstrumentType.DEBIT_SPREAD,
        InstrumentType.CREDIT_SPREAD,
        InstrumentType.SHORT_OPTION,
    }
)

_TERMINAL_ORDER_STATES = frozenset(
    {
        "filled",
        "cancelled",
        "canceled",
        "rejected",
        "failed",
        "expired",
        "voided",
    }
)

_REJECTED_STATUSES = frozenset(
    {
        "rejected",
        "failed",
        "error",
        "invalid",
        "denied",
        "cancelled",
        "canceled",
    }
)

_NON_ACTIVE_SLEEVES = frozenset(
    {
        "long-term",
        "long_term",
        "cash parking",
        "cash_parking",
    }
)
_EXPERIMENTAL_SLEEVES = frozenset({"experimental"})

_ORDER_PARAM_TICKER_KEYS = ("symbol", "ticker", "chain_symbol", "underlying_symbol")
_ORDER_PARAM_SIDE_KEYS = ("side", "direction", "action")
_ORDER_PARAM_ACCOUNT_KEYS = ("account_nickname", "account_name")
_ALLOWED_ACCOUNT_NICKNAME = "mcp"

_PLAN_STOP_RE = re.compile(
    r"\bstop\b[^;$]*?\$\s*(\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE,
)


class MCPConnectorError(RuntimeError):
    """Base error for Robinhood MCP connector failures."""


class MCPTransportError(MCPConnectorError):
    """Raised when the underlying MCP transport fails (network, auth, timeout, schema)."""


@runtime_checkable
class MCPTransport(Protocol):
    """Injectable transport protocol for calling Robinhood MCP tools."""

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        """Invoke an MCP tool by name and return its decoded payload."""
        ...


@dataclass(frozen=True)
class ExecutionResult:
    """Structured audit record for an order execution attempt."""

    allowed: bool
    status: str
    dry_run: bool
    policy_decision: PolicyDecision | None = None
    review_response: dict[str, Any] | None = None
    place_response: dict[str, Any] | None = None
    error: str | None = None


def _to_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _first_float(mapping: dict[str, Any], keys: Sequence[str]) -> float | None:
    for key in keys:
        if key in mapping:
            num = _to_finite_float(mapping[key])
            if num is not None:
                return num
    return None


def _first_str(mapping: dict[str, Any], keys: Sequence[str], default: str = "") -> str:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return default


def _require_non_empty_str(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string.")
    return value.strip()


def _optional_non_empty_str(value: Any, *, field_name: str) -> str | None:
    if value is None:
        return None
    return _require_non_empty_str(value, field_name=field_name)


def _require_symbol(symbol: Any, *, field_name: str = "symbol") -> str:
    return _require_non_empty_str(symbol, field_name=field_name).upper()


def _optional_symbol(symbol: Any, *, field_name: str = "symbol") -> str | None:
    if symbol is None:
        return None
    return _require_symbol(symbol, field_name=field_name)


def _require_positive_int(value: Any, *, field_name: str = "limit") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer.")
    return value


def _normalize_symbols(symbols: str | Sequence[str]) -> list[str]:
    if isinstance(symbols, str):
        return [_require_symbol(symbols, field_name="symbols")]
    if isinstance(symbols, Sequence) and not isinstance(symbols, (bytes, bytearray)):
        normalized = list(
            dict.fromkeys(_require_symbol(sym, field_name="symbols") for sym in symbols)
        )
        if not normalized:
            raise ValueError("symbols must contain at least one non-empty ticker.")
        return normalized
    raise ValueError("symbols must be a ticker string or a sequence of ticker strings.")


def _normalize_form_types(form_types: str | Sequence[str] | None) -> list[str] | None:
    if form_types is None:
        return None
    if isinstance(form_types, str):
        return [_require_non_empty_str(form_types, field_name="form_types").upper()]
    if isinstance(form_types, Sequence) and not isinstance(form_types, (bytes, bytearray)):
        normalized = list(
            dict.fromkeys(
                _require_non_empty_str(ft, field_name="form_types").upper() for ft in form_types
            )
        )
        if not normalized:
            raise ValueError("form_types must contain at least one non-empty form type.")
        return normalized
    raise ValueError("form_types must be a string or a sequence of strings.")


def _extract_stop_price(position: dict[str, Any]) -> float | None:
    sp = _to_finite_float(position.get("stop_price"))
    if sp is not None:
        return sp
    plan = position.get("plan")
    if isinstance(plan, str) and plan:
        match = _PLAN_STOP_RE.search(plan)
        if match:
            return _to_finite_float(match.group(1).replace(",", ""))
    return None


def _compute_position_risk_usd(position: dict[str, Any]) -> float:
    """Estimate active risk in USD matching workflows/_position_helpers.py."""
    explicit = _to_finite_float(position.get("risk_usd"))
    if explicit is not None:
        return round(max(0.0, explicit), 2)

    cost = _to_finite_float(position.get("cost"))
    value = _to_finite_float(position.get("value"))
    shares = _to_finite_float(position.get("shares"))
    stop_price = _extract_stop_price(position)
    side = str(position.get("side", "long")).strip().lower()

    if stop_price is not None and shares is not None and shares > 0:
        stop_value = stop_price * shares
        candidates = [v for v in (cost, value) if v is not None]
        if not candidates:
            price = _first_float(position, ("current_price", "price"))
            if price is not None:
                candidates.append(price * shares)
        if candidates:
            if side == "short":
                ref_value = min(candidates)
                return round(max(0.0, stop_value - ref_value), 2)
            ref_value = max(candidates)
            return round(max(0.0, ref_value - stop_value), 2)

    fallback = max((v for v in (cost, value) if v is not None), default=0.0)
    return round(max(0.0, fallback), 2)


def _extract_response_error(payload: Any) -> str | None:
    """Return an error reason if an MCP review/place response indicates failure."""
    if not isinstance(payload, dict):
        return f"Unexpected non-dict MCP response type: {type(payload).__name__}"

    if payload.get("isError") is True:
        return _first_str(payload, ("error", "message", "detail"), "MCP tool returned isError=True")

    for flag in ("ok", "approved", "valid", "success"):
        if flag in payload and payload[flag] is False:
            return _first_str(
                payload,
                ("error", "reason", "message", "detail"),
                f"MCP response indicated {flag}=False",
            )

    err = payload.get("error")
    if err:
        return str(err)

    errors = payload.get("errors")
    if isinstance(errors, list) and len(errors) > 0:
        return "; ".join(str(e) for e in errors)

    status = str(payload.get("status", "")).strip().lower()
    if status in _REJECTED_STATUSES:
        reason = _first_str(payload, ("reason", "message", "detail"))
        return f"Order {status}: {reason}" if reason else f"Order {status}"

    return None


class JsonRpcMCPTransport:
    """Default fail-closed JSON-RPC 2.0 over HTTPS transport for Robinhood MCP."""

    _TOOL_NAME_ALIASES: dict[str, str] = {
        "get_account": "get_portfolio",
        "get_positions": "get_equity_positions",
        "get_recent_orders": "get_equity_orders",
    }

    @staticmethod
    def _discover_oauth_token(endpoint: str) -> str | None:
        env_tok = os.environ.get("ROBINHOOD_MCP_AUTH_TOKEN", "").strip()
        if env_tok:
            return env_tok
        creds_candidates = [
            Path(os.environ.get("HOME", "")) / ".codex" / ".credentials.json",
            Path("/paperclip/.codex/.credentials.json"),
        ]
        for path in creds_candidates:
            try:
                if not path.is_file():
                    continue
                with open(path, encoding="utf-8") as f:
                    creds = json.load(f)
                if not isinstance(creds, dict):
                    continue
                for entry in creds.values():
                    if not isinstance(entry, dict):
                        continue
                    if (
                        entry.get("server_name") == "robinhood-trading"
                        or entry.get("server_url") == endpoint
                    ):
                        tok = entry.get("access_token")
                        if isinstance(tok, str) and tok.strip():
                            return tok.strip()
            except Exception:
                continue
        return None

    def __init__(
        self,
        endpoint: str = DEFAULT_ROBINHOOD_MCP_URL,
        *,
        auth_token: str | None = None,
        headers: dict[str, str] | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        parsed = urllib.parse.urlparse(endpoint)
        if parsed.scheme != "https" or not parsed.netloc:
            raise MCPTransportError(
                f"Invalid MCP endpoint {endpoint!r}: HTTPS URL with host is required."
            )
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise MCPTransportError("timeout_seconds must be a finite positive number.")

        self.endpoint = endpoint
        self._auth_token = auth_token if auth_token is not None else self._discover_oauth_token(endpoint)
        self._headers = dict(headers) if headers else {}
        self.timeout_seconds = timeout_seconds
        self._request_id = 0

    def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        self._request_id += 1
        wire_tool_name = self._TOOL_NAME_ALIASES.get(tool_name, tool_name)
        wire_args = dict(arguments) if arguments else {}
        acct_num = os.environ.get("ROBINHOOD_MCP_ACCOUNT_NUMBER", "").strip()
        if (
            acct_num
            and "account_number" not in wire_args
            and wire_tool_name
            in {
                "get_portfolio",
                "get_equity_positions",
                "get_equity_orders",
                "get_option_positions",
                "get_option_orders",
            }
        ):
            wire_args["account_number"] = acct_num
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": "tools/call",
            "params": {
                "name": wire_tool_name,
                "arguments": wire_args,
            },
        }
        body = json.dumps(rpc_payload).encode("utf-8")

        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        req_headers.update(self._headers)
        if self._auth_token:
            req_headers["Authorization"] = f"Bearer {self._auth_token}"

        request = urllib.request.Request(
            self.endpoint,
            data=body,
            headers=req_headers,
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as resp:
                status_code = getattr(resp, "status", 200)
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            raise MCPTransportError(
                f"MCP HTTP error {exc.code} calling {tool_name!r}: {exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MCPTransportError(
                f"MCP network/timeout error calling {tool_name!r}: {exc}"
            ) from exc

        if status_code < 200 or status_code >= 300:
            raise MCPTransportError(
                f"MCP unexpected HTTP status {status_code} calling {tool_name!r}"
            )

        try:
            raw_text = raw_bytes.decode("utf-8").strip()
            if raw_text.startswith("event:") or "\ndata:" in raw_text or raw_text.startswith("data:"):
                sse_payloads = [
                    line[5:].strip()
                    for line in raw_text.splitlines()
                    if line.startswith("data:") and line[5:].strip()
                ]
                if not sse_payloads:
                    raise json.JSONDecodeError("Empty SSE response", raw_text, 0)
                decoded = json.loads(sse_payloads[-1])
            else:
                decoded = json.loads(raw_text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MCPTransportError(
                f"MCP invalid JSON response calling {tool_name!r}: {exc}"
            ) from exc

        if not isinstance(decoded, dict):
            raise MCPTransportError(
                f"MCP response calling {tool_name!r} must be a JSON object."
            )

        if "error" in decoded and decoded["error"] is not None:
            raise MCPTransportError(
                f"MCP JSON-RPC error calling {tool_name!r}: {decoded['error']}"
            )

        if "result" not in decoded:
            raise MCPTransportError(
                f"MCP response calling {tool_name!r} missing 'result' field."
            )

        result = decoded["result"]
        if isinstance(result, dict):
            if result.get("isError") is True:
                raise MCPTransportError(
                    f"MCP tool {tool_name!r} returned isError=True: {result}"
                )
            if "structuredContent" in result and isinstance(
                result["structuredContent"], (dict, list)
            ):
                return result["structuredContent"]
            content = result.get("content")
            if isinstance(content, list) and content:
                first = content[0]
                if isinstance(first, dict) and first.get("type") == "text":
                    text = first.get("text", "")
                    try:
                        return json.loads(text)
                    except (TypeError, json.JSONDecodeError) as exc:
                        raise MCPTransportError(
                            f"MCP tool {tool_name!r} text content is not valid JSON: {exc}"
                        ) from exc
        return result


class RobinhoodMCPConnector:
    """Fail-closed connector for Robinhood Trading MCP.

    Live brokerage writes are disabled by default (``live_writes_enabled=False``)
    and ``execute_order`` defaults to ``dry_run=True``.
    """

    TOOL_GET_ACCOUNT = "get_account"
    TOOL_GET_POSITIONS = "get_positions"
    TOOL_GET_RECENT_ORDERS = "get_recent_orders"
    TOOL_REVIEW_EQUITY_ORDER = "review_equity_order"
    TOOL_PLACE_EQUITY_ORDER = "place_equity_order"
    TOOL_REVIEW_OPTION_ORDER = "review_option_order"
    TOOL_PLACE_OPTION_ORDER = "place_option_order"

    # Strictly read-only research tools
    TOOL_GET_FINANCIALS = "get_financials"
    TOOL_GET_EQUITY_FUNDAMENTALS = "get_equity_fundamentals"
    TOOL_GET_SEC_FILING_INDEX = "get_sec_filing_index"
    TOOL_GET_SEC_FILING_FACTS = "get_sec_filing_facts"
    TOOL_GET_EARNINGS_CALENDAR = "get_earnings_calendar"
    TOOL_GET_EARNINGS_RESULTS = "get_earnings_results"
    TOOL_GET_EQUITY_HISTORICALS = "get_equity_historicals"
    TOOL_GET_INDEX_HISTORICALS = "get_index_historicals"
    TOOL_GET_EQUITY_QUOTES = "get_equity_quotes"
    TOOL_GET_OPTION_CHAINS = "get_option_chains"
    TOOL_RUN_SCAN = "run_scan"
    TOOL_GET_POLITICIAN_TRADES = "get_politician_trades"

    def __init__(
        self,
        transport: MCPTransport | None = None,
        *,
        endpoint: str = DEFAULT_ROBINHOOD_MCP_URL,
        live_writes_enabled: bool = False,
        policy_engine: PolicyEngine | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.transport: MCPTransport = (
            transport if transport is not None else JsonRpcMCPTransport(endpoint=endpoint)
        )
        self.live_writes_enabled = bool(live_writes_enabled)
        self.policy_engine = policy_engine or PolicyEngine()

    # ------------------------------------------------------------------
    # Read-only portfolio sync
    # ------------------------------------------------------------------

    def get_account_snapshot(self) -> dict[str, Any]:
        """Fetch normalized account snapshot (equity, buying_power, cash, account_nickname)."""
        raw = self._call_transport(self.TOOL_GET_ACCOUNT, {})
        if not isinstance(raw, dict):
            raise MCPTransportError(
                f"Expected dict from {self.TOOL_GET_ACCOUNT}, got {type(raw).__name__}"
            )

        unwrapped = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        data = unwrapped.get("account") if isinstance(unwrapped.get("account"), dict) else unwrapped

        equity = _first_float(
            data,
            ("equity", "total_value", "equity_value", "total_equity", "portfolio_equity", "total"),
        )
        raw_bp = data.get("buying_power")
        if isinstance(raw_bp, dict):
            buying_power = _first_float(raw_bp, ("buying_power", "unleveraged_buying_power"))
        else:
            buying_power = _first_float(data, ("buying_power", "cash_available_for_trading"))
        cash = _first_float(data, ("cash", "cash_balance", "unsettled_cash"))

        if equity is None:
            raise MCPTransportError("Account snapshot missing valid numeric 'equity'.")

        if cash is None:
            cash = 0.0
        if buying_power is None:
            buying_power = cash

        nickname = _first_str(
            data,
            ("account_nickname", "nickname", "account_name", "name"),
            default="",
        )

        snapshot: dict[str, Any] = {
            "equity": round(equity, 2),
            "buying_power": round(buying_power, 2),
            "cash": round(cash, 2),
            "account_nickname": nickname,
        }
        for container in (data, unwrapped, raw):
            if isinstance(container, dict) and "agentic_allowed" in container:
                snapshot["agentic_allowed"] = container["agentic_allowed"]
                break
        return snapshot

    def get_positions(self) -> list[dict[str, Any]]:
        """Fetch and normalize open positions for data.json & _position_helpers.py."""
        raw = self._call_transport(self.TOOL_GET_POSITIONS, {})
        items = self._extract_list(raw, ("positions", "results", "items"), self.TOOL_GET_POSITIONS)

        normalized: list[dict[str, Any]] = []
        for entry in items:
            if not isinstance(entry, dict):
                raise MCPTransportError(
                    f"Malformed position entry in {self.TOOL_GET_POSITIONS}: expected dict."
                )

            ticker_raw = _first_str(entry, ("ticker", "symbol", "instrument_symbol"))
            if not ticker_raw:
                raise MCPTransportError("Position entry missing 'ticker'/'symbol'.")
            ticker = ticker_raw.upper()

            shares = _first_float(entry, ("shares", "quantity", "qty"))
            if shares is None:
                raise MCPTransportError(f"Position {ticker} missing numeric 'shares'/'quantity'.")
            if shares == 0:
                continue

            avg = _first_float(entry, ("avg", "average_buy_price", "avg_cost", "average_price"))
            price = _first_float(
                entry,
                ("price", "current_price", "last_trade_price", "mark_price"),
            )
            value = _first_float(entry, ("value", "market_value", "equity"))
            cost = _first_float(entry, ("cost", "cost_basis"))

            if avg is None:
                avg = round(cost / shares, 4) if (cost is not None and shares > 0) else 0.0
            if price is None:
                price = round(value / shares, 4) if (value is not None and shares > 0) else avg
            if value is None:
                value = round(shares * price, 2)
            if cost is None:
                cost = round(shares * avg, 2)

            side = _first_str(entry, ("side", "position_side"), default="long").lower()
            pos: dict[str, Any] = {
                "ticker": ticker,
                "shares": shares,
                "avg": round(avg, 4),
                "price": round(price, 4),
                "current_price": round(price, 4),
                "value": round(value, 2),
                "cost": round(cost, 2),
                "side": side,
                "sleeve": _first_str(entry, ("sleeve",), default=""),
                "strategy": _first_str(entry, ("strategy",), default=""),
                "plan": _first_str(entry, ("plan",), default=""),
            }

            stop_price = _to_finite_float(entry.get("stop_price"))
            if stop_price is not None:
                pos["stop_price"] = round(stop_price, 4)

            risk_usd = _to_finite_float(entry.get("risk_usd"))
            if risk_usd is not None:
                pos["risk_usd"] = round(risk_usd, 2)

            normalized.append(pos)

        return normalized

    def get_recent_orders(self) -> list[dict[str, Any]]:
        """Fetch and normalize recent orders for duplicate-order checks."""
        raw = self._call_transport(self.TOOL_GET_RECENT_ORDERS, {})
        items = self._extract_list(raw, ("orders", "results", "items"), self.TOOL_GET_RECENT_ORDERS)

        normalized: list[dict[str, Any]] = []
        for entry in items:
            if not isinstance(entry, dict):
                raise MCPTransportError(
                    f"Malformed order entry in {self.TOOL_GET_RECENT_ORDERS}: expected dict."
                )

            ticker_raw = _first_str(
                entry,
                ("ticker", "symbol", "chain_symbol", "underlying_symbol"),
            )
            side = _first_str(entry, ("side", "direction", "action")).lower()
            state = _first_str(entry, ("state", "status"), default="unknown").lower()

            normalized.append(
                {
                    "id": _first_str(entry, ("id", "order_id", "ref_id")),
                    "ticker": ticker_raw.upper(),
                    "side": side,
                    "state": state,
                    "quantity": _first_float(entry, ("quantity", "shares", "qty")),
                    "notional_usd": _first_float(entry, ("notional_usd", "dollar_amount", "amount")),
                    "created_at": _first_str(entry, ("created_at", "timestamp", "updated_at")),
                }
            )

        return normalized

    def build_account_state(
        self,
        *,
        snapshot: dict[str, Any] | None = None,
        positions: list[dict[str, Any]] | None = None,
        new_trades_this_week: int = 0,
        day_trades_last_5_trading_days: int = 0,
        recent_loss_sales: Sequence[WashSaleRecord] = (),
    ) -> AccountState:
        """Populate ``src.policy.AccountState`` from live snapshot + positions."""
        acct = snapshot if snapshot is not None else self.get_account_snapshot()
        pos_list = positions if positions is not None else self.get_positions()

        equity = _to_finite_float(acct.get("equity"))
        if equity is None:
            raise MCPTransportError("Snapshot missing numeric 'equity' for AccountState.")

        open_active_risk_usd = 0.0
        open_active_positions = 0
        open_experimental_value_usd = 0.0

        for pos in pos_list:
            sleeve = str(pos.get("sleeve", "") or "").strip().lower()
            if sleeve in _NON_ACTIVE_SLEEVES:
                continue
            if sleeve in _EXPERIMENTAL_SLEEVES:
                val = _first_float(pos, ("value", "cost")) or 0.0
                open_experimental_value_usd += max(0.0, val)
                open_active_risk_usd += _compute_position_risk_usd(pos)
            else:
                open_active_positions += 1
                open_active_risk_usd += _compute_position_risk_usd(pos)

        return AccountState(
            equity_usd=round(equity, 2),
            open_active_risk_usd=round(open_active_risk_usd, 2),
            open_active_positions=open_active_positions,
            open_experimental_value_usd=round(open_experimental_value_usd, 2),
            new_trades_this_week=new_trades_this_week,
            day_trades_last_5_trading_days=day_trades_last_5_trading_days,
            recent_loss_sales=tuple(recent_loss_sales),
        )

    # ------------------------------------------------------------------
    # Read-only research helpers
    # ------------------------------------------------------------------

    def get_financials(
        self,
        symbol: str,
        period: str = "quarterly",
        limit: int = 4,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Fetch financial statements for a ticker (read-only)."""
        args: dict[str, Any] = {
            "symbol": _require_symbol(symbol),
            "period": _require_non_empty_str(period, field_name="period").lower(),
            "limit": _require_positive_int(limit, field_name="limit"),
        }
        raw = self._call_transport(self.TOOL_GET_FINANCIALS, args)
        return self._extract_research_payload(
            raw, ("financials", "statements", "results", "items", "data"), self.TOOL_GET_FINANCIALS
        )

    def get_equity_fundamentals(self, symbol: str) -> dict[str, Any]:
        """Fetch fundamental valuation and profile metrics for a ticker (read-only)."""
        args: dict[str, Any] = {"symbol": _require_symbol(symbol)}
        raw = self._call_transport(self.TOOL_GET_EQUITY_FUNDAMENTALS, args)
        return self._extract_dict(
            raw, ("fundamentals", "equity_fundamentals"), self.TOOL_GET_EQUITY_FUNDAMENTALS
        )

    def get_sec_filing_index(
        self,
        symbol: str,
        form_types: str | Sequence[str] | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Fetch indexed SEC filings for a ticker (read-only)."""
        args: dict[str, Any] = {
            "symbol": _require_symbol(symbol),
            "limit": _require_positive_int(limit, field_name="limit"),
        }
        norm_forms = _normalize_form_types(form_types)
        if norm_forms is not None:
            args["form_types"] = norm_forms
        raw = self._call_transport(self.TOOL_GET_SEC_FILING_INDEX, args)
        return self._extract_dict_list(
            raw, ("filings", "results", "items", "data"), self.TOOL_GET_SEC_FILING_INDEX
        )

    def get_sec_filing_facts(
        self,
        symbol: str,
        filing_id: str | None = None,
        concept: str | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Fetch structured XBRL / SEC filing facts for a ticker (read-only)."""
        args: dict[str, Any] = {"symbol": _require_symbol(symbol)}
        norm_filing_id = _optional_non_empty_str(filing_id, field_name="filing_id")
        if norm_filing_id is not None:
            args["filing_id"] = norm_filing_id
        norm_concept = _optional_non_empty_str(concept, field_name="concept")
        if norm_concept is not None:
            args["concept"] = norm_concept
        raw = self._call_transport(self.TOOL_GET_SEC_FILING_FACTS, args)
        return self._extract_research_payload(
            raw, ("facts", "results", "items", "data"), self.TOOL_GET_SEC_FILING_FACTS
        )

    def get_earnings_calendar(
        self,
        symbol: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch upcoming or historical earnings calendar events (read-only)."""
        args: dict[str, Any] = {}
        norm_symbol = _optional_symbol(symbol)
        if norm_symbol is not None:
            args["symbol"] = norm_symbol
        norm_start = _optional_non_empty_str(start_date, field_name="start_date")
        if norm_start is not None:
            args["start_date"] = norm_start
        norm_end = _optional_non_empty_str(end_date, field_name="end_date")
        if norm_end is not None:
            args["end_date"] = norm_end
        raw = self._call_transport(self.TOOL_GET_EARNINGS_CALENDAR, args)
        return self._extract_dict_list(
            raw,
            ("events", "earnings", "calendar", "results", "items", "data"),
            self.TOOL_GET_EARNINGS_CALENDAR,
        )

    def get_earnings_results(
        self,
        symbol: str,
        limit: int = 4,
    ) -> list[dict[str, Any]]:
        """Fetch historical quarterly earnings results for a ticker (read-only)."""
        args: dict[str, Any] = {
            "symbol": _require_symbol(symbol),
            "limit": _require_positive_int(limit, field_name="limit"),
        }
        raw = self._call_transport(self.TOOL_GET_EARNINGS_RESULTS, args)
        return self._extract_dict_list(
            raw, ("earnings", "results", "items", "data"), self.TOOL_GET_EARNINGS_RESULTS
        )

    def get_equity_historicals(
        self,
        symbol: str,
        interval: str = "day",
        span: str = "3month",
    ) -> list[dict[str, Any]]:
        """Fetch OHLCV historical bars for an equity ticker (read-only)."""
        args: dict[str, Any] = {
            "symbol": _require_symbol(symbol),
            "interval": _require_non_empty_str(interval, field_name="interval").lower(),
            "span": _require_non_empty_str(span, field_name="span").lower(),
        }
        raw = self._call_transport(self.TOOL_GET_EQUITY_HISTORICALS, args)
        return self._extract_dict_list(
            raw,
            ("historicals", "bars", "candles", "data_points", "results", "items", "data"),
            self.TOOL_GET_EQUITY_HISTORICALS,
        )

    def get_index_historicals(
        self,
        symbol: str,
        interval: str = "day",
        span: str = "3month",
    ) -> list[dict[str, Any]]:
        """Fetch OHLCV historical bars for a market index symbol (read-only)."""
        args: dict[str, Any] = {
            "symbol": _require_symbol(symbol),
            "interval": _require_non_empty_str(interval, field_name="interval").lower(),
            "span": _require_non_empty_str(span, field_name="span").lower(),
        }
        raw = self._call_transport(self.TOOL_GET_INDEX_HISTORICALS, args)
        return self._extract_dict_list(
            raw,
            ("historicals", "bars", "candles", "data_points", "results", "items", "data"),
            self.TOOL_GET_INDEX_HISTORICALS,
        )

    def get_equity_quotes(self, symbols: str | Sequence[str]) -> list[dict[str, Any]]:
        """Fetch real-time or delayed quotes for one or more equity tickers (read-only)."""
        args: dict[str, Any] = {"symbols": _normalize_symbols(symbols)}
        raw = self._call_transport(self.TOOL_GET_EQUITY_QUOTES, args)
        if isinstance(raw, dict) and any(k in raw for k in ("symbol", "ticker")):
            if not any(
                isinstance(raw.get(k), list) for k in ("quotes", "results", "items", "data")
            ):
                return [dict(raw)]
        return self._extract_dict_list(
            raw, ("quotes", "results", "items", "data"), self.TOOL_GET_EQUITY_QUOTES
        )

    def get_option_chains(
        self,
        symbol: str,
        expiration_date: str | None = None,
        option_type: str | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Fetch option chain metadata and contracts for a ticker (read-only)."""
        args: dict[str, Any] = {"symbol": _require_symbol(symbol)}
        norm_exp = _optional_non_empty_str(expiration_date, field_name="expiration_date")
        if norm_exp is not None:
            args["expiration_date"] = norm_exp
        norm_type = _optional_non_empty_str(option_type, field_name="option_type")
        if norm_type is not None:
            norm_type_lower = norm_type.lower()
            if norm_type_lower not in ("call", "put"):
                raise ValueError("option_type must be 'call' or 'put'.")
            args["option_type"] = norm_type_lower
        raw = self._call_transport(self.TOOL_GET_OPTION_CHAINS, args)
        return self._extract_research_payload(
            raw,
            ("options", "contracts", "chains", "results", "items", "data"),
            self.TOOL_GET_OPTION_CHAINS,
        )

    def run_scan(
        self,
        criteria: dict[str, Any] | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Run a read-only market screener scan (read-only)."""
        args: dict[str, Any] = {"limit": _require_positive_int(limit, field_name="limit")}
        if criteria is not None:
            if not isinstance(criteria, dict):
                raise ValueError("criteria must be a dict when provided.")
            args["criteria"] = dict(criteria)
        raw = self._call_transport(self.TOOL_RUN_SCAN, args)
        return self._extract_dict_list(
            raw,
            ("matches", "candidates", "symbols", "results", "items", "data"),
            self.TOOL_RUN_SCAN,
        )

    def get_politician_trades(
        self,
        symbol: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Fetch disclosed congressional / politician trades (read-only)."""
        args: dict[str, Any] = {"limit": _require_positive_int(limit, field_name="limit")}
        norm_symbol = _optional_symbol(symbol)
        if norm_symbol is not None:
            args["symbol"] = norm_symbol
        raw = self._call_transport(self.TOOL_GET_POLITICIAN_TRADES, args)
        return self._extract_dict_list(
            raw,
            ("trades", "transactions", "disclosures", "results", "items", "data"),
            self.TOOL_GET_POLITICIAN_TRADES,
        )

    # ------------------------------------------------------------------
    # Fail-closed write path
    # ------------------------------------------------------------------

    def execute_order(
        self,
        intent: OrderIntent,
        account: AccountState,
        order_params: dict[str, Any],
        *,
        dry_run: bool = True,
        policy_engine: PolicyEngine | None = None,
    ) -> ExecutionResult:
        """Evaluate, duplicate-check, review, and optionally place an order.

        Strict fail-closed sequence:
        1. ``PolicyEngine.evaluate(intent, account)`` — abort on any violation.
        2. Duplicate-order check via ``get_recent_orders()``.
        3. ``review_equity_order`` / ``review_option_order`` — abort on failure.
        4. Stop after review if ``dry_run=True`` OR ``not self.live_writes_enabled``.
        5. Call ``place_equity_order`` / ``place_option_order`` only when all gates pass.
        """
        effective_dry_run = bool(dry_run or not self.live_writes_enabled)
        engine = policy_engine or self.policy_engine

        # 1. Deterministic policy evaluation & payload guards (never touch MCP if rejected)
        decision = engine.evaluate(intent, account)
        if not decision.allowed:
            reasons = "; ".join(v.message for v in decision.violations)
            return ExecutionResult(
                allowed=False,
                status="rejected_policy",
                dry_run=effective_dry_run,
                policy_decision=decision,
                error=reasons or "Rejected by PolicyEngine.",
            )

        param_error = self._validate_order_params(intent, order_params)
        if param_error is not None:
            return ExecutionResult(
                allowed=False,
                status="rejected_policy",
                dry_run=effective_dry_run,
                policy_decision=decision,
                error=param_error,
            )

        # 2. Duplicate-order guard (COUNCIL.md rules 4 & 6)
        try:
            recent_orders = self.get_recent_orders()
        except Exception as exc:  # fail closed on any transport/parse error
            return ExecutionResult(
                allowed=False,
                status="error_transport",
                dry_run=effective_dry_run,
                policy_decision=decision,
                error=f"Failed to check recent orders before execution: {exc}",
            )

        duplicate = self._find_duplicate_open_order(intent, recent_orders)
        if duplicate is not None:
            dup_id = duplicate.get("id") or "unknown"
            return ExecutionResult(
                allowed=False,
                status="rejected_duplicate",
                dry_run=effective_dry_run,
                policy_decision=decision,
                error=(
                    f"Duplicate open order already exists for "
                    f"{_normalize_ticker(intent.ticker)} {intent.side.lower()} "
                    f"(order_id={dup_id}, state={duplicate.get('state')})."
                ),
            )

        # 3. Mandatory review_*_order BEFORE any place_*_order
        is_option = intent.instrument in _OPTION_INSTRUMENTS
        review_tool = (
            self.TOOL_REVIEW_OPTION_ORDER if is_option else self.TOOL_REVIEW_EQUITY_ORDER
        )
        place_tool = (
            self.TOOL_PLACE_OPTION_ORDER if is_option else self.TOOL_PLACE_EQUITY_ORDER
        )
        params_copy = dict(order_params)

        try:
            review_resp = self._call_transport(review_tool, params_copy)
        except Exception as exc:
            return ExecutionResult(
                allowed=False,
                status="error_review",
                dry_run=effective_dry_run,
                policy_decision=decision,
                error=f"{review_tool} failed: {exc}",
            )

        review_err = _extract_response_error(review_resp)
        if review_err is not None:
            return ExecutionResult(
                allowed=False,
                status="rejected_review",
                dry_run=effective_dry_run,
                policy_decision=decision,
                review_response=review_resp if isinstance(review_resp, dict) else None,
                error=review_err,
            )

        # 4. Dry-run / live-writes-disabled stop
        if effective_dry_run:
            return ExecutionResult(
                allowed=True,
                status="dry_run_reviewed",
                dry_run=True,
                policy_decision=decision,
                review_response=review_resp,
                place_response=None,
                error=None,
            )

        # 5. Live placement (only reachable when dry_run=False AND live_writes_enabled=True)
        try:
            place_resp = self._call_transport(place_tool, params_copy)
        except Exception as exc:
            return ExecutionResult(
                allowed=False,
                status="error_place",
                dry_run=False,
                policy_decision=decision,
                review_response=review_resp,
                place_response=None,
                error=f"{place_tool} failed: {exc}",
            )

        place_err = _extract_response_error(place_resp)
        if place_err is not None:
            return ExecutionResult(
                allowed=False,
                status="rejected_place",
                dry_run=False,
                policy_decision=decision,
                review_response=review_resp,
                place_response=place_resp if isinstance(place_resp, dict) else None,
                error=place_err,
            )

        return ExecutionResult(
            allowed=True,
            status="placed",
            dry_run=False,
            policy_decision=decision,
            review_response=review_resp,
            place_response=place_resp,
            error=None,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _call_transport(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        try:
            return self.transport.call_tool(tool_name, arguments)
        except MCPConnectorError:
            raise
        except Exception as exc:
            raise MCPTransportError(
                f"Transport error calling {tool_name!r}: {exc}"
            ) from exc

    @staticmethod
    def _extract_dict(
        raw: Any, unwrap_keys: Sequence[str], tool_name: str
    ) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise MCPTransportError(
                f"Expected dict from {tool_name}, got {type(raw).__name__}"
            )
        target = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        for key in unwrap_keys:
            if isinstance(target.get(key), dict):
                return dict(target[key])
        return dict(target)

    @classmethod
    def _extract_dict_list(
        cls, raw: Any, keys: Sequence[str], tool_name: str
    ) -> list[dict[str, Any]]:
        items = cls._extract_list(raw, keys, tool_name)
        normalized: list[dict[str, Any]] = []
        for entry in items:
            if not isinstance(entry, dict):
                raise MCPTransportError(
                    f"Malformed entry in {tool_name}: expected dict, got {type(entry).__name__}."
                )
            normalized.append(dict(entry))
        return normalized

    @staticmethod
    def _extract_research_payload(
        raw: Any, list_keys: Sequence[str], tool_name: str
    ) -> dict[str, Any] | list[dict[str, Any]]:
        if isinstance(raw, list):
            normalized: list[dict[str, Any]] = []
            for entry in raw:
                if not isinstance(entry, dict):
                    raise MCPTransportError(
                        f"Malformed entry in {tool_name}: expected dict, got {type(entry).__name__}."
                    )
                normalized.append(dict(entry))
            return normalized
        if isinstance(raw, dict):
            if isinstance(raw.get("data"), list):
                items = raw["data"]
                if not all(isinstance(entry, dict) for entry in items):
                    raise MCPTransportError(
                        f"Malformed entry in {tool_name}: expected dict items."
                    )
                return [dict(entry) for entry in items]
            target = raw.get("data") if isinstance(raw.get("data"), dict) else raw
            if len(target) == 1:
                only_key, only_val = next(iter(target.items()))
                if only_key in list_keys and isinstance(only_val, list):
                    if not all(isinstance(entry, dict) for entry in only_val):
                        raise MCPTransportError(
                            f"Malformed entry in {tool_name}: expected dict items."
                        )
                    return [dict(entry) for entry in only_val]
            return dict(target)
        raise MCPTransportError(
            f"Expected dict or list from {tool_name}, got {type(raw).__name__}"
        )

    @staticmethod
    def _extract_list(raw: Any, keys: Sequence[str], tool_name: str) -> list[Any]:
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            target = raw.get("data") if isinstance(raw.get("data"), dict) else raw
            for key in keys:
                if key in target and isinstance(target[key], list):
                    return target[key]
        raise MCPTransportError(
            f"Expected list or dict containing {keys} from {tool_name}, "
            f"got {type(raw).__name__}"
        )

    @staticmethod
    def _validate_order_params(
        intent: OrderIntent,
        order_params: dict[str, Any],
    ) -> str | None:
        """Fail-closed validation of order_params against intent and one-account policy."""
        expected_ticker = _normalize_ticker(intent.ticker)
        for key in _ORDER_PARAM_TICKER_KEYS:
            if key in order_params and order_params[key] is not None:
                val = order_params[key]
                if not isinstance(val, str) or _normalize_ticker(val) != expected_ticker:
                    return (
                        f"Order params mismatch for {key!r}: {val!r} does not match "
                        f"intent ticker {expected_ticker!r}."
                    )

        expected_side = intent.side.strip().lower()
        for key in _ORDER_PARAM_SIDE_KEYS:
            if key in order_params and order_params[key] is not None:
                val = order_params[key]
                if not isinstance(val, str) or val.strip().lower() != expected_side:
                    return (
                        f"Order params mismatch for {key!r}: {val!r} does not match "
                        f"intent side {expected_side!r}."
                    )

        for key in _ORDER_PARAM_ACCOUNT_KEYS:
            if key in order_params and order_params[key] is not None:
                val = order_params[key]
                if not isinstance(val, str):
                    return (
                        f"Invalid {key!r} value {val!r}: only the 'MCP' account "
                        f"is permitted (COUNCIL.md Protected Core Rule #3)."
                    )
                cleaned = val.strip()
                if cleaned and cleaned.lower() != _ALLOWED_ACCOUNT_NICKNAME:
                    return (
                        f"Order targets unauthorized account {cleaned!r} via {key!r}: "
                        f"only the 'MCP' account is permitted (COUNCIL.md Protected Core Rule #3)."
                    )

        return None

    @staticmethod
    def _find_duplicate_open_order(
        intent: OrderIntent,
        recent_orders: Sequence[dict[str, Any]],
    ) -> dict[str, Any] | None:
        target_symbol = _normalize_ticker(intent.ticker)
        target_side = intent.side.strip().lower()

        for order in recent_orders:
            state = str(order.get("state", "") or "").strip().lower()
            if state in _TERMINAL_ORDER_STATES:
                continue
            order_symbol = _normalize_ticker(str(order.get("ticker", "") or ""))
            order_side = str(order.get("side", "") or "").strip().lower()
            if order_symbol == target_symbol and order_side == target_side:
                return order
        return None
