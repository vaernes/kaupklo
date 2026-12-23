"""Deterministic daily OHLCV (yfinance/.OL) and Oslo Børs NewsWeb ingestion.

Writes immutable snapshots under workspace/runs/YYYY-MM-DD/ using atomic
temp-file + os.replace writes and records SHA-256 provenance digests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import feedparser
import httpx
import pandas as pd
from pydantic import BaseModel, Field

from src.quant.ledger import compute_provenance_hash

logger = logging.getLogger(__name__)

DEFAULT_NEWSWEB_API_URL = "https://api3.oslo.oslobors.no"
NEWSWEB_URLS_JSON = "https://newsweb.oslobors.no/urls.json"
REQUIRED_OHLCV_COLUMNS = ("Open", "High", "Low", "Close", "Volume")
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

OhlcvFetcher = Callable[[str, date], pd.DataFrame]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_bytes(dest: Path, data: bytes) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.{os.getpid()}.tmp"
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return sha256_bytes(data)


def atomic_write_json(dest: Path, payload: Any) -> str:
    encoded = (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    return atomic_write_bytes(dest, encoded)


def atomic_write_parquet(dest: Path, df: pd.DataFrame) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.{os.getpid()}.tmp"
    try:
        df.to_parquet(tmp_path)
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return sha256_file(dest)


def canonical_ticker(ticker: str) -> str:
    cleaned = ticker.strip().upper()
    cleaned = cleaned.removesuffix(".OL")
    return cleaned


def to_yahoo_symbol(ticker: str) -> str:
    cleaned = ticker.strip().upper()
    if "." in cleaned:
        return cleaned
    return f"{cleaned}.OL"


def _flatten_ohlcv_columns(df: pd.DataFrame, ticker: str) -> pd.DataFrame:
    if not isinstance(df.columns, pd.MultiIndex):
        return df.copy()

    canon = canonical_ticker(ticker)
    yahoo = to_yahoo_symbol(ticker)
    target_names = {c.lower() for c in REQUIRED_OHLCV_COLUMNS}
    wanted_symbols = {canon, yahoo}

    selected: dict[str, pd.Series] = {}
    for col in df.columns:
        parts = [str(p).strip() for p in col]
        lower_parts = [p.lower() for p in parts]
        match_idx = next((i for i, lp in enumerate(lower_parts) if lp in target_names), None)
        if match_idx is None:
            continue
        field_key = lower_parts[match_idx]
        other_upper = {parts[i].upper() for i in range(len(parts)) if i != match_idx}
        if field_key not in selected or bool(other_upper & wanted_symbols):
            selected[field_key] = df[col]

    out = pd.DataFrame(index=df.index)
    for target in REQUIRED_OHLCV_COLUMNS:
        key = target.lower()
        if key in selected:
            out[target] = selected[key]
    return out


def normalize_ohlcv_df(df: pd.DataFrame, ticker: str) -> pd.DataFrame:
    if df is None or df.empty:
        raise ValueError(f"{ticker}: empty OHLCV dataframe.")

    work = _flatten_ohlcv_columns(df, ticker)
    col_map = {str(c).strip().lower(): c for c in work.columns}
    date_col = col_map.get("date") or col_map.get("timestamp") or col_map.get("datetime")
    if date_col is not None:
        idx = pd.to_datetime(work[date_col])
        work = work.set_index(idx)
    else:
        work.index = pd.to_datetime(work.index)

    if getattr(work.index, "tz", None) is not None:
        work.index = work.index.tz_localize(None)
    work.index.name = "Date"

    rename_map: dict[Any, str] = {}
    for target in REQUIRED_OHLCV_COLUMNS:
        src = col_map.get(target.lower())
        if src is None:
            raise ValueError(f"{ticker}: missing required OHLCV column '{target}'.")
        rename_map[src] = target

    out = work.rename(columns=rename_map)[list(REQUIRED_OHLCV_COLUMNS)].copy()
    for col in REQUIRED_OHLCV_COLUMNS:
        out[col] = pd.to_numeric(out[col], errors="coerce").astype("float64")

    out = out.sort_index()
    out = out[~out.index.duplicated(keep="last")]
    valid_mask = (
        out[["Open", "High", "Low", "Close"]].notna().all(axis=1)
        & (out[["Open", "High", "Low", "Close"]] > 0).all(axis=1)
        & out["Volume"].notna()
        & (out["Volume"] >= 0)
    )
    out = out.loc[valid_mask]
    if out.empty:
        raise ValueError(f"{ticker}: no valid positive OHLCV bars after normalization.")
    return out


def fetch_yfinance_ohlcv(
    ticker: str,
    end_date: date | None = None,
    *,
    lookback_calendar_days: int = 650,
) -> pd.DataFrame:
    """Fetch daily `.OL` OHLCV bars via standalone yfinance (no OpenBB v5 overhead)."""
    import yfinance as yf

    end = end_date or date.today()
    start = end - timedelta(days=lookback_calendar_days)
    symbol = to_yahoo_symbol(ticker)
    raw = yf.Ticker(symbol).history(
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),
        interval="1d",
        auto_adjust=True,
    )
    return normalize_ohlcv_df(raw, ticker)


class NewsCategory(BaseModel):
    id: int | None = None
    category_no: str = ""
    category_en: str = ""


class NewsAnnouncement(BaseModel):
    message_id: str
    news_id: int | None = None
    ticker: str
    issuer_name: str = ""
    title: str
    published_at: str
    categories: list[NewsCategory] = Field(default_factory=list)
    markets: list[str] = Field(default_factory=list)
    url: str
    num_attachments: int = 0
    oam_mandatory: bool = False
    info_required: bool = False
    body: str | None = None
    source: Literal[
        "newsweb_json",
        "rss_fallback",
        "rss_feed",
        "sec_edgar",
        "finnhub",
        "alpha_vantage",
        "marketaux",
    ] = "newsweb_json"


class TickerSnapshotMeta(BaseModel):
    ticker: str
    relpath: str
    bars: int
    first_date: str
    last_date: str
    sha256: str


class IngestManifest(BaseModel):
    run_id: str
    ingested_at: str
    tickers_requested: list[str]
    tickers_ingested: dict[str, TickerSnapshotMeta]
    tickers_failed: dict[str, str]
    news_relpath: str
    news_count: int
    news_sha256: str
    snapshot_sha256: str


def discover_newsweb_api_url(
    client: httpx.Client,
    urls_json_url: str = NEWSWEB_URLS_JSON,
) -> str:
    try:
        resp = client.get(urls_json_url)
        resp.raise_for_status()
        api_large = (resp.json() or {}).get("api_large")
        if isinstance(api_large, str) and api_large.strip().startswith("http"):
            return api_large.strip().rstrip("/")
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("NewsWeb urls.json discovery failed (%s); using default %s", exc, DEFAULT_NEWSWEB_API_URL)
    return DEFAULT_NEWSWEB_API_URL


def parse_newsweb_list_payload(
    payload: dict[str, Any],
    fallback_ticker: str = "",
) -> list[NewsAnnouncement]:
    data = payload.get("data") or {}
    messages = data.get("messages") or []
    items: list[NewsAnnouncement] = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if bool(msg.get("test", False)):
            continue
        msg_id = msg.get("messageId") if msg.get("messageId") is not None else msg.get("id")
        if msg_id is None:
            continue
        msg_id_str = str(msg_id)
        ticker = canonical_ticker(str(msg.get("issuerSign") or fallback_ticker))
        raw_cats = msg.get("category") or []
        categories = [
            NewsCategory(
                id=c.get("id"),
                category_no=str(c.get("category_no") or ""),
                category_en=str(c.get("category_en") or ""),
            )
            for c in raw_cats
            if isinstance(c, dict)
        ]
        news_id_raw = msg.get("newsId")
        items.append(
            NewsAnnouncement(
                message_id=msg_id_str,
                news_id=int(news_id_raw) if news_id_raw is not None else None,
                ticker=ticker,
                issuer_name=str(msg.get("issuerName") or ""),
                title=str(msg.get("title") or "").strip(),
                published_at=str(msg.get("publishedTime") or ""),
                categories=categories,
                markets=[str(m) for m in (msg.get("markets") or [])],
                url=f"https://newsweb.oslobors.no/message/{msg_id_str}",
                num_attachments=int(msg.get("numbAttachments") or 0),
                oam_mandatory=bool(msg.get("oamMandatory", False)),
                info_required=bool(msg.get("infoRequired", False)),
                source="newsweb_json",
            )
        )

    items.sort(key=lambda a: (a.published_at, a.ticker, a.message_id), reverse=True)
    return items


def parse_rss_fallback(xml_text: str, ticker: str = "") -> list[NewsAnnouncement]:
    parsed = feedparser.parse(xml_text)
    canon = canonical_ticker(ticker)
    items: list[NewsAnnouncement] = []

    for entry in parsed.entries:
        title = str(entry.get("title") or "").strip()
        link = str(entry.get("link") or "").strip()
        published_parsed = entry.get("published_parsed") or entry.get("updated_parsed")
        if published_parsed is not None:
            published_at = (
                datetime(*published_parsed[:6], tzinfo=UTC)
                .isoformat()
                .replace("+00:00", "Z")
            )
        else:
            published_at = str(entry.get("published") or entry.get("updated") or "")

        raw_id = str(entry.get("id") or entry.get("guid") or "").strip()
        if not raw_id:
            raw_id = sha256_bytes(f"{canon}:{link}:{title}:{published_at}".encode())[:16]

        summary = entry.get("summary") or entry.get("description")
        body = str(summary).strip() if summary else None

        items.append(
            NewsAnnouncement(
                message_id=raw_id,
                ticker=canon,
                title=title,
                published_at=published_at,
                url=link,
                body=body,
                source="rss_fallback",
            )
        )

    items.sort(key=lambda a: (a.published_at, a.ticker, a.message_id), reverse=True)
    return items


def fetch_newsweb_message_body(
    message_id: int | str,
    *,
    client: httpx.Client | None = None,
    api_base: str = DEFAULT_NEWSWEB_API_URL,
    timeout: float = 10.0,
) -> str | None:
    owns_client = client is None
    http = client or httpx.Client(
        timeout=timeout,
        headers={"User-Agent": "NordClaw/0.4", "Accept": "application/json"},
    )
    try:
        url = f"{api_base.rstrip('/')}/v1/newsreader/message"
        resp = http.get(url, params={"messageId": str(message_id)})
        resp.raise_for_status()
        body = ((resp.json() or {}).get("data") or {}).get("message", {}).get("body")
        return str(body) if body is not None else None
    finally:
        if owns_client:
            http.close()


_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_EARNINGS_KEYWORDS = (
    "financial calendar",
    "quarterly",
    "q1",
    "q2",
    "q3",
    "q4",
    "half yearly",
    "annual report",
)


def hydrate_newsweb_bodies(
    announcements: Sequence[NewsAnnouncement],
    tickers: Collection[str],
    *,
    client: httpx.Client | None = None,
    api_base: str = DEFAULT_NEWSWEB_API_URL,
    max_per_ticker: int = 5,
    timeout: float = 10.0,
) -> list[NewsAnnouncement]:
    """Fetch full disclosure bodies for recent NewsWeb JSON items on selected tickers."""
    wanted = {canonical_ticker(t) for t in tickers if str(t).strip()}
    if not wanted or not announcements:
        return list(announcements)

    owns_client = client is None
    http = client or httpx.Client(
        timeout=timeout,
        headers={"User-Agent": "NordClaw/0.4", "Accept": "application/json"},
    )
    fetched_counts: dict[str, int] = {}
    hydrated: list[NewsAnnouncement] = []
    try:
        for ann in announcements:
            canon = canonical_ticker(ann.ticker)
            if (
                canon in wanted
                and ann.body is None
                and ann.source == "newsweb_json"
                and fetched_counts.get(canon, 0) < max_per_ticker
            ):
                fetched_counts[canon] = fetched_counts.get(canon, 0) + 1
                try:
                    body = fetch_newsweb_message_body(
                        ann.message_id,
                        client=http,
                        api_base=api_base,
                        timeout=timeout,
                    )
                    if body:
                        hydrated.append(ann.model_copy(update={"body": body}))
                        continue
                except Exception as exc:  # noqa: BLE001 - degrade gracefully per filing
                    logger.debug(
                        "Failed to hydrate NewsWeb body for %s/%s: %s",
                        canon,
                        ann.message_id,
                        exc,
                    )
            hydrated.append(ann)
    finally:
        if owns_client:
            http.close()
    return hydrated


def detect_earnings_blackout_tickers(
    tickers: Sequence[str],
    announcements: Sequence[NewsAnnouncement],
    target_date: date,
    *,
    lookahead_days: int = 2,
    check_yfinance_calendar: bool = False,
) -> set[str]:
    """Identify tickers with scheduled earnings/results within the blackout window."""
    wanted = {canonical_ticker(t) for t in tickers if str(t).strip()}
    window_end = target_date + timedelta(days=lookahead_days + 2)
    flagged: set[str] = set()

    for ann in announcements:
        canon = canonical_ticker(ann.ticker)
        if canon not in wanted:
            continue
        haystack = " ".join(
            [
                ann.title,
                *(c.category_en for c in ann.categories),
                *(c.category_no for c in ann.categories),
            ]
        ).lower()
        if not any(kw in haystack for kw in _EARNINGS_KEYWORDS):
            continue
        text_to_scan = f"{ann.title} {ann.body or ''}"
        for match in _ISO_DATE_RE.findall(text_to_scan):
            try:
                parsed_dt = date.fromisoformat(match)
            except ValueError:
                continue
            if target_date <= parsed_dt <= window_end:
                flagged.add(canon)
                break

    if check_yfinance_calendar:
        try:
            import yfinance as yf
        except Exception as exc:  # noqa: BLE001 - optional live calendar lookup
            logger.debug("yfinance unavailable for earnings calendar check: %s", exc)
            return flagged

        for canon in sorted(wanted - flagged):
            try:
                cal = yf.Ticker(to_yahoo_symbol(canon)).calendar
                if not isinstance(cal, Mapping):
                    continue
                raw_dates = cal.get("Earnings Date")
                if raw_dates is None:
                    continue
                items = raw_dates if isinstance(raw_dates, (list, tuple)) else [raw_dates]
                for item in items:
                    if hasattr(item, "date") and callable(item.date):
                        ed = item.date()
                    elif isinstance(item, date):
                        ed = item
                    else:
                        ed = date.fromisoformat(str(item)[:10])
                    if target_date <= ed <= window_end:
                        flagged.add(canon)
                        break
            except Exception as exc:  # noqa: BLE001 - best-effort calendar lookup
                logger.debug("Earnings calendar lookup failed for %s: %s", canon, exc)

    return flagged


def _resolve_rss_url(
    rss_fallback_urls: Mapping[str, str] | str | None,
    ticker: str,
) -> str | None:
    if rss_fallback_urls is None:
        return None
    if isinstance(rss_fallback_urls, str):
        return rss_fallback_urls.strip() or None
    for key, val in rss_fallback_urls.items():
        if canonical_ticker(key) == ticker and val:
            return val.strip()
    return None


def fetch_newsweb_announcements(
    tickers: Sequence[str],
    *,
    from_date: date,
    to_date: date,
    client: httpx.Client | None = None,
    api_base: str | None = None,
    timeout: float = 10.0,
    rate_limit_sec: float = 0.25,
    max_retries: int = 2,
    rss_fallback_urls: Mapping[str, str] | str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[NewsAnnouncement]:
    owns_client = client is None
    http = client or httpx.Client(
        timeout=timeout,
        headers={"User-Agent": "NordClaw/0.4", "Accept": "application/json"},
    )
    try:
        base_url = (
            api_base.rstrip("/")
            if api_base is not None
            else discover_newsweb_api_url(http)
        )
        list_url = f"{base_url}/v1/newsreader/list"
        deduped: dict[tuple[str, str], NewsAnnouncement] = {}

        for idx, raw_ticker in enumerate(tickers):
            ticker = canonical_ticker(raw_ticker)
            if idx > 0 and rate_limit_sec > 0:
                sleep_fn(rate_limit_sec)

            params = {
                "issuer": ticker,
                "fromDate": from_date.isoformat(),
                "toDate": to_date.isoformat(),
            }
            announcements: list[NewsAnnouncement] | None = None
            last_exc: Exception | None = None

            for attempt in range(max_retries + 1):
                try:
                    resp = http.get(list_url, params=params)
                    if resp.status_code in RETRYABLE_STATUS_CODES:
                        last_exc = httpx.HTTPStatusError(
                            f"Retryable HTTP {resp.status_code}",
                            request=resp.request,
                            response=resp,
                        )
                        if attempt < max_retries:
                            sleep_fn(min(2.0, rate_limit_sec * (attempt + 1) or 0.1))
                            continue
                        break
                    resp.raise_for_status()
                    announcements = parse_newsweb_list_payload(resp.json(), fallback_ticker=ticker)
                    break
                except (httpx.TransportError, ValueError) as exc:
                    last_exc = exc
                    if attempt < max_retries:
                        sleep_fn(min(2.0, rate_limit_sec * (attempt + 1) or 0.1))
                        continue
                    break
                except httpx.HTTPStatusError as exc:
                    last_exc = exc
                    break

            if announcements is None:
                rss_url = _resolve_rss_url(rss_fallback_urls, ticker)
                if rss_url:
                    try:
                        rss_resp = http.get(rss_url)
                        rss_resp.raise_for_status()
                        announcements = parse_rss_fallback(rss_resp.text, ticker=ticker)
                    except httpx.HTTPError as rss_exc:
                        logger.warning(
                            "RSS fallback failed for %s (%s): %s", ticker, rss_url, rss_exc
                        )
                        announcements = []
                else:
                    logger.warning(
                        "NewsWeb JSON fetch failed for %s after retries: %s", ticker, last_exc
                    )
                    announcements = []

            for ann in announcements:
                deduped[(ann.ticker, ann.message_id)] = ann

        results = list(deduped.values())
        results.sort(key=lambda a: (a.published_at, a.ticker, a.message_id), reverse=True)
        return results
    finally:
        if owns_client:
            http.close()


def ingest_daily_snapshot(
    tickers: Sequence[str],
    *,
    workspace_dir: Path,
    run_date: date | str | None = None,
    lookback_calendar_days: int = 650,
    news_lookback_days: int = 14,
    ohlcv_fetcher: OhlcvFetcher | None = None,
    http_client: httpx.Client | None = None,
    newsweb_api_base: str | None = DEFAULT_NEWSWEB_API_URL,
    rss_fallback_urls: Mapping[str, str] | str | None = None,
    news_source_registry: Any = None,
    exchange_registry: Any = None,
    rate_limit_sec: float = 0.25,
    overwrite: bool = False,
) -> IngestManifest:
    """Fetch OHLCV + NewsWeb announcements and atomically persist an immutable run snapshot."""
    if isinstance(run_date, str):
        run_id = run_date
        target_date = date.fromisoformat(run_date)
    else:
        target_date = run_date or date.today()
        run_id = target_date.isoformat()

    run_dir = workspace_dir / "runs" / run_id
    manifest_path = run_dir / "01_ingest_manifest.json"
    if manifest_path.exists() and not overwrite:
        raise FileExistsError(f"Immutable snapshot already exists for run_id={run_id}")

    canon_tickers: list[str] = []
    yahoo_map: dict[str, str] = {}
    raw_source_map: dict[str, str] = {}
    for raw_t in tickers:
        if not str(raw_t).strip():
            continue
        if exchange_registry is not None:
            _ex, canon, yahoo = exchange_registry.resolve_ticker(raw_t)
        else:
            canon = canonical_ticker(raw_t)
            yahoo = to_yahoo_symbol(raw_t)
        if canon not in yahoo_map:
            canon_tickers.append(canon)
            yahoo_map[canon] = yahoo
            raw_source_map[canon] = raw_t
    canon_tickers.sort()
    fetcher: OhlcvFetcher = ohlcv_fetcher or (
        lambda t, d: fetch_yfinance_ohlcv(
            yahoo_map.get(t, t),
            end_date=d,
            lookback_calendar_days=lookback_calendar_days,
        )
    )

    tickers_ingested: dict[str, TickerSnapshotMeta] = {}
    tickers_failed: dict[str, str] = {}

    for ticker in canon_tickers:
        try:
            raw_df = fetcher(ticker, target_date)
            norm_df = normalize_ohlcv_df(raw_df, ticker)
            relpath = f"ohlcv/{ticker}.parquet"
            file_sha = atomic_write_parquet(run_dir / relpath, norm_df)
            tickers_ingested[ticker] = TickerSnapshotMeta(
                ticker=ticker,
                relpath=relpath,
                bars=len(norm_df),
                first_date=norm_df.index[0].strftime("%Y-%m-%d"),
                last_date=norm_df.index[-1].strftime("%Y-%m-%d"),
                sha256=file_sha,
            )
        except Exception as exc:  # noqa: BLE001 - isolate per-ticker fetcher failures
            logger.warning("OHLCV ingestion failed for %s: %s", ticker, exc)
            tickers_failed[ticker] = f"{type(exc).__name__}: {exc}"

    from_date = target_date - timedelta(days=news_lookback_days)
    if news_source_registry is not None:
        announcements = news_source_registry.fetch_for_tickers(
            [raw_source_map.get(t, t) for t in canon_tickers],
            from_date=from_date,
            to_date=target_date,
            exchanges=exchange_registry,
            http_client=http_client,
            rate_limit_sec=rate_limit_sec,
        )
    else:
        announcements = fetch_newsweb_announcements(
            canon_tickers,
            from_date=from_date,
            to_date=target_date,
            client=http_client,
            api_base=newsweb_api_base,
            rate_limit_sec=rate_limit_sec,
            rss_fallback_urls=rss_fallback_urls,
        )

    news_relpath = "01_newsweb.json"
    news_payload = {
        "run_id": run_id,
        "from_date": from_date.isoformat(),
        "to_date": target_date.isoformat(),
        "count": len(announcements),
        "announcements": [a.model_dump() for a in announcements],
    }
    news_sha256 = atomic_write_json(run_dir / news_relpath, news_payload)

    snapshot_sha256 = compute_provenance_hash(
        {
            "run_id": run_id,
            "ohlcv": {t: m.sha256 for t, m in sorted(tickers_ingested.items())},
            "news_sha256": news_sha256,
        }
    )

    manifest = IngestManifest(
        run_id=run_id,
        ingested_at=datetime.now(UTC).isoformat(),
        tickers_requested=canon_tickers,
        tickers_ingested=tickers_ingested,
        tickers_failed=tickers_failed,
        news_relpath=news_relpath,
        news_count=len(announcements),
        news_sha256=news_sha256,
        snapshot_sha256=snapshot_sha256,
    )
    atomic_write_json(manifest_path, manifest.model_dump())
    return manifest
