# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

SignalFlow is an automated RSS news aggregation system. It collects news from 13+ RSS feeds daily (Finance, Technology, Politics categories), clusters similar articles locally, and emails a structured Markdown "evidence pack" every Sunday evening (Taipei time).

**AI backend:** none. The pipeline calls zero LLM APIs — classification uses a local Hugging Face zero-shot classifier, clustering uses local sentence-transformer embeddings, and topic tracking is local keyword/semantic matching. The evidence pack is meant to be fed into a downstream Claude conversation for cross-checking, not to be a pre-written human-readable summary.

## Setup

```bash
pip install -r requirements.txt
```

Credentials are loaded from environment variables (configured in `config.py` via `os.environ`):
- `EMAIL_SENDER`, `EMAIL_PASSWORD` (Gmail App Password), `EMAIL_RECEIVERS` (comma-separated) — required
- `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY` — retained in config.py but not required by current pipelines

## Running the Pipelines

```bash
# Daily: fetch RSS feeds and store articles
python pipeline_a_transformer.py

# Weekly: generate evidence pack Markdown and email as attachment
python pipeline_b.py

# Utilities
python evaluate_threshold.py        # tune Transformer classification threshold
python diagnose_fulltext.py         # diagnose full-text scraping coverage
python test_scraper.py              # test scraper on sample URLs
python test_track_topics.py         # test topic signal tracking
python test_relevance.py            # offline tests for digest arrangement rules (no model, no network)
```

## Architecture

**Two-stage pipeline:**

**Pipeline A** (daily ingestion, `pipeline_a_transformer.py`):
RSS feeds → feedparser (title blocklist) → MD5 deduplication (URLs already in DB are skipped before classification) → Transformer zero-shot classifier (`cross-encoder/nli-MiniLM2-L6-H768`) → SQLite → full-text scraping (trafilatura / newspaper3k fallback). Articles whose top score is below `config.CLASSIFIER_THRESHOLD` (0.4) are not dropped: they are stored with category `config.UNCLASSIFIED_CATEGORY` ("未分類") and skip full-text scraping — unless the title + summary hits `config.WATCH_TERMS` (`relevance.watch_hits()`), in which case full text is still fetched. Cross-domain news (e.g. a Senate hearing on Nvidia) splits the 3-class softmax and lands in 未分類, so the classifier score alone isn't a relevance signal. The run ends by printing fetched / blocklisted / already-in-DB / new classified / new 未分類 counts.

**Pipeline B** (weekly output):
SQLite (last 7 days) → AgglomerativeClustering (`all-MiniLM-L6-v2`, `distance_threshold=0.40`, `metric="cosine"`, `linkage="average"`) → topic signal tracking (local keyword/semantic matching, `TOPIC_SIMILARITY_THRESHOLD=0.4`) → structured Markdown evidence pack (`digests/YYYY-MM-DD.md`) → emailed as attachment via Gmail SMTP. No LLM calls or summarization — raw data only, for downstream Claude cross-validation. After clustering, `arrange_events()` (pure rules, no model) splits events into sections:
- **跨領域事件** (first section, full format): 未分類 clusters that hit `WATCH_TERMS` or have ≥ `CROSS_DOMAIN_MIN_SIZE` articles from ≥ `CROSS_DOMAIN_MIN_SOURCES` sources.
- **Category sections** (財經/科技/政治): ordered by `cluster_size` + watch bonus (`WATCH_BONUS_HOLDING` = 3 if any `WATCH_HOLDINGS` hit, `WATCH_BONUS_MACRO` = 1 if any `WATCH_MACRO` hit). Each event shows its 關注詞.
- **購物／評測** (compact, near the end): clusters where ≥ half the titles match `relevance.is_junk()` (Black Friday/Cyber Monday lists, discounts, product reviews, priced consumer products; business words like billion/merger/inflation exempt it; clusters hitting a holding are never junk).
- **舊聞** (compact): clusters whose newest date (URL date or RSS date, earlier of the two per article) is more than `STALE_GRACE_DAYS` before the window start.
- **未分類** (compact, very end): the remaining 未分類 clusters.
Topic signals use the representatives of category + 跨領域 events, shown as hits per 1000 events; last week's denominator comes from `weekly_digests` (`get_digest_totals()`), and a week whose article total is below `MIN_WEEKLY_ARTICLES` is marked 基期不足 instead of compared. `MIN_WEEKLY_ARTICLES` still checks the raw classified article count. Non-dry runs also write `digests/latest.json` (date, file, URLs, period) so downstream readers don't guess the filename.

