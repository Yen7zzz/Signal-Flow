import os

GROQ_API_KEY      = os.environ.get("GROQ_API_KEY", "")
OPENAI_API_KEY    = os.environ.get("OPENAI_API_KEY", "")
GEMINI_API_KEY    = os.environ.get("GEMINI_API_KEY", "")

EMAIL_SENDER    = os.environ.get("EMAIL_SENDER", "")
EMAIL_PASSWORD  = os.environ.get("EMAIL_PASSWORD", "")
EMAIL_RECEIVERS = os.environ.get("EMAIL_RECEIVERS", "")  # 逗號分隔字串，例如 "a@gmail.com,b@gmail.com"

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
DB_PATH   = "data/news.db"
TOP_N     = 5

# full_text 只用於 pipeline_b 的 len() 判斷（✅/⚠️ 標記），聚類與 digest 內容皆不依賴其文字，
# 超過此天數的 full_text 由每日 pipeline 自動清空以控制 news.db 體積
FULLTEXT_RETENTION_DAYS = 30

RSS_FEEDS = {
    "Finance": [
        "https://feeds.bloomberg.com/markets/news.rss",
        "https://www.cnbc.com/id/10001147/device/rss/rss.html",
        "https://www.ft.com/rss/home",
        "https://www.digitimes.com/rss/daily.xml",
        "https://www.federalreserve.gov/feeds/press_all.xml",
    ],
    "Technology": [
        "https://www.theverge.com/rss/index.xml",
        "https://hnrss.org/frontpage?points=200",
        "https://www.engadget.com/rss.xml",
        "https://feeds.arstechnica.com/arstechnica/index",
        "https://www.wired.com/feed/rss",
        "https://www.technologyreview.com/topnews.rss",
    ],
    "Politics": [
        "https://feeds.bbci.co.uk/news/world/rss.xml",
        "https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
    ],
}

# 訊號追蹤主題（語意比對，門檻 TOPIC_SIMILARITY_THRESHOLD）。
# 2026-12-10：拿掉太寬的別名（semiconductor 會吃到所有半導體新聞；interest rate／rate hike
# 會吃到印度升息、黃金新聞），加入油價、殖利率、記憶體。週報改用「每千事件」比率比較兩週。
TRACKED_TOPICS = {
    "AI 晶片":  ["AI chip", "GPU", "AI accelerator", "NPU", "neural processing", "Nvidia AI chips"],
    "Fed 利率": ["Federal Reserve", "Fed rate", "FOMC", "Fed rate cut", "Fed chair Powell", "US interest rates"],
    "台積電":   ["TSMC", "Taiwan Semiconductor", "TSMC earnings", "chip foundry"],
    "記憶體":   ["memory chip", "DRAM", "HBM", "NAND flash", "memory prices"],
    "油價":     ["oil price", "crude oil", "Brent crude", "OPEC", "oil supply"],
    "殖利率":   ["Treasury yield", "bond yields", "10-year Treasury", "bond market selloff"],
}
TOPIC_SIMILARITY_THRESHOLD = 0.4

# ── 來源分級（依報導性質分類，非品質評分）──
# T1 = 通訊社／即時財經（一手事實）
# T2 = 主流報紙／廣電（有採訪，含編輯觀點）
# T3 = 專業媒體／評論／聚合站（多為二手或分析）
SOURCE_TIERS = {
    # Tier 1
    "bloomberg": 1,
    "international homepage": 1,   # FT 的 feed title
    "ft.com": 1,
    "reuters": 1,
    "frb": 1,                      # Fed 官方新聞稿，feed title = "FRB: Press Release - All Releases"

    # Tier 2
    "nyt": 2,                      # 涵蓋 "NYT > World News"
    "new york times": 2,
    "bbc": 2,
    "business news": 2,            # CNBC 的 feed title
    "cnbc": 2,
    "digitimes": 2,                # 供應鏈專業媒體，有一手採訪

    # Tier 3
    "wired": 3,
    "ars technica": 3,
    "technology review": 3,
    "the verge": 3,
    "engadget": 3,
    "hacker news": 3,
}
SOURCE_TIER_DEFAULT = 3   # 未列出的來源預設值

# 分類器信心門檻：top1 分數（三分類 softmax）低於此值的文章存為 UNCLASSIFIED_CATEGORY，
# 不抓全文、不計入訊號追蹤與 MIN_WEEKLY_ARTICLES
CLASSIFIER_THRESHOLD = 0.4
UNCLASSIFIED_CATEGORY = "未分類"

