# ============================================================
# pipeline_b.py — 每週執行：撈新聞 → 全量聚類 → 產出 Evidence Pack → 寄附件
#
# 不做 LLM 摘要／排名／判斷。只搬運與標註 DB 原始資料，
# 產出結構化 Markdown（digests/YYYY-MM-DD.md）給下游 LLM 交叉驗證。
# 訊號追蹤（track_topics）是本機關鍵字/語意比對，非 LLM 判斷，保留。
# ============================================================

import re
import sys
import smtplib
import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta
from collections import defaultdict

import json

import config
from clusterer import NewsClusterer
from database import (
    init_db, get_recent_articles, save_weekly_digest,
    save_topic_signal, get_last_topic_signal, get_digest_totals,
)
from relevance import event_watch_hits, event_watch_score, event_is_junk, event_articles

import os
os.makedirs("logs", exist_ok=True)

logging.basicConfig(
    filename="logs/pipeline_b.log",
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)

FULLTEXT_MIN_LEN = 200   # full_text 超過此長度才視為「已抓取」
WARNINGS_FILE = "digest_warnings.txt"   # 有軟警告時寫入，供 workflow 最後一步判定失敗
LATEST_JSON = os.path.join("digests", "latest.json")   # 下游固定讀這個檔，就知道最新一期是哪個檔名

# 這幾個區塊不算正文事件：訊號追蹤的分母、weekly_digests 的事件數都不含它們
CROSS_DOMAIN_SECTION = "跨領域事件"
JUNK_SECTION = "購物／評測"
STALE_SECTION = "舊聞"
TOPIC_RATE_UP = 1.25     # 本週比率 ≥ 上週 × 1.25 才標 ↑
TOPIC_RATE_DOWN = 0.8    # 本週比率 ≤ 上週 × 0.8 才標 ↓


def get_source_tier(source: str) -> int:
    """依 config.SOURCE_TIERS 做小寫 substring 比對，找不到則回傳 SOURCE_TIER_DEFAULT"""
    s = (source or "").lower()
    for keyword, tier in config.SOURCE_TIERS.items():
        if keyword in s:
            return tier
    return config.SOURCE_TIER_DEFAULT


# 網址裡的日期：/2026/11/20/ 或 /2026-11-20/（多數新聞網站），以及 DIGITIMES 的 a20261120XX
_URL_DATE_RES = [
    # /2026/11/20/ 一定要以 / 結尾：Ars Technica 的 /2026/12/10-times-... 是「年/月/標題」，10 不是日期
    re.compile(r"/(20\d{2})/(\d{2})/(\d{2})(?:/|$)"),
    re.compile(r"/(20\d{2})-(\d{2})-(\d{2})(?:/|-|$)"),
    re.compile(r"/a(20\d{2})(\d{2})(\d{2})[A-Z]{2}\d+"),
]


def url_date(url: str) -> str:
    """從網址取出日期（YYYY-MM-DD）；沒有就回傳空字串"""
    for rx in _URL_DATE_RES:
        m = rx.search(url or "")
        if m:
            y, mo, d = m.groups()
            if 1 <= int(mo) <= 12 and 1 <= int(d) <= 31:
                return f"{y}-{mo}-{d}"
    return ""


def format_event_date(article: dict) -> str:
    """
    事件的「發布時間」欄位：RSS 發布日；退回收集日時標「（收集日）」；
    網址含日期且與發布日不同時，另外標出網址日期（RSS 日期常比原文晚 1–2 天，
    例如 DIGITIMES 11/20 的稿 RSS 寫 11/22）。
    """
    published = (article.get("published") or "").strip()
    shown = format_published_date(published, "")
    if shown == "未知":
        created = (article.get("created_at") or "").strip()
        shown = f"{created[:10]}（收集日）" if len(created) >= 10 else "未知"
    u = url_date(article.get("url", ""))
    if u and not shown.startswith(u):
        shown += f"（網址日期 {u}）"
    return shown


