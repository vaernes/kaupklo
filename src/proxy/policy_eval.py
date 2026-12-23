"""Pure, dependency-light policy evaluator shared by nordnet_guard and pytest.

Supports three explicit execution modes:
- shadow: blocks all order tools (returns SHADOW_BLOCK).
- guarded_approval (default): strict allowlist, LIMIT-only, notional & daily caps.
- direct_llm: opt-in autonomous mode requiring direct_llm.confirm_opt_in == True.
  Bypasses allowlist / LIMIT-only / standard caps while keeping KILL_SWITCH,
  default-deny tool visibility, audit logging, and optional direct_llm ceilings.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

VALID_MODES = {"shadow", "guarded_approval", "direct_llm"}
DecisionCode = Literal["ALLOW_READ", "FORWARD_ORDER", "FORWARD_DIRECT_ORDER", "DENY", "SHADOW_BLOCK"]

DEFAULT_ORDER_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "ticker": ("ticker", "symbol", "instrument_id"),
    "side": ("side", "action", "direction"),
    "order_type": ("order_type", "type"),
    "quantity": ("quantity", "volume", "qty"),
    "price": ("price", "limit_price"),
    "idempotency_key": ("idempotency_key", "client_order_id"),
    "account_id": ("account_id", "accno", "account", "account_number"),
    "instrument_type": ("instrument_type", "asset_class", "security_type"),
}

NORDNET_PLATFORM_MAX_ORDERS_PER_MINUTE = 6
DEFAULT_ALLOWED_INSTRUMENT_TYPES = ("STOCK", "EQUITY", "SHARE", "AKSJE")

VALID_ORDER_SIDES = {"BUY", "SELL"}


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    code: DecisionCode
    reason: str
    execution_mode: str


class PolicyEvaluator:
    def __init__(self, policy: dict) -> None:
        raw_mode = str(policy.get("execution_mode", "guarded_approval")).strip().lower()
        if raw_mode not in VALID_MODES:
            raise ValueError(f"Unsupported execution_mode: {raw_mode!r}")

        self.execution_mode = raw_mode
        self.kill_switch = Path(policy["kill_switch_file"])
        self.read_tools = set(policy["read_only_tools"])
        self.order_tools = set(policy["order_tools"])
        self.allowed_tools = self.read_tools | self.order_tools

        self.allowed_tickers = {str(t).upper() for t in policy.get("allowed_tickers", [])}
        self.allowed_order_types = {str(o).upper() for o in policy.get("allowed_order_types", ["LIMIT"])}
        self.max_order_nok = Decimal(str(policy["max_order_nok"]))
        self.max_orders_per_day = int(policy["max_orders_per_day"])
        self.max_price_deviation_pct = Decimal(str(policy.get("max_price_deviation_pct", "2.0")))

        direct_cfg = policy.get("direct_llm") or {}
        self.direct_confirmed = bool(direct_cfg.get("confirm_opt_in", False))
        self.direct_bypass_allowlist = bool(direct_cfg.get("bypass_allowlist", True))
        self.direct_bypass_order_type = bool(direct_cfg.get("bypass_order_type", True))
        self.direct_max_order_nok = (
            Decimal(str(direct_cfg["max_order_nok"]))
            if direct_cfg.get("max_order_nok") is not None
            else None
        )
        self.direct_max_orders_per_day = (
            int(direct_cfg["max_orders_per_day"])
            if direct_cfg.get("max_orders_per_day") is not None
            else None
        )

        schema_cfg = policy.get("broker_schema") or {}
        self.quote_tool = str(schema_cfg.get("quote_tool", "get_quote"))
        self.quote_ticker_arg = str(schema_cfg.get("quote_ticker_arg", "ticker"))
        self.positions_tool = str(schema_cfg.get("positions_tool", "get_positions"))
        raw_aliases = schema_cfg.get("order_field_aliases") or {}
        self.order_field_aliases: dict[str, tuple[str, ...]] = {
            canonical: tuple(str(a) for a in (raw_aliases.get(canonical) or defaults))
            for canonical, defaults in DEFAULT_ORDER_FIELD_ALIASES.items()
        }

        nn_cfg = policy.get("nordnet_mcp") or {}
        raw_per_min = nn_cfg.get("max_orders_per_minute", NORDNET_PLATFORM_MAX_ORDERS_PER_MINUTE)
        per_min = int(raw_per_min) if raw_per_min is not None else NORDNET_PLATFORM_MAX_ORDERS_PER_MINUTE
        if per_min <= 0 or per_min > NORDNET_PLATFORM_MAX_ORDERS_PER_MINUTE:
            raise ValueError(
                f"nordnet_mcp.max_orders_per_minute must be in 1..{NORDNET_PLATFORM_MAX_ORDERS_PER_MINUTE}, "
                f"got {per_min}"
            )
        self.max_orders_per_minute: int = per_min

        raw_sess_hours = nn_cfg.get("session_max_hours", 12.0)
        self.session_max_hours: float | None = (
            float(raw_sess_hours) if raw_sess_hours is not None else None
        )
        raw_inst_types = nn_cfg.get("allowed_instrument_types")
        self.allowed_instrument_types: set[str] = {
            str(t).strip().upper()
            for t in (
                raw_inst_types if raw_inst_types is not None else DEFAULT_ALLOWED_INSTRUMENT_TYPES
            )
            if str(t).strip()
        }
        raw_acct = nn_cfg.get("designated_account_id")
        self.designated_account_id: str | None = (
            str(raw_acct).strip() if raw_acct is not None and str(raw_acct).strip() else None
        )

    def resolve_arg(self, args: dict, canonical_field: str):
        for name in self.order_field_aliases.get(canonical_field, (canonical_field,)):
            if name in args and args[name] is not None:
                return args[name]
        return None

    def extract_ticker(self, args: dict) -> str | None:
        raw = self.resolve_arg(args, "ticker")
        return str(raw).strip().upper() if raw is not None and str(raw).strip() else None

    def extract_side(self, args: dict) -> str:
        raw = self.resolve_arg(args, "side")
        if raw is None or not str(raw).strip():
            return "BUY"
        return str(raw).strip().upper()

    def extract_idempotency_key(self, args: dict) -> str | None:
        raw = self.resolve_arg(args, "idempotency_key")
        if raw is None:
            return None
        cleaned = str(raw).strip()
        return cleaned or None

    def check_price_band(
        self,
        order_price: Decimal,
        reference_price: Decimal | None,
    ) -> tuple[bool, str]:
        if reference_price is None or not reference_price.is_finite() or reference_price <= 0:
            return False, "quote_unavailable"
        deviation_pct = (abs(order_price - reference_price) / reference_price) * Decimal(100)
        if deviation_pct > self.max_price_deviation_pct:
            return (
                False,
                f"price_band_exceeded:{deviation_pct:.2f}%>{self.max_price_deviation_pct}%",
            )
        return True, "within_price_band"

    def extract_account_id(self, args: dict) -> str | None:
        raw = self.resolve_arg(args, "account_id")
        if raw is None:
            return None
        cleaned = str(raw).strip()
        return cleaned or None

    def extract_instrument_type(self, args: dict) -> str | None:
        raw = self.resolve_arg(args, "instrument_type")
        if raw is None:
            return None
        cleaned = str(raw).strip().upper()
        return cleaned or None

    def evaluate(
        self,
        tool_name: str,
        args: dict,
        *,
        kill_switch_active: bool | None = None,
        orders_today: int = 0,
        orders_last_minute: int = 0,
        session_age_hours: float | None = None,
        reference_price: Decimal | None = None,
        enforce_price_band: bool = False,
        seen_idempotency_keys: set[str] | frozenset[str] | None = None,
        held_quantity: Decimal | None = None,
    ) -> PolicyDecision:
        mode = self.execution_mode
        if tool_name not in self.allowed_tools:
            return PolicyDecision(False, "DENY", "tool_not_allowlisted", mode)

        if tool_name in self.read_tools:
            return PolicyDecision(True, "ALLOW_READ", "read_only_tool", mode)

        ks = self.kill_switch.exists() if kill_switch_active is None else kill_switch_active
        if ks:
            return PolicyDecision(False, "DENY", "kill_switch_active", mode)

        if mode == "shadow":
            return PolicyDecision(False, "SHADOW_BLOCK", "shadow_mode_blocks_orders", mode)

        if mode == "direct_llm" and not self.direct_confirmed:
            return PolicyDecision(False, "DENY", "direct_llm_not_confirmed", mode)

        if (
            session_age_hours is not None
            and self.session_max_hours is not None
            and session_age_hours >= self.session_max_hours
        ):
            return PolicyDecision(
                False,
                "DENY",
                f"nordnet_session_expired:{session_age_hours:.2f}h>={self.session_max_hours:.1f}h",
                mode,
            )

        key = self.extract_idempotency_key(args)
        if key and seen_idempotency_keys and key in seen_idempotency_keys:
            return PolicyDecision(False, "DENY", f"duplicate_idempotency_key:{key}", mode)

        if orders_last_minute >= self.max_orders_per_minute:
            return PolicyDecision(
                False,
                "DENY",
                f"per_minute_order_limit_reached:{orders_last_minute}/{self.max_orders_per_minute}",
                mode,
            )

        acct_id = self.extract_account_id(args)
        if self.designated_account_id is not None and acct_id is not None and acct_id != self.designated_account_id:
            return PolicyDecision(
                False,
                "DENY",
                f"account_not_designated_agent_account:{acct_id}",
                mode,
            )

        inst_type = self.extract_instrument_type(args)
        if inst_type is not None and self.allowed_instrument_types and inst_type not in self.allowed_instrument_types:
            return PolicyDecision(
                False,
                "DENY",
                f"instrument_type_not_allowed:{inst_type}",
                mode,
            )

        if mode == "direct_llm":
            return self._evaluate_direct(args, orders_today, reference_price=reference_price)

        return self._evaluate_guarded(
            args,
            orders_today,
            reference_price=reference_price,
            enforce_price_band=enforce_price_band,
            held_quantity=held_quantity,
        )

    def _parse_order_fields(
        self,
        args: dict,
        *,
        require_price: bool,
    ) -> tuple[str, str, Decimal, Decimal | None] | None:
        try:
            raw_type = self.resolve_arg(args, "order_type")
            raw_ticker = self.resolve_arg(args, "ticker")
            raw_qty = self.resolve_arg(args, "quantity")
            raw_price = self.resolve_arg(args, "price")
            if raw_type is None or raw_ticker is None or raw_qty is None:
                return None
            order_type = str(raw_type).upper()
            ticker = str(raw_ticker).upper()
            qty = Decimal(str(raw_qty))
            if require_price:
                if raw_price is None:
                    return None
                price: Decimal | None = Decimal(str(raw_price))
            else:
                price = Decimal(str(raw_price)) if raw_price is not None else None
        except (InvalidOperation, TypeError):
            return None
        return order_type, ticker, qty, price

    def _evaluate_guarded(
        self,
        args: dict,
        orders_today: int,
        *,
        reference_price: Decimal | None = None,
        enforce_price_band: bool = False,
        held_quantity: Decimal | None = None,
    ) -> PolicyDecision:
        mode = self.execution_mode
        side = self.extract_side(args)
        if side not in VALID_ORDER_SIDES:
            return PolicyDecision(False, "DENY", f"invalid_order_side:{side}", mode)

        parsed = self._parse_order_fields(args, require_price=True)
        if parsed is None:
            if orders_today >= self.max_orders_per_day and side == "BUY":
                return PolicyDecision(False, "DENY", "daily_order_limit_reached", mode)
            return PolicyDecision(False, "DENY", "invalid_or_missing_order_fields", mode)
        order_type, ticker, qty, price = parsed
        assert price is not None

        if order_type not in self.allowed_order_types:
            return PolicyDecision(False, "DENY", f"order_type_not_allowed:{order_type}", mode)
        if qty <= 0 or price <= 0:
            return PolicyDecision(False, "DENY", "non_positive_qty_or_price", mode)

        if side == "SELL" and held_quantity is not None and held_quantity > 0 and qty > held_quantity:
            return PolicyDecision(
                False,
                "DENY",
                f"sell_exceeds_held_position:{qty}>{held_quantity}",
                mode,
            )

        is_verified_sell_exit = (
            side == "SELL"
            and held_quantity is not None
            and held_quantity > 0
            and qty <= held_quantity
        )

        if not is_verified_sell_exit:
            if orders_today >= self.max_orders_per_day:
                return PolicyDecision(False, "DENY", "daily_order_limit_reached", mode)
            if ticker not in self.allowed_tickers:
                return PolicyDecision(False, "DENY", f"ticker_not_allowed:{ticker}", mode)
            notional = qty * price
            if notional > self.max_order_nok:
                return PolicyDecision(False, "DENY", f"exceeds_max_order_nok:{notional}", mode)

        if enforce_price_band or reference_price is not None:
            ok, band_reason = self.check_price_band(price, reference_price)
            if not ok:
                return PolicyDecision(False, "DENY", band_reason, mode)

        reason = "passed_guarded_sell_exit" if is_verified_sell_exit else "passed_guarded_policy"
        return PolicyDecision(True, "FORWARD_ORDER", reason, mode)

    def _evaluate_direct(
        self,
        args: dict,
        orders_today: int,
        *,
        reference_price: Decimal | None = None,
    ) -> PolicyDecision:
        mode = self.execution_mode
        side = self.extract_side(args)
        if side not in VALID_ORDER_SIDES:
            return PolicyDecision(False, "DENY", f"invalid_order_side:{side}", mode)
        if self.direct_max_orders_per_day is not None and orders_today >= self.direct_max_orders_per_day:
            return PolicyDecision(False, "DENY", "direct_daily_order_limit_reached", mode)

        parsed = self._parse_order_fields(args, require_price=False)
        if parsed is None:
            return PolicyDecision(False, "DENY", "invalid_or_missing_order_fields", mode)
        order_type, ticker, qty, price = parsed

        if qty <= 0:
            return PolicyDecision(False, "DENY", "non_positive_qty", mode)
        if price is not None and price <= 0:
            return PolicyDecision(False, "DENY", "non_positive_price", mode)
        if not self.direct_bypass_order_type and order_type not in self.allowed_order_types:
            return PolicyDecision(False, "DENY", f"order_type_not_allowed:{order_type}", mode)
        if not self.direct_bypass_allowlist and ticker not in self.allowed_tickers:
            return PolicyDecision(False, "DENY", f"ticker_not_allowed:{ticker}", mode)
        if self.direct_max_order_nok is not None:
            effective_price = price if price is not None else reference_price
            if effective_price is None or not effective_price.is_finite() or effective_price <= 0:
                return PolicyDecision(False, "DENY", "price_required_for_direct_cap_check", mode)
            notional = qty * effective_price
            if notional > self.direct_max_order_nok:
                return PolicyDecision(False, "DENY", f"exceeds_direct_max_order_nok:{notional}", mode)

        return PolicyDecision(True, "FORWARD_DIRECT_ORDER", "passed_direct_llm_policy", mode)
