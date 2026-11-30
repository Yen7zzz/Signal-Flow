# ============================================================
# ci_notify.py — GitHub Actions 用的告警信
#
# 用法（只在 workflow 裡呼叫）：
#   python ci_notify.py failure "每日新聞收集"   # job 失敗時寄信
#   python ci_notify.py check-daily              # 收集成功但新增篇數太少時寄信
#
# 為什麼需要：2026-11-24 起每日收集連續失敗 6 天，GitHub 自己的
# 「Run failed」通知信混在一般通知裡沒被注意到。這支腳本用
# EMAIL_SENDER 寄到 EMAIL_RECEIVERS，主旨固定以「⚠️ SignalFlow」開頭，
# 方便在信箱裡一眼認出來。
#
# 寄信失敗只印警告、不讓 job 失敗（告警本身不能變成新的故障點）。
# ============================================================

import os
import sys
import sqlite3
import smtplib
from email.mime.text import MIMEText

# 每日收集後，最近幾小時內新增的文章少於這個數就告警。
# 2026-10 至 11 月每日新增約 100–250 篇（週末最低約 100）。
DAILY_MIN_NEW_ARTICLES = 40
RECENT_HOURS = 3
DB_PATH = "data/news.db"


def _run_url() -> str:
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    return f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else "(無執行連結)"


def send_alert(subject: str, body: str) -> None:
    sender = os.environ.get("EMAIL_SENDER", "")
    password = os.environ.get("EMAIL_PASSWORD", "")
    receivers = [r.strip() for r in os.environ.get("EMAIL_RECEIVERS", "").split(",") if r.strip()]
    if not (sender and password and receivers):
        print("⚠️ 缺少 EMAIL_* 環境變數，無法寄告警信")
        return

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(receivers)
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
            server.starttls()
            server.login(sender, password)
            server.sendmail(sender, receivers, msg.as_string())
        print(f"📧 已寄出告警信：{subject}")
    except Exception as e:  # 告警失敗不影響 job 結果
        print(f"⚠️ 告警信寄送失敗：{e}")


def notify_failure(job_name: str) -> None:
    send_alert(
        f"⚠️ SignalFlow {job_name} 失敗",
        f"GitHub Actions「{job_name}」執行失敗，今天的資料沒有進資料庫。\n\n"
        f"錯誤日誌：{_run_url()}\n\n"
        "修好之前每天都會收到這封信。",
    )


def check_daily() -> None:
    try:
        conn = sqlite3.connect(DB_PATH)
        count = conn.execute(
            "SELECT COUNT(*) FROM articles WHERE created_at >= datetime('now', ?)",
            (f"-{RECENT_HOURS} hours",),
        ).fetchone()[0]
        conn.close()
    except Exception as e:
        send_alert("⚠️ SignalFlow 每日收集：無法讀取資料庫", f"錯誤：{e}\n\n{_run_url()}")
        return

    print(f"📊 最近 {RECENT_HOURS} 小時新增 {count} 篇（門檻 {DAILY_MIN_NEW_ARTICLES}）")
    if count < DAILY_MIN_NEW_ARTICLES:
        send_alert(
            f"⚠️ SignalFlow 每日收集只新增 {count} 篇",
            f"今天的收集執行成功，但只新增 {count} 篇（平常約 100–250 篇，門檻 {DAILY_MIN_NEW_ARTICLES}）。\n"
            "可能是多個 RSS 來源同時失效。\n\n"
            f"執行日誌：{_run_url()}",
        )


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "failure":
        notify_failure(sys.argv[2] if len(sys.argv) > 2 else "GitHub Actions")
    elif mode == "check-daily":
        check_daily()
    else:
        print("用法：python ci_notify.py failure <job 名稱> | check-daily")
