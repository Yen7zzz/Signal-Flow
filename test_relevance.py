# ============================================================
# test_relevance.py — 驗證週報的整理規則（不需要模型、不連網、不讀寫 DB）
#
# 涵蓋：relevance.is_junk / watch_hits，pipeline_b 的
#      split_unclassified（跨領域事件）、split_stale（舊聞）、order_events（排序）、topic_trend
# 執行：python test_relevance.py（也可以用 pytest 跑）
# ============================================================

import sys
import types

# pipeline_b 會 import clusterer → sentence_transformers（很大）。沒裝時換成空殼，這裡用不到模型
try:
    import sentence_transformers  # noqa: F401
except ImportError:
    _fake = types.ModuleType("clusterer")
    _fake.NewsClusterer = object
    sys.modules["clusterer"] = _fake

import pipeline_b as pb
from relevance import is_junk, watch_hits


def _ev(titles, sources=None, urls=None, published=None):
    """組一個假事件：第一個標題是代表文章"""
    n = len(titles)
    sources = sources or ["Src"] * n
    urls = urls or [""] * n
    published = published or [""] * n
    arts = [{"title": t, "source": s, "url": u, "published": p, "summary": ""}
            for t, s, u, p in zip(titles, sources, urls, published)]
    return {"representative": arts[0], "related": arts[1:], "cluster_size": n}


def test_junk_shopping_and_reviews():
    assert is_junk("193 Best Cyber Monday Deals (2026) to Shop Before They Disappear")
    assert is_junk("Ikea Flips Out With a New $71 Kulturell Speaker")
    assert is_junk("Samsung Odyssey G8 6K review: When more pixels don't make for a better gaming monitor")
    assert is_junk("Save Up to $100 on Shark Depuffi and FacialPro Glow (2026)")


def test_junk_keeps_business_news():
    assert not is_junk("Port Authority’s $1.1 Billion Muni Deal Attracts Solid Demand")
    assert not is_junk("Samsung, SK Hynix and Micron bet on long-term deals to protect profits")
    assert not is_junk("AI disruption prompts US law firms to delay private equity deals")
    assert not is_junk("Black Friday and Cyber Monday spending stays strong despite inflation")
    assert not is_junk("Jensen Huang’s Testimony Was an Embarrassment")


def test_watch_hits():
    assert watch_hits("“Unbelievable”: Jensen Huang’s biggest stumbles at the Senate hearing") == ["NVDA"]
    assert "GRAB" in watch_hits("Grab to buy GoTo in $7 billion deal")
    assert "GRAB" not in watch_hits("Grab these deals before they are gone")
    assert "Fed 利率" in watch_hits("Fed holds rates steady")
    assert "Fed 利率" not in watch_hits("Fed Up With Streaming Prices")
    assert "KLAC" not in watch_hits("Kla-dee-da")


def test_cross_domain_promotion():
    hearing = _ev(["Jensen Huang’s biggest stumbles at the Senate hearing", "Senate grills Huang"],
                  sources=["The Verge", "WIRED"])
    big = _ev(["Storm hits LA", "LA storm", "Massive storm"], sources=["BBC", "NYT", "BBC"])
    small = _ev(["Installing Your Own Fonts on Kindle"])
    one_source = _ev(["A", "B", "C"], sources=["X", "X", "X"])
    promoted, remaining = pb.split_unclassified([hearing, big, small, one_source])
    assert hearing in promoted and big in promoted
    assert small in remaining and one_source in remaining


def test_stale_split_uses_newest_date_in_cluster():
    old = _ev(["Old story"], urls=["https://www.wired.com/story/2026/11/24/x/"], published=["Wed, 26 Nov 2026 10:00:00 GMT"])
    # 代表文章是舊的，但同群有窗口內的新報導 → 留在正文
    mixed = _ev(["Old", "New"], urls=["https://a.com/2026/11/20/x/", "https://b.com/2026/12/03/y/"])
    undated = _ev(["No date at all"])
    fresh, stale = pb.split_stale([old, mixed, undated], "2026-11-29")
    assert old in stale
    assert mixed in fresh and undated in fresh


def test_order_events_holdings_bonus():
    nvda1 = _ev(["Nvidia sets up compliance office"])            # 1 + 3 = 4
    generic3 = _ev(["Storm", "Storm 2", "Storm 3"])                # 3
    generic6 = _ev(["Election"] * 6)                               # 6
    oil1 = _ev(["Crude jumps after OPEC cut"])                     # 1 + 1 = 2
    ordered = pb.order_events([generic3, oil1, nvda1, generic6])
    assert ordered == [generic6, nvda1, generic3, oil1]
    assert nvda1["watch_hits"] == ["NVDA"]


def test_topic_trend():
    assert pb.topic_trend(50, None, False) == "🆕"
    assert pb.topic_trend(50, 10, False) == "基期不足"
    assert pb.topic_trend(50, 10, True) == "↑"
    assert pb.topic_trend(10, 50, True) == "↓"
    assert pb.topic_trend(52, 50, True) == "→"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"✅ {t.__name__}")
    print(f"\n全部 {len(tests)} 項通過")
