"""Pluggable official exchange filings and authenticated financial news API connectors.

Supports:
- Official filings (no API key): Oslo Børs NewsWeb, SEC EDGAR, Nordic Cision/MFN RSS
- Authenticated news APIs (user API key in OS Keyring / env): Finnhub, Alpha Vantage, Marketaux

Secrets are read strictly from environment variables / SecretStore and never
written to config files, workspace/, or LLM prompts.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from src.quant.exchanges import ExchangeRegistry
from src.quant.ingest import (
    NewsAnnouncement,
    canonical_ticker,
    fetch_newsweb_announcements,
    parse_rss_fallback,
)

logger = logging.getLogger(__name__)

DEFAULT_NEWS_SOURCES_PATH = Path("config/news_sources.yaml")


def _safe_iso_from_epoch(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=UTC).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OSError):
        return ""


def _parse_alpha_vantage_ts(raw: str) -> str:
    """Convert Alpha Vantage timestamp '20261222T083000' -> '2026-12-22T08:30:00Z'."""
    cleaned = raw.strip()
    if len(cleaned) >= 15 and "T" in cleaned:
        try:
            dt = datetime.strptime(cleaned[:15], "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
            return dt.isoformat().replace("+00:00", "Z")
        except ValueError:
            pass
    return cleaned


def fetch_sec_edgar_filings(
    ticker: str,
    *,
    from_date: date,
    to_date: date,
    client: httpx.Client,
    base_url: str = "https://data.sec.gov",
    tickers_url: str = "https://www.sec.gov/files/company_tickers.json",
    user_agent: str = "NordClaw/0.4 (self-hosted-workbench)",
    max_filings: int = 10,
    cik_cache: dict[str, str] | None = None,
) -> list[NewsAnnouncement]:
    """Fetch recent material SEC EDGAR filings (8-K, 10-Q, 10-K, 6-K, 20-F) for a US ticker."""
    sym = canonical_ticker(ticker).split(".")[0]
    headers = {"User-Agent": user_agent, "Accept": "application/json"}

    cache = cik_cache if cik_cache is not None else {}
    if not cache:
        t_resp = client.get(tickers_url, headers=headers)
        t_resp.raise_for_status()
        for entry in (t_resp.json() or {}).values():
            if isinstance(entry, dict) and entry.get("ticker") and entry.get("cik_str") is not None:
                cache[str(entry["ticker"]).strip().upper()] = f"{int(entry['cik_str']):010d}"

    cik = cache.get(sym)
    if not cik:
        logger.debug("SEC EDGAR CIK not found for ticker %s", sym)
        return []

    sub_url = f"{base_url.rstrip('/')}/submissions/CIK{cik}.json"
    s_resp = client.get(sub_url, headers=headers)
    s_resp.raise_for_status()
    payload = s_resp.json() or {}
    recent = (payload.get("filings") or {}).get("recent") or {}
    issuer_name = str(payload.get("name") or "")

    forms = recent.get("form") or []
    filing_dates = recent.get("filingDate") or []
    accessions = recent.get("accessionNumber") or []
    primary_docs = recent.get("primaryDocument") or []
    descriptions = recent.get("primaryDocDescription") or []

    allowed_forms = {"8-K", "8-K/A", "10-Q", "10-K", "6-K", "20-F"}
    results: list[NewsAnnouncement] = []
    cik_int = str(int(cik))

    for i, raw_form in enumerate(forms):
        form = str(raw_form or "").strip().upper()
        if form not in allowed_forms:
            continue
        fdate_str = str(filing_dates[i]) if i < len(filing_dates) else ""
        try:
            fdate = date.fromisoformat(fdate_str[:10])
        except ValueError:
            continue
        if fdate < from_date or fdate > to_date:
            continue
        acc = str(accessions[i]) if i < len(accessions) else f"idx-{i}"
        acc_nodash = acc.replace("-", "")
        doc = str(primary_docs[i]) if i < len(primary_docs) else ""
        desc = str(descriptions[i]) if i < len(descriptions) else form
        url = (
            f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{doc}"
            if doc
            else f"https://www.sec.gov/edgar/browse/?CIK={cik}"
        )
        results.append(
            NewsAnnouncement(
                message_id=f"sec:{acc}",
                ticker=sym,
                issuer_name=issuer_name,
                title=f"SEC {form}: {desc or form}",
                published_at=f"{fdate.isoformat()}T00:00:00Z",
                url=url,
                oam_mandatory=True,
                source="sec_edgar",
            )
        )
        if len(results) >= max_filings:
            break
    return results


def fetch_finnhub_company_news(
    ticker: str,
    *,
    from_date: date,
    to_date: date,
    api_key: str,
    client: httpx.Client,
    base_url: str = "https://finnhub.io/api/v1",
    max_items: int = 10,
) -> list[NewsAnnouncement]:
    """Fetch company news via Finnhub REST API (requires user FINNHUB_API_KEY)."""
    url = f"{base_url.rstrip('/')}/company-news"
    resp = client.get(
        url,
        params={
            "symbol": ticker,
            "from": from_date.isoformat(),
            "to": to_date.isoformat(),
            "token": api_key,
        },
    )
    resp.raise_for_status()
    items = resp.json() or []
    results: list[NewsAnnouncement] = []
    for raw in items[:max_items]:
        if not isinstance(raw, dict):
            continue
        headline = str(raw.get("headline") or "").strip()
        if not headline:
            continue
        msg_id = str(raw.get("id") or f"fh-{len(results)}")
        results.append(
            NewsAnnouncement(
                message_id=f"finnhub:{msg_id}",
                ticker=ticker,
                title=headline,
                published_at=_safe_iso_from_epoch(raw.get("datetime")),
                url=str(raw.get("url") or ""),
                body=str(raw.get("summary") or "").strip() or None,
                source="finnhub",
            )
        )
    return results


def fetch_alpha_vantage_news(
    ticker: str,
    *,
    from_date: date,
    api_key: str,
    client: httpx.Client,
    base_url: str = "https://www.alphavantage.co/query",
    max_items: int = 10,
) -> list[NewsAnnouncement]:
    """Fetch news sentiment via Alpha Vantage API (requires ALPHA_VANTAGE_API_KEY)."""
    time_from = f"{from_date.strftime('%Y%m%d')}T0000"
    resp = client.get(
        base_url,
        params={
            "function": "NEWS_SENTIMENT",
            "tickers": ticker,
            "time_from": time_from,
            "limit": str(max_items),
            "apikey": api_key,
        },
    )
    resp.raise_for_status()
    feed = (resp.json() or {}).get("feed") or []
    results: list[NewsAnnouncement] = []
    for idx, raw in enumerate(feed[:max_items]):
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        if not title:
            continue
        url = str(raw.get("url") or "")
        results.append(
            NewsAnnouncement(
                message_id=f"av:{idx}:{raw.get('time_published', '')}",
                ticker=ticker,
                title=title,
                published_at=_parse_alpha_vantage_ts(str(raw.get("time_published") or "")),
                url=url,
                body=str(raw.get("summary") or "").strip() or None,
                source="alpha_vantage",
            )
        )
    return results


def fetch_marketaux_news(
    ticker: str,
    *,
    from_date: date,
    api_key: str,
    client: httpx.Client,
    base_url: str = "https://api.marketaux.com/v1/news/all",
    max_items: int = 10,
) -> list[NewsAnnouncement]:
    """Fetch financial news via Marketaux API (requires MARKETAUX_API_KEY)."""
    resp = client.get(
        base_url,
        params={
            "symbols": ticker,
            "published_after": from_date.isoformat(),
            "filter_entities": "true",
            "limit": str(max_items),
            "api_token": api_key,
        },
    )
    resp.raise_for_status()
    data = (resp.json() or {}).get("data") or []
    results: list[NewsAnnouncement] = []
    for raw in data[:max_items]:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        if not title:
            continue
        msg_id = str(raw.get("uuid") or f"mx-{len(results)}")
        body = str(raw.get("description") or raw.get("snippet") or "").strip() or None
        results.append(
            NewsAnnouncement(
                message_id=f"marketaux:{msg_id}",
                ticker=ticker,
                title=title,
                published_at=str(raw.get("published_at") or ""),
                url=str(raw.get("url") or ""),
                body=body,
                source="marketaux",
            )
        )
    return results


class NewsSourceRegistry:
    """Registry managing official filing feeds and authenticated financial news APIs."""

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path or DEFAULT_NEWS_SOURCES_PATH
        self._mtime_ns: int = -1
        self._sources: dict[str, dict[str, Any]] = {}
        self.reload()

    def reload(self) -> None:
        if not self.config_path.exists():
            self._sources = {
                "oslobors_newsweb": {
                    "type": "newsweb_json",
                    "label": "Oslo Børs NewsWeb",
                    "base_url": "https://api3.oslo.oslobors.no",
                    "exchanges": ["XOSL"],
                    "requires_api_key": False,
                    "enabled": True,
                },
                "sec_edgar": {
                    "type": "sec_edgar",
                    "label": "SEC EDGAR Filings (8-K / 10-Q / 10-K)",
                    "base_url": "https://data.sec.gov",
                    "tickers_url": "https://www.sec.gov/files/company_tickers.json",
                    "user_agent_env": "SEC_EDGAR_USER_AGENT",
                    "default_user_agent": "NordClaw/0.4 (self-hosted-workbench)",
                    "exchanges": ["XNAS", "XNYS"],
                    "requires_api_key": False,
                    "enabled": True,
                },
            }
            self._mtime_ns = -1
            return
        stat = self.config_path.stat()
        raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        self._sources = {
            str(k): dict(v)
            for k, v in (raw.get("sources") or {}).items()
            if isinstance(v, dict)
        }
        self._mtime_ns = stat.st_mtime_ns

    def _ensure_fresh(self) -> None:
        if not self.config_path.exists():
            return
        if self.config_path.stat().st_mtime_ns != self._mtime_ns:
            self.reload()

    def list_sources(self) -> list[dict[str, Any]]:
        self._ensure_fresh()
        out: list[dict[str, Any]] = []
        for source_id, cfg in self._sources.items():
            env_name = str(cfg.get("api_key_env") or "")
            requires_key = bool(cfg.get("requires_api_key", False))
            configured = True if not requires_key else bool(os.environ.get(env_name, ""))
            out.append(
                {
                    "id": source_id,
                    "type": str(cfg.get("type") or ""),
                    "label": str(cfg.get("label") or source_id),
                    "exchanges": list(cfg.get("exchanges") or []),
                    "requires_api_key": requires_key,
                    "api_key_env": env_name,
                    "api_key_configured": configured,
                    "enabled": bool(cfg.get("enabled", False)),
                }
            )
        return out

    def fetch_for_tickers(
        self,
        tickers: Sequence[str],
        *,
        from_date: date,
        to_date: date,
        exchanges: ExchangeRegistry | None = None,
        http_client: httpx.Client | None = None,
        timeout: float = 10.0,
        rate_limit_sec: float = 0.25,
    ) -> list[NewsAnnouncement]:
        """Fetch and deduplicate announcements across all enabled sources matching each ticker's exchange."""
        self._ensure_fresh()
        reg = exchanges or ExchangeRegistry()
        owns_client = http_client is None
        client = http_client or httpx.Client(
            timeout=timeout,
            headers={"User-Agent": "NordClaw/0.4", "Accept": "application/json"},
        )
        deduped: dict[tuple[str, str], NewsAnnouncement] = {}
        cik_cache: dict[str, str] = {}

        try:
            # Group tickers by exchange MIC.
            by_mic: dict[str, list[tuple[str, str]]] = {}
            for raw_t in tickers:
                try:
                    ex, canon, yahoo = reg.resolve_ticker(raw_t)
                except ValueError:
                    continue
                by_mic.setdefault(ex.mic, []).append((canon, yahoo))

            for mic, ticker_pairs in by_mic.items():
                for source_id, cfg in self._sources.items():
                    if not bool(cfg.get("enabled", False)):
                        continue
                    supported = {str(m).upper() for m in (cfg.get("exchanges") or [])}
                    if supported and mic not in supported:
                        continue
                    src_type = str(cfg.get("type") or "")
                    requires_key = bool(cfg.get("requires_api_key", False))
                    api_key_env = str(cfg.get("api_key_env") or "")
                    api_key = os.environ.get(api_key_env, "") if api_key_env else ""
                    if requires_key and not api_key:
                        continue

                    try:
                        if src_type == "newsweb_json":
                            items = fetch_newsweb_announcements(
                                [c for c, _y in ticker_pairs],
                                from_date=from_date,
                                to_date=to_date,
                                client=client,
                                api_base=str(cfg.get("base_url") or "https://api3.oslo.oslobors.no"),
                                rate_limit_sec=rate_limit_sec,
                            )
                            for ann in items:
                                deduped[(ann.ticker, ann.message_id)] = ann
                            continue

                        for canon, yahoo in ticker_pairs:
                            if src_type == "sec_edgar":
                                ua_env = str(cfg.get("user_agent_env") or "SEC_EDGAR_USER_AGENT")
                                ua = os.environ.get(ua_env) or str(
                                    cfg.get("default_user_agent") or "NordClaw/0.4"
                                )
                                items = fetch_sec_edgar_filings(
                                    canon,
                                    from_date=from_date,
                                    to_date=to_date,
                                    client=client,
                                    base_url=str(cfg.get("base_url") or "https://data.sec.gov"),
                                    tickers_url=str(
                                        cfg.get("tickers_url")
                                        or "https://www.sec.gov/files/company_tickers.json"
                                    ),
                                    user_agent=ua,
                                    cik_cache=cik_cache,
                                )
                            elif src_type == "rss_feed":
                                feed_map = cfg.get("feed_urls") or {}
                                feed_url = str(
                                    feed_map.get(yahoo)
                                    or feed_map.get(canon)
                                    or cfg.get("default_feed_url")
                                    or ""
                                ).strip()
                                if not feed_url:
                                    continue
                                rss_resp = client.get(feed_url)
                                rss_resp.raise_for_status()
                                items = parse_rss_fallback(rss_resp.text, ticker=canon)
                            elif src_type == "finnhub":
                                items = fetch_finnhub_company_news(
                                    yahoo,
                                    from_date=from_date,
                                    to_date=to_date,
                                    api_key=api_key,
                                    client=client,
                                    base_url=str(cfg.get("base_url") or "https://finnhub.io/api/v1"),
                                )
                            elif src_type == "alpha_vantage":
                                items = fetch_alpha_vantage_news(
                                    canon,
                                    from_date=from_date,
                                    api_key=api_key,
                                    client=client,
                                    base_url=str(
                                        cfg.get("base_url") or "https://www.alphavantage.co/query"
                                    ),
                                )
                            elif src_type == "marketaux":
                                items = fetch_marketaux_news(
                                    yahoo,
                                    from_date=from_date,
                                    api_key=api_key,
                                    client=client,
                                    base_url=str(
                                        cfg.get("base_url") or "https://api.marketaux.com/v1/news/all"
                                    ),
                                )
                            else:
                                continue
                            for ann in items:
                                deduped[(ann.ticker, ann.message_id)] = ann
                    except Exception as exc:  # noqa: BLE001 - isolate per-source fetch errors
                        logger.warning("News source %s failed for %s: %s", source_id, mic, exc)
        finally:
            if owns_client:
                client.close()

        results = list(deduped.values())
        results.sort(key=lambda a: (a.published_at, a.ticker, a.message_id), reverse=True)
        return results

    async def test_source(
        self,
        source_id: str,
        *,
        api_key_override: str | None = None,
        timeout_sec: float = 8.0,
        http_client: Any = None,
    ) -> dict[str, Any]:
        """Probe a configured news/filing source without echoing any API key."""
        self._ensure_fresh()
        cfg = self._sources.get(source_id)
        if cfg is None:
            return {"ok": False, "source_id": source_id, "detail": f"Unknown source: {source_id}"}

        src_type = str(cfg.get("type") or "")
        requires_key = bool(cfg.get("requires_api_key", False))
        env_name = str(cfg.get("api_key_env") or "")
        api_key = (
            api_key_override.strip()
            if api_key_override and api_key_override.strip()
            else os.environ.get(env_name, "")
        )
        if requires_key and not api_key:
            return {
                "ok": False,
                "source_id": source_id,
                "detail": f"Missing API key ({env_name})",
            }

        today = date.today()
        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=timeout_sec)
        try:
            if src_type == "newsweb_json":
                url = f"{str(cfg.get('base_url', 'https://api3.oslo.oslobors.no')).rstrip('/')}/v1/newsreader/list"
                resp = await client.get(url, params={"issuer": "EQNR", "fromDate": today.isoformat(), "toDate": today.isoformat()})
            elif src_type == "sec_edgar":
                ua = os.environ.get(str(cfg.get("user_agent_env") or "SEC_EDGAR_USER_AGENT")) or str(
                    cfg.get("default_user_agent") or "NordClaw/0.4"
                )
                url = str(cfg.get("tickers_url") or "https://www.sec.gov/files/company_tickers.json")
                resp = await client.get(url, headers={"User-Agent": ua})
            elif src_type == "rss_feed":
                url = str(cfg.get("default_feed_url") or "")
                if not url:
                    return {
                        "ok": False,
                        "source_id": source_id,
                        "detail": "No default_feed_url configured (add per-ticker feed_urls or a default feed URL)",
                    }
                resp = await client.get(url)
            elif src_type == "finnhub":
                url = f"{str(cfg.get('base_url', 'https://finnhub.io/api/v1')).rstrip('/')}/company-news"
                resp = await client.get(
                    url,
                    params={"symbol": "AAPL", "from": today.isoformat(), "to": today.isoformat(), "token": api_key},
                )
            elif src_type == "alpha_vantage":
                url = str(cfg.get("base_url") or "https://www.alphavantage.co/query")
                resp = await client.get(url, params={"function": "NEWS_SENTIMENT", "tickers": "AAPL", "limit": "1", "apikey": api_key})
            elif src_type == "marketaux":
                url = str(cfg.get("base_url") or "https://api.marketaux.com/v1/news/all")
                resp = await client.get(url, params={"symbols": "AAPL", "limit": "1", "api_token": api_key})
            else:
                return {"ok": False, "source_id": source_id, "detail": f"Unsupported type: {src_type}"}

            ok = 200 <= resp.status_code < 300
            return {
                "ok": ok,
                "source_id": source_id,
                "status_code": resp.status_code,
                "detail": "Connected" if ok else f"HTTP {resp.status_code}",
            }
        except Exception as exc:  # noqa: BLE001 - return diagnostic string
            return {"ok": False, "source_id": source_id, "detail": f"{type(exc).__name__}: {exc}"}
        finally:
            if owns_client:
                await client.aclose()
