"""Multi-exchange registry for Nordnet markets (Nordic, US, and Europe).

Loads config/exchanges.yaml (with mtime-based hot reload) and maps tickers to
their exchange MIC, Yahoo Finance symbol, currency, timezone, trading hours,
default official filing source, and Nordnet cross-currency FX fee assumptions.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_EXCHANGES_PATH = Path("config/exchanges.yaml")


@dataclass(frozen=True)
class ExchangeInfo:
    mic: str
    name: str
    region: str
    country: str
    yahoo_suffix: str
    currency: str
    timezone: str
    open_time: str
    close_time: str
    eod_scan_time: str
    open_pricing_time: str
    news_sources: tuple[str, ...] = ()
    enabled: bool = True


@dataclass(frozen=True)
class FxModelConfig:
    account_base_currency: str = "NOK"
    mode: str = "auto_fx"
    auto_fx_bps_per_side: float = 25.0
    manual_fx_bps_per_side: float = 7.5

    def fx_bps_per_side_for(self, instrument_currency: str) -> float:
        cur = instrument_currency.strip().upper()
        base = self.account_base_currency.strip().upper()
        if not cur or cur == base:
            return 0.0
        if self.mode == "manual_fx":
            return float(self.manual_fx_bps_per_side)
        return float(self.auto_fx_bps_per_side)


def _builtin_exchanges() -> dict[str, ExchangeInfo]:
    return {
        "XOSL": ExchangeInfo(
            mic="XOSL",
            name="Oslo Børs",
            region="nordic",
            country="NO",
            yahoo_suffix=".OL",
            currency="NOK",
            timezone="Europe/Oslo",
            open_time="09:00",
            close_time="16:25",
            eod_scan_time="17:00",
            open_pricing_time="09:05",
            news_sources=("oslobors_newsweb",),
        ),
        "XSTO": ExchangeInfo(
            mic="XSTO",
            name="Nasdaq Stockholm",
            region="nordic",
            country="SE",
            yahoo_suffix=".ST",
            currency="SEK",
            timezone="Europe/Stockholm",
            open_time="09:00",
            close_time="17:30",
            eod_scan_time="18:00",
            open_pricing_time="09:05",
            news_sources=("nordic_cision_rss",),
        ),
        "XCSE": ExchangeInfo(
            mic="XCSE",
            name="Nasdaq Copenhagen",
            region="nordic",
            country="DK",
            yahoo_suffix=".CO",
            currency="DKK",
            timezone="Europe/Copenhagen",
            open_time="09:00",
            close_time="17:00",
            eod_scan_time="17:30",
            open_pricing_time="09:05",
            news_sources=("nordic_cision_rss",),
        ),
        "XHEL": ExchangeInfo(
            mic="XHEL",
            name="Nasdaq Helsinki",
            region="nordic",
            country="FI",
            yahoo_suffix=".HE",
            currency="EUR",
            timezone="Europe/Helsinki",
            open_time="10:00",
            close_time="18:30",
            eod_scan_time="19:00",
            open_pricing_time="10:05",
            news_sources=("nordic_cision_rss",),
        ),
        "XNAS": ExchangeInfo(
            mic="XNAS",
            name="NASDAQ",
            region="us",
            country="US",
            yahoo_suffix="",
            currency="USD",
            timezone="America/New_York",
            open_time="09:30",
            close_time="16:00",
            eod_scan_time="16:30",
            open_pricing_time="09:35",
            news_sources=("sec_edgar",),
        ),
        "XNYS": ExchangeInfo(
            mic="XNYS",
            name="New York Stock Exchange",
            region="us",
            country="US",
            yahoo_suffix="",
            currency="USD",
            timezone="America/New_York",
            open_time="09:30",
            close_time="16:00",
            eod_scan_time="16:30",
            open_pricing_time="09:35",
            news_sources=("sec_edgar",),
        ),
        "XETR": ExchangeInfo(
            mic="XETR",
            name="Deutsche Börse Xetra",
            region="eu",
            country="DE",
            yahoo_suffix=".DE",
            currency="EUR",
            timezone="Europe/Berlin",
            open_time="09:00",
            close_time="17:30",
            eod_scan_time="18:00",
            open_pricing_time="09:05",
            news_sources=(),
        ),
        "XLON": ExchangeInfo(
            mic="XLON",
            name="London Stock Exchange",
            region="eu",
            country="GB",
            yahoo_suffix=".L",
            currency="GBP",
            timezone="Europe/London",
            open_time="08:00",
            close_time="16:30",
            eod_scan_time="17:00",
            open_pricing_time="08:05",
            news_sources=(),
        ),
    }


class ExchangeRegistry:
    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path or DEFAULT_EXCHANGES_PATH
        self._mtime_ns: int = -1
        self.default_exchange: str = "XOSL"
        self.fx_model: FxModelConfig = FxModelConfig()
        self._exchanges: dict[str, ExchangeInfo] = _builtin_exchanges()
        self.reload()

    def reload(self) -> None:
        if not self.config_path.exists():
            self._exchanges = _builtin_exchanges()
            self._mtime_ns = -1
            return
        stat = self.config_path.stat()
        raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        self.default_exchange = str(raw.get("default_exchange", "XOSL")).strip().upper()
        fx_raw = raw.get("fx_model") or {}
        self.fx_model = FxModelConfig(
            account_base_currency=str(fx_raw.get("account_base_currency", "NOK")).strip().upper(),
            mode=str(fx_raw.get("mode", "auto_fx")).strip().lower(),
            auto_fx_bps_per_side=float(fx_raw.get("auto_fx_bps_per_side", 25.0)),
            manual_fx_bps_per_side=float(fx_raw.get("manual_fx_bps_per_side", 7.5)),
        )
        loaded: dict[str, ExchangeInfo] = {}
        for mic, cfg in (raw.get("exchanges") or {}).items():
            if not isinstance(cfg, dict):
                continue
            code = str(mic).strip().upper()
            loaded[code] = ExchangeInfo(
                mic=code,
                name=str(cfg.get("name", code)),
                region=str(cfg.get("region", "other")).lower(),
                country=str(cfg.get("country", "")).upper(),
                yahoo_suffix=str(cfg.get("yahoo_suffix") or "").upper(),
                currency=str(cfg.get("currency", "NOK")).upper(),
                timezone=str(cfg.get("timezone", "Europe/Oslo")),
                open_time=str(cfg.get("open_time", "09:00")),
                close_time=str(cfg.get("close_time", "16:25")),
                eod_scan_time=str(cfg.get("eod_scan_time", "17:00")),
                open_pricing_time=str(cfg.get("open_pricing_time", "09:05")),
                news_sources=tuple(str(s) for s in (cfg.get("news_sources") or [])),
                enabled=bool(cfg.get("enabled", True)),
            )
        if loaded:
            self._exchanges = loaded
        self._mtime_ns = stat.st_mtime_ns

    def _ensure_fresh(self) -> None:
        if not self.config_path.exists():
            return
        if self.config_path.stat().st_mtime_ns != self._mtime_ns:
            self.reload()

    def list_exchanges(self, *, enabled_only: bool = False) -> list[ExchangeInfo]:
        self._ensure_fresh()
        items = list(self._exchanges.values())
        if enabled_only:
            items = [e for e in items if e.enabled]
        return items

    def get(self, mic: str) -> ExchangeInfo:
        self._ensure_fresh()
        code = mic.strip().upper()
        if code not in self._exchanges:
            raise KeyError(f"Unknown exchange MIC: {mic!r}")
        return self._exchanges[code]

    def resolve_ticker(self, raw_ticker: str) -> tuple[ExchangeInfo, str, str]:
        """Resolve a ticker string to (ExchangeInfo, canonical_id, yahoo_symbol).

        Examples:
          - "EQNR"      -> (XOSL, "EQNR", "EQNR.OL")
          - "EQNR.OL"   -> (XOSL, "EQNR", "EQNR.OL")
          - "VOLV-B.ST" -> (XSTO, "VOLV-B.ST", "VOLV-B.ST")
          - "XNAS:AAPL" -> (XNAS, "AAPL", "AAPL")
          - "SAP.DE"    -> (XETR, "SAP.DE", "SAP.DE")
        """
        self._ensure_fresh()
        cleaned = raw_ticker.strip().upper()
        if not cleaned:
            raise ValueError("Ticker cannot be empty")

        # 1. Explicit MIC prefix: "XNAS:AAPL" / "XSTO:VOLV-B"
        if ":" in cleaned:
            mic_part, sym_part = cleaned.split(":", 1)
            mic = mic_part.strip().upper()
            sym = sym_part.strip().upper()
            if mic not in self._exchanges or not sym:
                raise ValueError(f"Invalid exchange-prefixed ticker: {raw_ticker!r}")
            ex = self._exchanges[mic]
            if ex.mic == self.default_exchange:
                canon = sym.removesuffix(ex.yahoo_suffix) if ex.yahoo_suffix else sym
                yahoo = f"{canon}{ex.yahoo_suffix}" if ex.yahoo_suffix else canon
                return ex, canon, yahoo
            if ex.yahoo_suffix and not sym.endswith(ex.yahoo_suffix):
                yahoo = f"{sym}{ex.yahoo_suffix}"
                return ex, yahoo, yahoo
            return ex, sym, sym

        # 2. Match known exchange Yahoo suffix: ".OL", ".ST", ".CO", ".HE", ".DE", ".L"
        for ex in sorted(
            self._exchanges.values(),
            key=lambda e: len(e.yahoo_suffix),
            reverse=True,
        ):
            if ex.yahoo_suffix and cleaned.endswith(ex.yahoo_suffix):
                if ex.mic == self.default_exchange:
                    canon = cleaned.removesuffix(ex.yahoo_suffix)
                    return ex, canon, cleaned
                return ex, cleaned, cleaned

        # 3. Bare ticker defaults to default_exchange (XOSL / .OL for backwards compat)
        default_ex = self._exchanges.get(self.default_exchange) or next(
            iter(self._exchanges.values())
        )
        yahoo = f"{cleaned}{default_ex.yahoo_suffix}" if default_ex.yahoo_suffix else cleaned
        return default_ex, cleaned, yahoo

    def effective_slippage_bps_per_side(
        self,
        raw_ticker: str,
        base_slippage_bps: float = 5.0,
    ) -> float:
        """Return base execution slippage plus Nordnet FX spread when crossing currencies."""
        ex, _canon, _yahoo = self.resolve_ticker(raw_ticker)
        return float(base_slippage_bps) + self.fx_model.fx_bps_per_side_for(ex.currency)

    def to_api_payload(self) -> dict[str, Any]:
        self._ensure_fresh()
        return {
            "default_exchange": self.default_exchange,
            "fx_model": {
                "account_base_currency": self.fx_model.account_base_currency,
                "mode": self.fx_model.mode,
                "auto_fx_bps_per_side": self.fx_model.auto_fx_bps_per_side,
                "manual_fx_bps_per_side": self.fx_model.manual_fx_bps_per_side,
            },
            "exchanges": [
                {
                    "mic": e.mic,
                    "name": e.name,
                    "region": e.region,
                    "country": e.country,
                    "yahoo_suffix": e.yahoo_suffix,
                    "currency": e.currency,
                    "timezone": e.timezone,
                    "open_time": e.open_time,
                    "close_time": e.close_time,
                    "eod_scan_time": e.eod_scan_time,
                    "open_pricing_time": e.open_pricing_time,
                    "news_sources": list(e.news_sources),
                    "fx_bps_per_side": self.fx_model.fx_bps_per_side_for(e.currency),
                    "enabled": e.enabled,
                }
                for e in self._exchanges.values()
            ],
        }