CLUSTER_DISTANCE_THRESHOLD = 0.40   # 校準結果，對應 cosine similarity 0.60
MIN_WEEKLY_ARTICLES = 400   # 正常每週約 880 篇，門檻約為一半，用來偵測每日收集連續失敗
GITHUB_DIGEST_BASE_URL = "https://github.com/Yen7zzz/Signal-Flow/blob/main/digests/"

# 標題黑名單：命中者視為內容農場/導購頁面，於 Transformer 分類前先行過濾

# 純字串比對（小寫）
TITLE_BLOCKLIST = [
    "promo code", "coupon", "discount code",
    "deals of the", "best deals",
]

# regex 比對（處理 "20% Off" / "$250 Off" 這類導購標題）
TITLE_BLOCKLIST_PATTERNS = [
    r"\d+%\s*off",
    r"\$\d+\s*off",
]

# ── 關注詞（2026-12-10 新增）──
# 用途：
#   1. 「未分類」裡命中關注詞的文章照樣抓全文（pipeline_a），
#      命中的未分類群移到正文的「跨領域事件」區（pipeline_b）
#   2. 各分類內排序加分（pipeline_b，見下方 WATCH_BONUS_*）
# 分成持股（WATCH_HOLDINGS）與總經／產業（WATCH_MACRO）兩組，排序加分不同。
# 格式：{顯示名: [regex, ...]}。預設不分大小寫；
# 寫成 "(?-i:...)" 的部分要大小寫完全相同（用在 Grab、SoFi、KLA、Fed 這種容易撞到一般英文字的名稱）。
# 增減持股時直接改這份清單。
WATCH_HOLDINGS = {
    "NVDA":  [r"\bnvidia\b", r"jensen huang", r"\bnvda\b", r"\bblackwell\b", r"\bgb[23]00\b", r"vera rubin"],
    "SOFI":  [r"(?-i:\bSoFi\b)"],
    "GRAB":  [r"(?-i:\bGrab\b)(?=\s+(?:Holdings|shares|stock|said|says|to|is|has|and|reports|posts|plans)\b|['’]s)"],
    "MU":    [r"\bmicron\b"],
    "TSM":   [r"\btsmc\b", r"taiwan semiconductor"],
    "SKHY":  [r"\bsk ?hynix\b", r"\bhynix\b"],
    "CRM":   [r"\bsalesforce\b"],
    "KLAC":  [r"(?-i:\bKLA\b)", r"kla corp"],
    "SPCX":  [r"\bspacex\b", r"\bstarlink\b"],
    "AVGO":  [r"\bbroadcom\b"],
    "FTNT":  [r"\bfortinet\b"],
    "GOOG":  [r"\balphabet\b", r"\bgoogle\b", r"\bwaymo\b"],
    "NOW":   [r"\bservicenow\b"],
}
WATCH_MACRO = {
    "Fed 利率": [r"federal reserve", r"\bfomc\b", r"(?-i:\bFed\b)(?!\s+up\b)", r"\bpowell\b", r"rate (?:cut|hike)s?\b", r"interest rates?\b"],
    "油價":     [r"\bcrude\b", r"\boil (?:price|prices|market|output|supply|demand|glut)", r"\bbrent\b", r"\bopec\b", r"\bwti\b"],
    "殖利率":   [r"\btreasur(?:y|ies)\b", r"\bbond yields?\b", r"\byields? (?:rise|rose|fall|fell|climb|jump|drop)"],
    "記憶體":   [r"\bhbm\d?\b", r"\bdram\b", r"\bnand\b", r"memory (?:chips?|sales|prices?|market)\b"],
    "半導體政策": [r"export controls?\b", r"\bchips? (?:exports?|smuggling|bans?|production|market|supply|shortages?)", r"\bsemiconductors?\b", r"\bchipmakers?\b"],
}
WATCH_TERMS = {**WATCH_HOLDINGS, **WATCH_MACRO}

# 正文排序分數＝報導數＋（命中持股 +3）＋（命中總經／產業詞 +1）
# 例：1 篇的 NVDA 新聞（4 分）排在 3 篇的一般新聞前面，但排在 6 篇的大事件後面
WATCH_BONUS_HOLDING = 3
WATCH_BONUS_MACRO = 1

# 未分類的群若「報導數 ≥ 3 且來自 ≥ 2 個來源」，即使沒命中關注詞也移到正文「跨領域事件」區
CROSS_DOMAIN_MIN_SIZE = 3
CROSS_DOMAIN_MIN_SOURCES = 2

# 收錄窗口外的舊文：群內最新的日期（網址日期或 RSS 發布日）早於窗口起點超過這個天數，
# 就移到報告最後的「舊聞」區（RSS 恢復收集時常把幾天前的舊文一次收進來）
STALE_GRACE_DAYS = 2