**Key files:**
- `config.py` — central config: credentials, feed URLs, `DB_PATH`, `TOP_N`, `WATCH_HOLDINGS` / `WATCH_MACRO` (regex lists per holding / macro topic — edit when holdings change), `TRACKED_TOPICS`
- `relevance.py` — `watch_hits()` (WATCH_TERMS regex match) and `is_junk()` (shopping/review title rules), plus event-level helpers used by `pipeline_b.py`
- `database.py` — SQLite abstraction; deduplication uses MD5 hash of URL stored in `hash` column
- `classifier.py` — Hugging Face zero-shot classifier (`cross-encoder/nli-MiniLM2-L6-H768`); uses English category labels for multilingual model compatibility
- `clusterer.py` — AgglomerativeClustering on sentence embeddings (`all-MiniLM-L6-v2`) to group related articles
- `scraper.py` — full-text extraction via trafilatura with newspaper3k fallback
- `pipeline_a_transformer.py` — daily RSS fetch → classification (low scores stored as 未分類) → full-text scraping for classified articles
- `pipeline_b.py` — cluster → build Markdown evidence pack → save to `digests/` → email as attachment via SMTP
- `diagnose_fulltext.py` — diagnostic tool for full-text scraping coverage
- `test_scraper.py` — scraper unit tests
- `test_track_topics.py` — topic signal tracking tests
- `evaluate_threshold.py` — shows per-article scores and retention rates to tune `config.CLASSIFIER_THRESHOLD`

## CI/CD (GitHub Actions)

- Both workflows install with `pip install -r requirements.txt`; every package there is pinned to the versions that last installed successfully on Actions. Never list bare package names in a workflow again (unpinned installs caused the 2026-11-24 outage).
- `.github/workflows/daily_collect.yml` — cron at UTC 21:41 and 09:41 (GitHub delays scheduled runs 5–24 hours; the job itself takes 2–5 minutes, so the delay is queueing). A guard step skips the run if `git log` shows a `每日新聞更新` commit to `data/news.db` within the last 16 hours (only visible when it is HEAD, since checkout is shallow); `workflow_dispatch` always runs. It runs `pipeline_a_transformer.py`, then `python ci_notify.py check-daily` (emails `EMAIL_RECEIVERS` with a `⚠️ SignalFlow ...` subject if fewer than 40 articles were added in the last 3 hours), then auto-commits updated `data/news.db` to main. The install step must include `lxml_html_clean`: newer lxml split `lxml.html.clean` out, and without it `newspaper3k` (imported by `scraper.py`) fails at import — that broke every daily run from 2026-11-24. On any failure, `python3 ci_notify.py failure ...` sends an alert email. Shares `concurrency: news-db` with the weekly workflow so only one job writes `news.db` at a time.
- `.github/workflows/weekly_digest.yml` — runs `pipeline_b.py`. Main trigger: `workflow_run` after `📥 每日新聞收集` succeeds; it only proceeds on a UTC Sunday when `digests/<UTC date>.md` doesn't exist yet, so the pack lands right after Sunday's daily collect (UTC ~02:00–06:00, Taipei Sunday morning/afternoon) instead of waiting for the cron. Backup: cron UTC Sunday 12:17 (= Taipei Sunday 20:17), skipped if today's file exists. `workflow_dispatch` always regenerates. The existence check runs before installing torch, so the daily no-op costs seconds. The digest filename (`digests/YYYY-MM-DD.md`) is the runner's UTC date at execution time. Fails (and emails an alert) when `digest_warnings.txt` exists, e.g. fewer than `MIN_WEEKLY_ARTICLES` articles.

Secrets required in GitHub repo: `EMAIL_SENDER`, `EMAIL_PASSWORD`, `EMAIL_RECEIVERS`, `GEMINI_API_KEY` (in workflow env; not currently required by pipelines).

## Database Schema

```sql
CREATE TABLE articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hash TEXT UNIQUE,       -- MD5(URL) for deduplication
    category TEXT NOT NULL, -- 財經 / 科技 / 政治 / 未分類
    title TEXT NOT NULL,
    summary TEXT,
    url TEXT NOT NULL,
    source TEXT,
    published TEXT,
    full_text TEXT,         -- scraped full article body
    created_at TEXT DEFAULT (datetime('now'))
)

CREATE TABLE weekly_digests (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date   TEXT NOT NULL,
    category   TEXT NOT NULL,
    trend      TEXT,
    articles   TEXT,
    created_at TEXT DEFAULT (datetime('now'))
)

CREATE TABLE topic_signals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date   TEXT NOT NULL,
    topic      TEXT NOT NULL,
    hit_count  INTEGER DEFAULT 0,
    hit_urls   TEXT,
    created_at TEXT DEFAULT (datetime('now'))
)
```

The database file `data/news.db` is committed to the repository and updated daily by GitHub Actions.
