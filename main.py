"""APK.TW 自動簽到 + 每週積分任務領取。

設計原則（2026-12-15 改版）：
- 老網站偶爾抽風（Cloudflare 驗證、5xx、頁面載入不完整）是常態，
  單次失敗不代表 Cookie 失效。同一輪內重試多次，全部失敗才通知。
- 失敗要分類：真的跳到登入頁才算 Cookie 失效；其他都算暫時性失敗。
- 簽到成功要正向確認（看到「已經簽到」），不再用「按鈕消失」猜。
- 每週積分任務（id=7）只在星期二（台北時間）檢查，可領就領、
  冷卻中就跳過；星期二兩輪都查，半夜失敗中午還能補。
  其他天不查（2026-12-15 齊定案：每週星期二一次就行，配合 12/15 領取的 7 天冷卻）。
- 單跑每週任務（除錯用）：環境變數 WEEKLY_ONLY=1、參數
  --weekly-only，或 repo 內 weekly_only.txt 內容為 1 時，
  只檢查每週任務、不簽到，結果一律通知。測完把該檔改回 0。
"""

import html as html_lib
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

STATE_FILE = "last_success_notification_date.txt"
BASE = "https://apk.tw"
WEEKLY_TASK_ID = 7
SIGNIN_ATTEMPTS = 4
SIGNIN_RETRY_DELAYS = [15, 45, 120]
WEEKLY_ATTEMPTS = 2
WEEKLY_RETRY_DELAY = 30


class TransientError(Exception):
    """暫時性失敗（網站抽風、驗證頁、連線問題），值得重試。"""


class AuthError(Exception):
    """確定跳到登入頁，Cookie 可能真的失效。"""


