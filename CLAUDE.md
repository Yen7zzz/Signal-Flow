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
```

## Architecture

**Two-stage pipeline:**

**Pipeline A** (daily ingestion, `pipeline_a_transformer.py`):
RSS feeds → feedparser (title blocklist) → MD5 deduplication (URLs already in DB are skipped before classification) → Transformer zero-shot classifier (`cross-encoder/nli-MiniLM2-L6-H768`) → SQLite → full-text scraping (trafilatura / newspaper3k fallback). Articles whose top score is below `config.CLASSIFIER_THRESHOLD` (0.4) are not dropped: they are stored with category `config.UNCLASSIFIED_CATEGORY` ("未分類") and skip full-text scraping. The run ends by printing fetched / blocklisted / already-in-DB / new classified / new 未分類 counts.

**Pipeline B** (weekly output):
SQLite (last 7 days) → AgglomerativeClustering (`all-MiniLM-L6-v2`, `distance_threshold=0.40`, `metric="cosine"`, `linkage="average"`) → topic signal tracking (local keyword/semantic matching, `TOPIC_SIMILARITY_THRESHOLD=0.4`) → structured Markdown evidence pack (`digests/YYYY-MM-DD.md`) → emailed as attachment via Gmail SMTP. No LLM calls, no summarization, ranking, or judgment — raw data only, for downstream Claude cross-validation. 未分類 articles are clustered separately and rendered in a compact section (title, source + tier, link, related titles) at the very end, after topic signals; they are excluded from topic signals, the article/event counts, full-text coverage, and the `MIN_WEEKLY_ARTICLES` check.

**Key files:**
- `config.py` — central config: credentials, feed URLs, `DB_PATH`, `TOP_N`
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

- `.github/workflows/daily_collect.yml` — runs `pipeline_a_transformer.py` at UTC 22:00 daily (GitHub usually starts it 4–8 hours late), then `python ci_notify.py check-daily` (emails `EMAIL_RECEIVERS` with a `⚠️ SignalFlow ...` subject if fewer than 40 articles were added in the last 3 hours), then auto-commits updated `data/news.db` to main. The install step must include `lxml_html_clean`: newer lxml split `lxml.html.clean` out, and without it `newspaper3k` (imported by `scraper.py`) fails at import — that broke every daily run from 2026-11-24. On any failure, `python3 ci_notify.py failure ...` sends an alert email. Shares `concurrency: news-db` with the weekly workflow so only one job writes `news.db` at a time.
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