def format_published_date(published: str, created_at: str = "") -> str:
    """把 RSS published 字串轉成 YYYY-MM-DD；解析失敗 fallback 到 created_at；兩者都無則「未知」"""
    published = (published or "").strip()
    if published:
        try:
            return parsedate_to_datetime(published).strftime("%Y-%m-%d")
        except Exception:
            pass
        try:
            return datetime.fromisoformat(published.replace("Z", "+00:00")).strftime("%Y-%m-%d")
        except Exception:
            pass

    created_at = (created_at or "").strip()
    if len(created_at) >= 10:
        return created_at[:10]

    return "未知"


def dedup_sources(articles: list[dict]) -> str:
    """去重 source 並各自標註 tier，格式：Name (T1) / Name2 (T2)"""
    seen = []
    for a in articles:
        source = (a.get("source") or "").strip()
        if source and source not in seen:
            seen.append(source)
    if not seen:
        return "未知"
    return " / ".join(f"{s} (T{get_source_tier(s)})" for s in seen)


def event_newest_date(event: dict) -> str:
    """群內所有文章的「網址日期／RSS 發布日／收集日」中最新的一個（YYYY-MM-DD）"""
    newest = ""
    for a in event_articles(event):
        candidates = [url_date(a.get("url", "")),
                      format_published_date(a.get("published") or "", "")]
        candidates = [c for c in candidates if c and c != "未知"]
        if not candidates:
            created = (a.get("created_at") or "")[:10]
            candidates = [created] if created else []
        # 同一篇有兩個日期時取較早的（RSS 日期常比原文晚 1–4 天，網址日期才是原文日）
        if candidates:
            d = min(candidates)
            newest = max(newest, d)
    return newest


def split_stale(events: list[dict], start_date: str) -> tuple[list[dict], list[dict]]:
    """
    把「群內最新日期早於收錄起點超過 STALE_GRACE_DAYS 天」的事件分出來（舊聞）。
    日期全都判斷不出來的事件留在正文。
    """
    cutoff = (datetime.strptime(start_date, "%Y-%m-%d")
              - timedelta(days=config.STALE_GRACE_DAYS)).strftime("%Y-%m-%d")
    fresh, stale = [], []
    for e in events:
        newest = event_newest_date(e)
        (stale if newest and newest < cutoff else fresh).append(e)
    return fresh, stale


def split_junk(events: list[dict]) -> tuple[list[dict], list[dict]]:
    """把購物清單／折扣／產品評測的事件分出來（relevance.event_is_junk）"""
    keep, junk = [], []
    for e in events:
        (junk if event_is_junk(e) else keep).append(e)
    return keep, junk


def order_events(events: list[dict]) -> list[dict]:
    """
    正文排序：排序分數＝報導數＋關注詞加分（持股 +config.WATCH_BONUS_HOLDING、
    總經／產業詞 +config.WATCH_BONUS_MACRO），由高到低；同分時報導數多的在前。
    順便把命中的關注詞記在 event["watch_hits"]、分數記在 event["rank_score"]。
    """
    for e in events:
        e["watch_hits"] = event_watch_hits(e)
        e["rank_score"] = e["cluster_size"] + event_watch_score(e["watch_hits"])
    return sorted(events, key=lambda e: (-e["rank_score"], -e["cluster_size"]))


