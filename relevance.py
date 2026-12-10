# ============================================================
# relevance.py — 關注詞比對與購物／評測雜訊判定（純規則，不呼叫任何模型或 API）
#
# watch_hits(text)  → 命中哪些關注詞（config.WATCH_TERMS 的顯示名）
# is_junk(title)    → 是否為購物清單、折扣、產品評測這類雜訊
#
# is_junk 參考 Signal-Source 的 rule_scorer.is_junk，但另外加上
# Black Friday／Cyber Monday 這類節慶導購標題（SignalFlow 的來源 WIRED、
# The Verge、Engadget 大量出這種清單，Signal-Source 的規則抓不到）。
# ============================================================

import re

import config

_WATCH_RES = {
    name: [re.compile(p, re.IGNORECASE) for p in patterns]
    for name, patterns in config.WATCH_TERMS.items()
}


def watch_hits(text: str) -> list[str]:
    """回傳 text 命中的關注詞顯示名（依 config.WATCH_TERMS 順序，不重複）"""
    text = text or ""
    return [name for name, rxs in _WATCH_RES.items() if any(rx.search(text) for rx in rxs)]


# ── 購物／評測雜訊 ───────────────────────────────────────────

# 節慶導購、禮物清單
_SHOPPING_EVENT_RE = re.compile(
    r"black friday|cyber monday|prime day|boxing day|gift guide|gift ideas|holiday gifts?\b|buying guide"
)
# 「deals」要搭配購物字眼才算（best deals、Cyber Monday deals、deals under $100）；
# 單獨的 deals 常是商業新聞（long-term deals、private equity deals），單數 deal 一律不算
_DEALS_RE = re.compile(
    r"\b(?:best|top|early|last[- ]minute|holiday|gift|tech|gaming|laptop|tv|headphone|apple|amazon)\b[^.]{0,30}\bdeals\b"
    r"|\bdeals\b[^.]{0,20}\b(?:under \$|on |to shop|you can|we['’]d|ars could)"
)
# 折扣字眼
_DISCOUNT_RE = re.compile(
    r"\d+\s*% off|\$\d[\d,.]*\s*off\b|save (?:up to )?\$?\d|all-time low|lowest price|"
    r"\bon sale\b|heavily discounted|\bdiscounted\b|promo code|coupon"
)
# 產品評測
_REVIEW_RE = re.compile(r"\breview\s*:|\sreview$|\(review\)|\bhands-on\b|\bhands on with\b")
# 標價的消費產品（例：「Ikea Flips Out With a New $71 Kulturell Speaker」）
_PRICED_PRODUCT_RE = re.compile(
    r"\$\d[\d,.]*\s*(?:\w+\s+){0,3}?(?:speakers?|headphones?|earbuds|tvs?|laptops?|phones?|"
    r"smartwatch(?:es)?|watch(?:es)?|consoles?|cameras?|tablets?|keyboards?|monitors?|vacuums?|chargers?)\b"
)
# 有這些字的就是商業／政策新聞，不當雜訊（例：「$1.1 Billion Muni Deal」「US-China trade deals」）
_BUSINESS_RE = re.compile(
    r"billion|million|trillion|\bbn\b|merger|acquisition|acquire|trade deals?|tariff|ceasefire|"
    r"peace|nuclear|government|senate|congress|\bbonds?\b|\bmuni\b|antitrust|lawsuit|investors?|"
    r"spending|inflation|profits?|revenue|sales growth|retailers?|consumers? confidence|economy|"
    r"long-term|multi-year|private equity|deals with"
)


def is_junk(title: str) -> bool:
    """標題是否為購物清單／折扣／產品評測（命中任一規則，且不像商業新聞）"""
    lower = (title or "").lower()
    if not lower:
        return False
    if _BUSINESS_RE.search(lower):
        return False
    return bool(
        _SHOPPING_EVENT_RE.search(lower)
        or _DEALS_RE.search(lower)
        or _DISCOUNT_RE.search(lower)
        or _REVIEW_RE.search(lower)
        or _PRICED_PRODUCT_RE.search(lower)
    )


def event_articles(event: dict) -> list[dict]:
    return [event["representative"]] + list(event.get("related") or [])


def event_watch_hits(event: dict) -> list[str]:
    """群內任何一篇（標題＋摘要）命中的關注詞，合併後回傳"""
    hits: list[str] = []
    for a in event_articles(event):
        for h in watch_hits(f"{a.get('title', '')}. {a.get('summary') or ''}"):
            if h not in hits:
                hits.append(h)
    return hits


def event_watch_score(hits: list[str]) -> int:
    """排序加分：命中任一持股 +WATCH_BONUS_HOLDING，命中任一總經／產業詞 +WATCH_BONUS_MACRO"""
    score = 0
    if any(h in config.WATCH_HOLDINGS for h in hits):
        score += config.WATCH_BONUS_HOLDING
    if any(h in config.WATCH_MACRO for h in hits):
        score += config.WATCH_BONUS_MACRO
    return score


def event_is_junk(event: dict) -> bool:
    """
    群內過半的標題是雜訊（含一半）就把整群當雜訊。
    命中持股的群一律不算雜訊（寧可多留，也不要把持股新聞丟到最後）。
    """
    hits = event_watch_hits(event)
    if any(h in config.WATCH_HOLDINGS for h in hits):
        return False
    arts = event_articles(event)
    n_junk = sum(1 for a in arts if is_junk(a.get("title", "")))
    return n_junk * 2 >= len(arts)
