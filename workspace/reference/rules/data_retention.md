# Data Storage & Retention Rules

NordClaw stores all collected exchange data, official filings, news articles, and manual research notes in a lightweight **SQLite FTS5 Market Knowledge Archive** (`data/gateway/market_knowledge.sqlite`) so LLM agents can search and analyze historical context without external vector-database dependencies.

> **Future Roadmap:** An optional hybrid/vector RAG layer (OpenAI-compatible `/v1/embeddings` reranking over `knowledge_docs`) is planned for a future release without changing this storage schema.

## Retention Windows (configured in `config/news_sources.yaml`)
| Data Class | Default Retention | Scope / Notes |
|---|---|---|
| **Financial news articles** (`finnhub`, `alpha_vantage`, `marketaux`, RSS) | `90 days` | Fast-decaying news; automatically pruned during EOD scan. |
| **Official exchange filings** (`newsweb_json`, `sec_edgar`) | `365 days` | Covers a full 4-quarter earnings & corporate-action cycle. |
| **Daily market indicator snapshots** (`market_snapshots`) | `365 days` | Compact daily Close, SMA50, SMA200, ATR14, 6m momentum, and turnover. |
| **Duplicate daily Parquet caches** (`workspace/runs/YYYY-MM-DD/ohlcv/`) | `30 days` | Old per-run OHLCV copies pruned while newest run is always kept. |
| **Old run artifact folders** (`workspace/runs/YYYY-MM-DD/`) | `180 days` | Charts, manifests, and staged order artifacts kept for 6 months. |
| **Per-ticker document cap** | `500 docs` | Caps automated articles/filings per ticker; keeps newest first. |
| **Manual research notes** (`workspace/reference/research/{TICKER}/`) | **Never auto-pruned** | Human-owned excerpts/notes; always indexed and preserved. |
| **Honest Outcome Ledger & Proxy Audit Log** (`outcome_ledger.sqlite`, `audit.jsonl`) | **Never auto-pruned** | Append-only audit & performance integrity invariant. |

## Prompt-Injection Boundary
All archived filings, news, and market summaries retrieved from `market_knowledge.sqlite` for Chat or Market Scout MUST be wrapped inside `<UNTRUSTED_MARKET_KNOWLEDGE>` / `<UNTRUSTED_NEWS_DATA>` delimiters with explicit ISO-8601 timestamps.