def split_unclassified(events: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    未分類的群裡，命中關注詞、或「報導數 ≥ CROSS_DOMAIN_MIN_SIZE 且來源 ≥ CROSS_DOMAIN_MIN_SOURCES」
    的移到正文「跨領域事件」區；其餘留在報告最後的未分類精簡區。
    跨領域新聞（例如同時牽涉政治、科技、財經的參院聽證）三個類別的分數會被平分，
    最高分低於門檻而進未分類，但這類新聞往往最重要。
    """
    promoted, remaining = [], []
    for e in events:
        sources = {(a.get("source") or "").strip() for a in event_articles(e)} - {""}
        big = (e["cluster_size"] >= config.CROSS_DOMAIN_MIN_SIZE
               and len(sources) >= config.CROSS_DOMAIN_MIN_SOURCES)
        (promoted if big or event_watch_hits(e) else remaining).append(e)
    return promoted, remaining


def render_event(lines: list[str], i: int, event: dict) -> None:
    """完整格式的一個事件（正文用）"""
    rep = event["representative"]
    related = event["related"]
    size = event["cluster_size"]
    all_in_cluster = [rep] + related

    full_text = rep.get("full_text") or ""
    fulltext_status = "✅ 已抓取" if len(full_text) > FULLTEXT_MIN_LEN else "⚠️ 僅 RSS 摘要"

    lines.append(f"### {i}. {rep.get('title', '(無標題)')}")
    lines.append(f"- **報導數**：{size}")
    if event.get("watch_hits"):
        lines.append(f"- **關注詞**：{'、'.join(event['watch_hits'])}")
    lines.append(f"- **來源**：{dedup_sources(all_in_cluster)}")
    lines.append(f"- **發布時間**：{format_event_date(rep)}")
    lines.append(f"- **全文**：{fulltext_status}")
    if len(full_text) <= FULLTEXT_MIN_LEN:
        # 代表文章只有 RSS 摘要，但同群其他報導有全文 → 指出那一篇，下游可以改讀它
        with_text = [r for r in related if len(r.get("full_text") or "") > FULLTEXT_MIN_LEN]
        if with_text:
            alt = with_text[0]
            lines.append(f"- **同群有全文**：{alt.get('title', '')} — {alt.get('url', '')}")
    lines.append(f"- **摘要**：{rep.get('summary') or ''}")
    lines.append(f"- **連結**：{rep.get('url', '')}")
    if size > 1:
        lines.append("- **同群報導**：")
        for r in related:
            lines.append(f"  - {r.get('title', '')} — {r.get('url', '')}")
    lines.append("")


def render_compact(lines: list[str], i: int, event: dict, with_date: bool = False) -> None:
    """精簡格式的一個事件（購物評測、舊聞、未分類用）"""
    rep = event["representative"]
    related = event["related"]
    lines.append(f"### {i}. {rep.get('title', '(無標題)')}")
    lines.append(f"- **來源**：{dedup_sources([rep] + related)}")
    if with_date:
        lines.append(f"- **發布時間**：{format_event_date(rep)}")
    lines.append(f"- **連結**：{rep.get('url', '')}")
    if related:
        lines.append("- **同群報導**：")
        for r in related:
            lines.append(f"  - {r.get('title', '')}")
    lines.append("")


def render_markdown(clustered_by_category: dict, stats: dict, topic_signals: dict | None = None,
                    warnings: list[str] | None = None,
                    unclassified_events: list[dict] | None = None,
                    cross_events: list[dict] | None = None,
                    junk_events: list[dict] | None = None,
                    stale_events: list[dict] | None = None) -> str:
    """
    產出 Evidence Pack Markdown。
    clustered_by_category: {category: events}，正文事件（已排序、已剔除購物評測與舊聞，不含未分類）
    stats: run_date, start_date, end_date, total_articles, total_events, fulltext_coverage,
           total_unclassified, unclassified_events, cross_articles, junk_articles, stale_articles
    topic_signals: {topic: {"current", "previous", "current_rate", "previous_rate", "trend"}}
    warnings: 本週資料警告（聚類失敗、文章數過少等），有才輸出警告區塊
    cross_events: 未分類中命中關注詞或多家媒體報導的群，放在正文最前面（完整格式）
    junk_events / stale_events / unclassified_events: 精簡格式，放在報告最後
    只搬運與標註，不改寫、不壓縮。
    """
    uncl = config.UNCLASSIFIED_CATEGORY
    cross_events = cross_events or []
    junk_events = junk_events or []
    stale_events = stale_events or []
    lines = []
    lines.append(f"# SignalFlow Evidence Pack — {stats['run_date']}")
    lines.append("")
    if warnings:
        for w in warnings:
            lines.append(f"> ⚠️ 本週資料警告：{w}")
        lines.append("")
    lines.append("> **資料性質**：未經 LLM 處理的原始新聞聚合。所有標題與摘要皆為媒體原文，未經改寫。")
    lines.append(f"> **收錄期間**：{stats['start_date']} ~ {stats['end_date']}")
    n_uncl = stats.get("total_unclassified", 0)
    extras = []
    if cross_events:
        extras.append(f"含{CROSS_DOMAIN_SECTION} {stats.get('cross_articles', 0)} 篇 → {len(cross_events)} 個事件")
    tail = []
    if junk_events:
        tail.append(f"{JUNK_SECTION} {stats.get('junk_articles', 0)} 篇")
    if stale_events:
        tail.append(f"{STALE_SECTION} {stats.get('stale_articles', 0)} 篇")
    if n_uncl:
        tail.append(f"{uncl} {n_uncl} 篇 → {stats.get('unclassified_events', 0)} 群")
    note = ""
    if extras:
        note += f"（{'；'.join(extras)}）"
    if tail:
        note += f"；另有{'、'.join(tail)}，列於報告最後"
    lines.append(f"> **正文文章數**：{stats['total_articles']}｜聚類後事件數：{stats['total_events']}{note}")
    lines.append(
        f"> **全文抓取覆蓋率**：{stats['fulltext_coverage']:.0%}"
        f"（正文；標記 ⚠️ 者僅有 RSS 摘要，內容可能不完整，建議搜尋原文）"
    )
    lines.append("> **來源分級**：T1=通訊社/即時財經（一手）　T2=主流報紙/廣電（採訪為主）　T3=專業媒體/評論/聚合（多為二手或分析）。此為報導性質分類，非品質評分。")
    lines.append(
        f"> **排序依據**：報導數＋關注詞加分（命中持股 +{config.WATCH_BONUS_HOLDING}、"
        f"命中總經／產業詞 +{config.WATCH_BONUS_MACRO}，見各事件「關注詞」欄），由高到低。**非重要性判斷**"
    )
    lines.append(
        f"> **分類說明**：由本機 zero-shot 分類器判定；最高分低於 {config.CLASSIFIER_THRESHOLD} 的文章歸入「{uncl}」。"
        f"{uncl}中命中關注詞、或 {config.CROSS_DOMAIN_MIN_SIZE} 篇以上且來自 {config.CROSS_DOMAIN_MIN_SOURCES} 個以上來源的群，"
        f"列在最前面的「{CROSS_DOMAIN_SECTION}」（多半是同時牽涉政治、科技、財經的新聞）；其餘列於報告最後（精簡格式、未抓全文）。"
    )
    lines.append(
        f"> **移到最後的區塊**：購物清單、折扣與產品評測（{JUNK_SECTION}）；"
        f"群內最新日期早於收錄起點 {config.STALE_GRACE_DAYS} 天以上的事件（{STALE_SECTION}，多半是收集中斷後補進來的舊文）"
    )
    lines.append("> 各分類內仍可能混入不相關主題，請自行判讀")
    lines.append("")

    if cross_events:
        n_cross = sum(e["cluster_size"] for e in cross_events)
        lines.append(f"## {CROSS_DOMAIN_SECTION}（{n_cross} 篇 → {len(cross_events)} 個事件）")
        lines.append("")
        lines.append(f"> 分類器無法歸入單一類別（{uncl}），但命中關注詞或有多家媒體報導")
        lines.append("")
        for i, event in enumerate(cross_events, 1):
            render_event(lines, i, event)

    for category, events in clustered_by_category.items():
        n_articles = sum(e["cluster_size"] for e in events)
        lines.append(f"## {category}（{n_articles} 篇 → {len(events)} 個事件）")
        lines.append("")
        for i, event in enumerate(events, 1):
            render_event(lines, i, event)

    if topic_signals:
        lines.append("## 📡 訊號追蹤（本機關鍵字比對，非 LLM 判斷）")
        lines.append("")
        lines.append("> 比率＝命中事件數 ÷ 當週正文事件數 × 1000（每千事件），兩週文章數不同時仍可比較。"
                     f"上週正文文章數低於 {config.MIN_WEEKLY_ARTICLES} 篇（收集中斷）時標「基期不足」，不比較")
        lines.append("")
        lines.append("| 主題 | 本週命中 | 本週每千事件 | 上週命中 | 上週每千事件 | 變化 |")
        lines.append("|---|---|---|---|---|---|")
        for topic, sig in topic_signals.items():
            prev = sig["previous"] if sig["previous"] is not None else "—"
            prev_rate = f"{sig['previous_rate']:.0f}" if sig.get("previous_rate") is not None else "—"
            lines.append(f"| {topic} | {sig['current']} | {sig['current_rate']:.0f} | {prev} | {prev_rate} | {sig['trend']} |")
        lines.append("")

    if junk_events:
        lines.append(f"## {JUNK_SECTION}（{stats.get('junk_articles', 0)} 篇 → {len(junk_events)} 群，精簡格式）")
        lines.append("")
        lines.append("> 標題規則判定為購物清單、折扣或產品評測（relevance.is_junk），不列摘要")
        lines.append("")
        for i, event in enumerate(junk_events, 1):
            render_compact(lines, i, event)

    if stale_events:
        lines.append(f"## {STALE_SECTION}（{stats.get('stale_articles', 0)} 篇 → {len(stale_events)} 群，精簡格式）")
        lines.append("")
        lines.append(f"> 群內最新日期早於收錄起點 {stats['start_date']} 超過 {config.STALE_GRACE_DAYS} 天，"
                     "多半是 RSS 裡留著的舊文，在收集恢復時一次收進來")
        lines.append("")
        for i, event in enumerate(stale_events, 1):
            render_compact(lines, i, event, with_date=True)

    if unclassified_events:
        lines.append(f"## {uncl}（{n_uncl} 篇 → {len(unclassified_events)} 群，精簡格式）")
        lines.append("")
        lines.append(f"> 分類器最高分低於 {config.CLASSIFIER_THRESHOLD}，且沒有命中關注詞、也不是多家媒體報導的大群；未抓全文，不列摘要")
        lines.append("")
        for i, event in enumerate(unclassified_events, 1):
            render_compact(lines, i, event)

    return "\n".join(lines)


def save_latest_json(run_date: str, start_date: str, path: str) -> str:
    """
    寫 digests/latest.json，告訴下游最新一期的檔名，下游不用再猜日期。
    （SignalFlow 用 UTC 週日、Signal-Source 用台灣週一當檔名，猜錯就讀不到）
    """
    info = {
        "repo": "Yen7zzz/Signal-Flow",
        "date": run_date,
        "file": path.replace(os.sep, "/"),
        "url": f"{config.GITHUB_DIGEST_BASE_URL}{run_date}.md",
        "raw_url": f"https://raw.githubusercontent.com/Yen7zzz/Signal-Flow/main/digests/{run_date}.md",
        "period_start": start_date,
        "period_end": run_date,
        "generated_at_utc": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
    }
    os.makedirs("digests", exist_ok=True)
    with open(LATEST_JSON, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return LATEST_JSON


def save_digest_file(markdown: str, run_date: str) -> str:
    os.makedirs("digests", exist_ok=True)
    path = os.path.join("digests", f"{run_date}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(markdown)
    return path


def send_email(run_date: str, total_articles: int, total_events: int, attachment_path: str,
               total_unclassified: int = 0, unclassified_events: int = 0):
    receivers = [r.strip() for r in config.EMAIL_RECEIVERS.split(",") if r.strip()]

    msg = MIMEMultipart()
    msg["Subject"] = f"SignalFlow Evidence Pack {run_date}"
    msg["From"] = config.EMAIL_SENDER
    msg["To"] = ", ".join(receivers)

    unclassified_note = (
        f"另有{config.UNCLASSIFIED_CATEGORY} {total_unclassified} 篇 → {unclassified_events} 群（列於附件最後）。\n"
        if total_unclassified else ""
    )
    body = (
        f"本週正文收錄 {total_articles} 篇文章，聚類為 {total_events} 個事件。\n"
        f"{unclassified_note}"
        f"完整內容見附件。\n"
        f"GitHub: {config.GITHUB_DIGEST_BASE_URL}{run_date}.md"
    )
    msg.attach(MIMEText(body, "plain", "utf-8"))

    with open(attachment_path, "rb") as f:
        attachment = MIMEApplication(f.read(), _subtype="markdown")
    attachment.add_header(
        "Content-Disposition", "attachment", filename=os.path.basename(attachment_path)
    )
    attachment.set_type("text/markdown")
    attachment.set_param("charset", "utf-8")
    msg.attach(attachment)

    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT) as server:
        server.starttls()
        server.login(config.EMAIL_SENDER, config.EMAIL_PASSWORD)
        server.sendmail(config.EMAIL_SENDER, receivers, msg.as_string())

    print(f"📧 Email 已寄出 → {receivers}")
    logging.info(f"Email 寄出成功 → {receivers}")


def topic_trend(current_rate: float, previous_rate: float | None, baseline_ok: bool) -> str:
    """依「每千事件」比率判斷變化；上週基期不足或沒有紀錄時不比較"""
    if previous_rate is None:
        return "🆕"
    if not baseline_ok:
        return "基期不足"
    if previous_rate == 0:
        return "↑" if current_rate > 0 else "→"
    ratio = current_rate / previous_rate
    if ratio >= TOPIC_RATE_UP:
        return "↑"
    if ratio <= TOPIC_RATE_DOWN:
        return "↓"
    return "→"


def compute_topic_signals(clusterer: NewsClusterer, representatives: list[dict],
                          run_date: str, dry_run: bool) -> dict:
    """
    用 representatives（每個正文事件的代表文章）做 track_topics，
    換算成「每千事件」比率後對照上週。dry_run 時不寫入 DB。
    上週的分母取自 weekly_digests 存的上週事件數（不含未分類、購物評測、舊聞）。
    """
    if not config.TRACKED_TOPICS or not representatives:
        return {}

    print(f"\n📡 訊號追蹤（{len(config.TRACKED_TOPICS)} 個主題）")
    topic_hits = clusterer.track_topics(
        representatives, config.TRACKED_TOPICS, config.TOPIC_SIMILARITY_THRESHOLD
    )
    n_now = len(representatives)
    excluded = (config.UNCLASSIFIED_CATEGORY, JUNK_SECTION, STALE_SECTION)

    topic_signals: dict = {}
    for topic, matched in topic_hits.items():
        hit_count = len(matched)
        hit_urls = [a.get("url", "") for a in matched]
        last = get_last_topic_signal(topic, before_run_date=run_date)
        previous = last["hit_count"] if last else None
        previous_rate = None
        baseline_ok = False
        if last:
            totals = get_digest_totals(last["run_date"], exclude_categories=excluded)
            if totals and totals["events"]:
                previous_rate = previous / totals["events"] * 1000
                baseline_ok = totals["articles"] >= config.MIN_WEEKLY_ARTICLES

        if not dry_run:
            save_topic_signal(run_date, topic, hit_count, hit_urls)

        current_rate = hit_count / n_now * 1000
        topic_signals[topic] = {
            "current": hit_count, "previous": previous,
            "current_rate": current_rate, "previous_rate": previous_rate,
            "trend": topic_trend(current_rate, previous_rate, baseline_ok),
        }

    logging.info(f"訊號追蹤完成：{topic_signals}")
    return topic_signals


def arrange_events(clustered_by_category: dict, start_date: str) -> dict:
    """
    把聚類結果整理成週報的各區塊（純規則，不需要模型，回測時可直接拿舊週報的事件來跑）：
      - 未分類 → 跨領域事件（命中關注詞或多家媒體）／未分類精簡區
      - 各分類 → 舊聞（窗口外）、購物評測（雜訊）、正文（關注詞優先排序）
    回傳 {"main": {category: events}, "cross": [...], "junk": [...], "stale": [...], "unclassified": [...]}
    """
    uncl = config.UNCLASSIFIED_CATEGORY
    by_cat = dict(clustered_by_category)
    cross, unclassified = split_unclassified(by_cat.pop(uncl, []))
    cross, cross_stale = split_stale(cross, start_date)
    cross, cross_junk = split_junk(cross)

    main: dict[str, list[dict]] = {}
    junk: list[dict] = list(cross_junk)
    stale: list[dict] = list(cross_stale)
    for category, events in by_cat.items():
        fresh, old = split_stale(events, start_date)
        keep, noise = split_junk(fresh)
        main[category] = order_events(keep)
        junk.extend(noise)
        stale.extend(old)

    by_size = lambda e: -e["cluster_size"]
    return {
        "main": main,
        "cross": order_events(cross),
        "junk": sorted(junk, key=by_size),
        "stale": sorted(stale, key=by_size),
        "unclassified": unclassified,
    }


def run(dry_run: bool = False):
    print(f"\n{'='*50}")
    print(f"📊 Pipeline B 開始 — {datetime.now().strftime('%Y-%m-%d %H:%M')}" + ("（--dry-run）" if dry_run else ""))
    print(f"{'='*50}")

    init_db()
    all_articles = get_recent_articles(days=7)
    uncl = config.UNCLASSIFIED_CATEGORY
    classified_articles = [a for a in all_articles if a["category"] != uncl]
    n_classified = len(classified_articles)        # 正常分類文章數（不含未分類），用來偵測收集中斷
    print(f"\n📦 共撈到 {len(all_articles)} 篇文章（正常分類 {n_classified} 篇，{uncl} {len(all_articles) - n_classified} 篇）")

    if not all_articles:
        print("❌ 無文章，Pipeline B 失敗結束")
        logging.error("Pipeline B：無文章可處理")
        sys.exit(1)

    warnings: list[str] = []
    if n_classified < config.MIN_WEEKLY_ARTICLES:
        warnings.append(f"本週文章數 {n_classified} 篇，低於門檻 {config.MIN_WEEKLY_ARTICLES} 篇，每日收集可能連續失敗")

    by_category: dict[str, list[dict]] = defaultdict(list)
    for a in all_articles:
        by_category[a["category"]].append(a)

    run_date = datetime.now().strftime("%Y-%m-%d")
    start_date = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")

    try:
        clusterer = NewsClusterer()
    except Exception as e:
        print(f"❌ NewsClusterer 初始化失敗：{e}")
        logging.error(f"NewsClusterer 初始化失敗：{e}")
        sys.exit(1)

    clustered_by_category: dict[str, list[dict]] = {}
    for category, arts in by_category.items():
        print(f"\n   🔗 聚類 {category}（{len(arts)} 篇）...")
        try:
            clustered_by_category[category] = clusterer.cluster_articles(
                arts, distance_threshold=config.CLUSTER_DISTANCE_THRESHOLD
            )
        except Exception as e:
            print(f"   ❌ 聚類 {category} 失敗：{e}")
            logging.error(f"cluster_articles 失敗 ({category})：{e}")
            clustered_by_category[category] = []
            warnings.append(f"{category} 聚類失敗（{len(arts)} 篇未列入）：{e}")

    print("\n📊 各分類事件數：" + "、".join(
        f"{cat} {len(evts)} 個事件" for cat, evts in clustered_by_category.items()
    ))

    sections = arrange_events(clustered_by_category, start_date)
    main_by_category = sections["main"]
    cross_events = sections["cross"]
    junk_events = sections["junk"]
    stale_events = sections["stale"]
    unclassified_events = sections["unclassified"]

    size = lambda evts: sum(e["cluster_size"] for e in evts)
    main_events = [e for evts in main_by_category.values() for e in evts] + cross_events
    main_articles = [a for e in main_events for a in event_articles(e)]
    total = len(main_articles)
    total_events = len(main_events)
    n_fulltext = sum(1 for a in main_articles if len(a.get("full_text") or "") > FULLTEXT_MIN_LEN)
    fulltext_coverage = n_fulltext / total if total else 0.0
    total_unclassified = size(unclassified_events)

    print(f"\n📊 漏斗：正文 {total} 篇 → {total_events} 個事件（含{CROSS_DOMAIN_SECTION} {len(cross_events)} 個；"
          f"全文覆蓋率 {fulltext_coverage:.0%}）；{JUNK_SECTION} {size(junk_events)} 篇、{STALE_SECTION} {size(stale_events)} 篇、"
          f"{uncl} {total_unclassified} 篇 → {len(unclassified_events)} 群")
    logging.info(f"漏斗：正文 {total} 篇 → {total_events} 個事件（跨領域 {len(cross_events)}），全文覆蓋率 {fulltext_coverage:.0%}；"
                 f"購物評測 {size(junk_events)}、舊聞 {size(stale_events)}、{uncl} {total_unclassified} 篇")

    # 訊號追蹤：用正文每個事件的 representative（含跨領域，不含購物評測、舊聞、未分類）
    representatives = [e["representative"] for e in main_events]
    topic_signals = compute_topic_signals(clusterer, representatives, run_date, dry_run)

    stats = {
        "run_date": run_date,
        "start_date": start_date,
        "end_date": run_date,
        "total_articles": total,
        "total_events": total_events,
        "fulltext_coverage": fulltext_coverage,
        "total_unclassified": total_unclassified,
        "unclassified_events": len(unclassified_events),
        "cross_articles": size(cross_events),
        "junk_articles": size(junk_events),
        "stale_articles": size(stale_events),
    }

    markdown = render_markdown(main_by_category, stats, topic_signals=topic_signals, warnings=warnings,
                               unclassified_events=unclassified_events, cross_events=cross_events,
                               junk_events=junk_events, stale_events=stale_events)
    path = save_digest_file(markdown, run_date)
    print(f"📄 Evidence Pack 已存：{path}")

    if warnings:
        print(f"\n⚠️  本週資料警告（{len(warnings)} 條）：")
        for w in warnings:
            print(f"   - {w}")
            logging.warning(f"本週資料警告：{w}")
    else:
        print("\n✅ 無資料警告")

    if dry_run:
        preview_lines = markdown.splitlines()[:60]
        print(f"\n{'='*50}")
        print(f"👀 --dry-run 預覽（前 60 行，共 {len(markdown.splitlines())} 行）")
        print("=" * 50)
        print("\n".join(preview_lines))
        print("=" * 50)
        print("\n⏭️  --dry-run：略過寄信、DB 寫入（save_weekly_digest / save_topic_signal）與 latest.json")
        logging.info(f"Pipeline B --dry-run 完成，{total} 篇 → {total_events} 個事件")
        return

    # 存入本週週報（供下週跨週比較使用，全量保留，不只前幾名）；
    # 跨領域、購物評測、舊聞、未分類各存一列，category 不會混用
    snapshot_items = list(main_by_category.items())
    for name, events in ((CROSS_DOMAIN_SECTION, cross_events), (JUNK_SECTION, junk_events),
                         (STALE_SECTION, stale_events), (uncl, unclassified_events)):
        if events:
            snapshot_items.append((name, events))
    for category, events in snapshot_items:
        articles_snapshot = [
            {
                "title": e["representative"].get("title", ""),
                "url": e["representative"].get("url", ""),
                "source": e["representative"].get("source", ""),
                "cluster_size": e["cluster_size"],
            }
            for e in events
        ]
        save_weekly_digest(run_date, category, "", articles_snapshot)
    print(f"\n💾 本週週報已存入 DB（run_date={run_date}）")
    logging.info(f"本週週報存入 DB，run_date={run_date}")

    save_latest_json(run_date, start_date, path)
    print(f"🧭 已更新 {LATEST_JSON}")

    send_email(run_date, total, total_events, path,
               total_unclassified=total_unclassified, unclassified_events=len(unclassified_events))

    # 寄信與 DB 寫入都完成後才寫警告檔；程式仍以 0 結束，由 workflow 最後一步判定失敗
    if warnings:
        with open(WARNINGS_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(warnings) + "\n")
        print(f"⚠️  資料警告已寫入 {WARNINGS_FILE}")

    print(f"\n🎉 Pipeline B 完成！正文 {total} 篇 → {total_events} 個事件")
    logging.info(f"Pipeline B 完成，正文 {total} 篇 → {total_events} 個事件")


if __name__ == "__main__":
    run(dry_run="--dry-run" in sys.argv)