def send_discord_msg(content):
    webhook = os.getenv("DISCORD_WEBHOOK")
    if not webhook:
        return False
    try:
        response = requests.post(
            webhook,
            json={
                "username": "簽到",
                "embeds": [
                    {
                        "title": "APK.TW 簽到通知",
                        "description": content,
                        "color": (
                            0x00FF99
                            if content.startswith("✅")
                            else 0x5865F2
                            if content.startswith("ℹ️")
                            else 0xFF5555
                        ),
                        "footer": {"text": "Auto Check-in Bot"},
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                ],
            },
            timeout=10,
        )
        response.raise_for_status()
        return True
    except Exception as e:
        print(f"Discord 發送失敗: {e}")
        return False


def send_success_once(content):
    today = datetime.now(ZoneInfo("Asia/Taipei")).date().isoformat()
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            last_notified = f.read().strip()
    except FileNotFoundError:
        last_notified = ""
    if last_notified == today:
        print(f"今日已發送過成功通知（{today}），略過。")
        return
    if send_discord_msg(content):
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            f.write(today + "\n")


class PlainClient:
    """照齊原本的寫法：每次請求直接帶 Cookie header，不用 Session。

    Session 會把伺服器回的 Set-Cookie 存進 jar 再跟手動 Cookie header
    疊在一起送，Discuz 那邊容易出怪事；原本的寫法沒這個問題。
    """

    def __init__(self):
        self.headers = {
            "Cookie": os.getenv("APK_COOKIE") or "",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        }

    def get(self, url, timeout=30):
        return requests.get(url, headers=self.headers, timeout=timeout)


def make_session():
    return PlainClient()


def page_title(text):
    match = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    return match.group(1).strip()[:80] if match else "(無標題)"


def describe(resp):
    return f"status={resp.status_code} len={len(resp.text)} url={resp.url} title={page_title(resp.text)!r}"


def is_cloudflare_challenge(text):
    markers = (
        "challenge-platform",
        "cf-chl",
        "Just a moment",
        "Attention Required",
        "Checking your browser",
    )
    return any(m in text for m in markers)


def is_login_page(resp):
    if "mod=logging" in resp.url:
        return True
    return 'type="password"' in resp.text and "退出" not in resp.text


def fetch(session, url, what, require_marker=True):
    try:
        resp = session.get(url, timeout=30)
    except requests.RequestException as e:
        raise TransientError(f"{what}連線失敗：{e}") from e
    print(f"  {what}: {describe(resp)}")
    if resp.status_code == 429 or resp.status_code >= 500:
        raise TransientError(f"{what} HTTP {resp.status_code}（網站主機異常）")
    if len(resp.text) < 100:
        raise TransientError(f"{what}回傳空白頁（網站主機異常）")
    if is_cloudflare_challenge(resp.text):
        raise TransientError(f"{what}遇到 Cloudflare 驗證頁")
    if is_login_page(resp):
        raise AuthError(f"{what}跳到登入頁，Cookie 可能已失效")
    # 任務申請／領取後的「提示信息」頁沒有登入標記（2026-12-15 實測），
    # 那種頁面不要求標記，登入失效仍由上面的登入頁判斷擋下
    if require_marker and "退出" not in resp.text:
        raise TransientError(f"{what}頁面異常（無登入標記）")
    return resp


def extract_formhash(text):
    match = re.search(r"formhash=([A-Za-z0-9]+)", text)
    if match:
        return match.group(1)
    match = re.search(r'name="formhash"\s+value="([^"]+)"', text)
    return match.group(1) if match else None


def attempt_signin(session):
    """照齊原本的順序：個人頁拿 formhash -> 直接打簽到 ajax -> 看插件頁確認。

    不要在簽到前先抓插件頁：插件頁現在回空白頁（2026-12-15~16 實測），
    先檢查只會卡在簽到前、永遠打不到簽到請求。
    """
    plugin_url = f"{BASE}/plugin.php?id=dsu_amupper:pper"
    home = fetch(session, f"{BASE}/home.php?mod=spacecp", "個人頁")
    formhash = extract_formhash(home.text)
    if not formhash:
        raise TransientError("無法取得 formhash")
    sign_url = f"{plugin_url}&ajax=1&formhash={formhash}"
    try:
        sign_resp = session.get(sign_url, timeout=30)
    except requests.RequestException as e:
        raise TransientError(f"簽到請求連線失敗：{e}") from e
    print(f"  簽到請求: {describe(sign_resp)}")
    if sign_resp.status_code == 429 or sign_resp.status_code >= 500:
        raise TransientError(f"簽到請求 HTTP {sign_resp.status_code}")
    if is_cloudflare_challenge(sign_resp.text):
        raise TransientError("簽到請求遇到 Cloudflare 驗證頁")
    if is_login_page(sign_resp):
        raise AuthError("簽到請求跳到登入頁，Cookie 可能已失效")
    # 成功要有正向證據：簽到 ajax 回應或確認頁出現已簽文字。
    # 確認頁空白、按鈕消失都不算成功（2026-12-18 收緊，避免假陽性），
    # 歸暫時性失敗走既有重試；插件頁回空白時不要求登入標記。
    if "已經簽到" in sign_resp.text or "今日已簽" in sign_resp.text:
        return "今日已簽到"
    if "簽到成功" in sign_resp.text:
        return "簽到成功"
    verify = fetch(session, plugin_url, "簽到後檢查頁", require_marker=False)
    if "已經簽到" in verify.text or "今日已簽" in verify.text:
        return "今日已簽到"
    if 'id="my_amupper"' in verify.text:
        raise TransientError("簽到後按鈕還在，簽到未生效")
    raise TransientError("簽到後確認頁無成功證據（空白或按鈕消失），不判成功")


def run_signin(session, sleep=time.sleep):
    last_error = None
    for attempt in range(1, SIGNIN_ATTEMPTS + 1):
        print(f"簽到嘗試 {attempt}/{SIGNIN_ATTEMPTS}")
        try:
            return attempt_signin(session), attempt
        except AuthError as e:
            last_error = e
            print(f"  失敗（登入問題）：{e}")
            if attempt >= 2:
                raise
        except TransientError as e:
            last_error = e
            print(f"  失敗（暫時性）：{e}")
        if attempt < SIGNIN_ATTEMPTS:
            delay = SIGNIN_RETRY_DELAYS[attempt - 1] + random.uniform(0, 5)
            print(f"  等 {delay:.0f} 秒後重試")
            sleep(delay)
    raise last_error


def find_task_action(text, action):
    for href in re.findall(r'href="([^"]+)"', text):
        url = html_lib.unescape(href)
        if "mod=task" in url and f"do={action}" in url and re.search(rf"id={WEEKLY_TASK_ID}(?!\d)", url):
            if url.startswith("http"):
                return url
            return BASE + "/" + url.lstrip("/")
    return None


def attempt_weekly_task(session):
    now_taipei = datetime.now(ZoneInfo("Asia/Taipei"))
    if 3 <= now_taipei.hour < 6:
        return "cooldown", "任務中心審核時段（03:00–06:00），本輪跳過"
    view_url = f"{BASE}/home.php?mod=task&do=view&id={WEEKLY_TASK_ID}"
    page = fetch(session, view_url, "每週任務頁")
    draw_url = find_task_action(page.text, "draw")
    apply_url = find_task_action(page.text, "apply")
    print(f"  每週任務狀態：可申請={bool(apply_url)} 可領取={bool(draw_url)}")
    if apply_url and not draw_url:
        print("  每週任務可申請，申請中")
        fetch(session, apply_url, "每週任務申請", require_marker=False)
        page = fetch(session, view_url, "申請後任務頁")
        draw_url = find_task_action(page.text, "draw")
    if draw_url:
        print("  每週任務可領取，領取中")
        result_page = fetch(session, draw_url, "每週任務領取", require_marker=False)
        if any(m in result_page.text for m in ("恭喜", "獲得", "任務完成", "已完成", "獎勵")):
            return "claimed", "每週積分已領取"
        page = fetch(session, view_url, "領取後任務頁")
        if not find_task_action(page.text, "draw") and not find_task_action(page.text, "apply"):
            return "claimed", "每週積分已領取（狀態已更新）"
        raise TransientError("每週任務領取後狀態不明")
    return "cooldown", "每週任務冷卻中或已領取，本輪跳過"


def run_weekly_task(session, sleep=time.sleep):
    last_error = None
    for attempt in range(1, WEEKLY_ATTEMPTS + 1):
        print(f"每週任務檢查 {attempt}/{WEEKLY_ATTEMPTS}")
        try:
            return attempt_weekly_task(session)
        except AuthError:
            raise
        except TransientError as e:
            last_error = e
            print(f"  失敗（暫時性）：{e}")
            if attempt < WEEKLY_ATTEMPTS:
                sleep(WEEKLY_RETRY_DELAY + random.uniform(0, 5))
    raise last_error


def weekly_due(now=None):
    """每週任務只在星期二（台北時間）檢查；單跑模式不受此限。"""
    now = now or datetime.now(ZoneInfo("Asia/Taipei"))
    return now.weekday() == 1


def weekly_only_enabled(argv=None):
    if os.getenv("WEEKLY_ONLY") == "1":
        return True
    if "--weekly-only" in (sys.argv[1:] if argv is None else argv):
        return True
    try:
        with open("weekly_only.txt", "r", encoding="utf-8") as f:
            return f.read().strip() == "1"
    except FileNotFoundError:
        return False


def weekly_short(status):
    """給 README／activity 顯示的每週任務短狀態。"""
    return {
        "claimed": "✅ 已領取",
        "cooldown": "ℹ️ 冷卻中／已領取",
        "skipped": "⏭️ 非星期二跳過",
        "auth_error": "❌ Cookie 已失效",
        "transient_error": "❌ 本輪失敗，星期二後續輪次再試",
    }[status]


def outcome(result, ok, signin, weekly_status):
    return {
        "result": result,
        "ok": ok,
        "signin": signin,
        "weekly": weekly_short(weekly_status),
        "weekly_claimed": weekly_status == "claimed",
    }


def run_weekly_only(session):
    """只跑每週任務：結果一律通知，方便單獨驗證這條路。"""
    signin = "—（單跑未簽到）"
    try:
        status, note = run_weekly_task(session)
        print(f"每週任務（單跑）：{note}")
        icon = "✅" if status == "claimed" else "ℹ️"
        send_discord_msg(f"{icon} **APK.TW 每週任務單跑結果**\n{note}")
        return outcome(f"{icon} 每週任務單跑：{note}", True, signin, status)
    except AuthError as e:
        send_discord_msg(f"❌ **APK.TW 每週任務單跑失敗：Cookie 已失效**\n{e}")
        return outcome(
            f"❌ 每週任務單跑：Cookie 已失效（{e}）", False, signin, "auth_error"
        )
    except TransientError as e:
        send_discord_msg(f"❌ **APK.TW 每週任務單跑失敗**\n{e}")
        return outcome(
            f"❌ 每週任務單跑失敗（{e}）", False, signin, "transient_error"
        )


def main():
    session = make_session()
    if weekly_only_enabled():
        print("單跑模式：只檢查每週任務，不簽到")
        return run_weekly_only(session)
    signin_ok = True
    try:
        signin_note, attempts = run_signin(session)
        print(f"簽到完成：{signin_note}（第 {attempts} 次嘗試）")
        send_success_once("✅ **APK.TW 簽到成功**")
        signin_result = f"✅ {signin_note}"
    except AuthError as e:
        signin_ok = False
        signin_result = f"❌ Cookie 已失效（{e}）"
        send_discord_msg(f"❌ **APK.TW 簽到失敗：Cookie 已失效**\n{e}")
    except TransientError as e:
        signin_ok = False
        signin_result = f"❌ 簽到失敗（重試 {SIGNIN_ATTEMPTS} 次仍失敗：{e}）"
        send_discord_msg(f"❌ **APK.TW 簽到失敗**（重試 {SIGNIN_ATTEMPTS} 次）\n{e}")
    # 每週任務只在星期二檢查；簽到失敗也要跑，免得整週漏領
    if not weekly_due():
        weekly_note = "每週任務非星期二，本輪跳過"
        print(weekly_note)
        return outcome(
            f"{signin_result}；{weekly_note}", signin_ok, signin_result, "skipped"
        )
    try:
        weekly_status, weekly_note = run_weekly_task(session)
        print(f"每週任務：{weekly_note}")
        if weekly_status == "claimed":
            send_discord_msg("✅ **APK.TW 每週積分已領取**")
    except AuthError as e:
        weekly_status = "auth_error"
        weekly_note = f"每週任務登入問題（{e}）"
        if signin_ok:
            send_discord_msg(f"⚠️ **APK.TW 簽到成功，但每週任務遇到登入問題**\n{e}")
    except TransientError as e:
        weekly_status = "transient_error"
        weekly_note = f"每週任務本輪失敗（{e}），星期二後續輪次再試"
        if signin_ok:
            send_discord_msg(f"⚠️ **APK.TW 簽到成功，但每週任務本輪失敗，星期二後續輪次再試**\n{e}")
    return outcome(
        f"{signin_result}；{weekly_note}", signin_ok, signin_result, weekly_status
    )


def format_output(out):
    """workflow 解析用的結果行：README／activity 分欄顯示靠這幾行。"""
    return "\n".join(
        [
            f"SIGNIN_RESULT={out['signin']}",
            f"WEEKLY_RESULT={out['weekly']}",
            f"WEEKLY_CLAIMED={1 if out['weekly_claimed'] else 0}",
            f"RESULT={out['result']}",
        ]
    )


if __name__ == "__main__":
    out = main()
    print(format_output(out))
    if not out["ok"]:
        sys.exit(1)
