"""apktwsign 判定邏輯測試（不連網，Fake session 餵固定頁面）。"""

import unittest

import main as m


class Resp:
    def __init__(self, text, url="https://apk.tw/x", status=200):
        self.text = text + " " * 200
        self.url = url
        self.status_code = status


class Fake:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def get(self, url, timeout=30):
        self.calls.append(url)
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        if page.url == "https://apk.tw/x":
            page.url = url
        return page


LOGGED = (
    '<html><title>個人頁</title>退出 '
    '<a href="plugin.php?id=dsu_amupper:pper&formhash=abc123">簽到</a></html>'
)
BUTTON_PAGE = (
    '<html><title>簽到</title>退出 '
    '<a id="my_amupper" href="plugin.php?id=dsu_amupper:pper">簽到</a></html>'
)
SIGNED = "<html><title>簽到</title>退出 您已經簽到</html>"
AJAX_OK = "<root><![CDATA[簽到成功，獲得積分]]></root>"
AJAX_ALREADY = "<root><![CDATA[您已經簽到]]></root>"
WEIRD = "<html><title>錯誤</title>something</html>"
CF = "<html><title>Just a moment...</title>challenge-platform</html>"
LOGIN = '<html><title>登錄</title><input type="password"></html>'


class SigninEvidenceTest(unittest.TestCase):
    def test_ajax_success_evidence(self):
        s = Fake([Resp(LOGGED), Resp(AJAX_OK)])
        self.assertEqual(m.attempt_signin(s), "簽到成功")

    def test_ajax_already_signed(self):
        s = Fake([Resp(LOGGED), Resp(AJAX_ALREADY)])
        self.assertEqual(m.attempt_signin(s), "今日已簽到")

    def test_verify_page_signed_text(self):
        s = Fake([Resp(LOGGED), Resp(WEIRD), Resp(SIGNED)])
        self.assertEqual(m.attempt_signin(s), "今日已簽到")

    def test_blank_verify_page_is_transient_not_success(self):
        # fetch 對 <100 字元回應丟 TransientError（空白頁），不再判成功
        s = Fake([Resp(LOGGED), Resp(WEIRD), Resp("")])
        # Resp 補了 200 空白，改用真正短回應
        s.pages[2].text = ""
        with self.assertRaises(m.TransientError):
            m.attempt_signin(s)

    def test_button_disappeared_without_evidence_is_transient(self):
        s = Fake([Resp(LOGGED), Resp(WEIRD), Resp(WEIRD)])
        with self.assertRaises(m.TransientError):
            m.attempt_signin(s)

    def test_button_still_there_is_transient(self):
        s = Fake([Resp(LOGGED), Resp(WEIRD), Resp(BUTTON_PAGE)])
        with self.assertRaises(m.TransientError):
            m.attempt_signin(s)

    def test_sign_request_login_page_is_auth(self):
        s = Fake([Resp(LOGGED), Resp(LOGIN)])
        with self.assertRaises(m.AuthError):
            m.attempt_signin(s)

    def test_cf_then_success_on_retry(self):
        s = Fake([Resp(CF), Resp(LOGGED), Resp(AJAX_OK)])
        note, attempt = m.run_signin(s, sleep=lambda x: None)
        self.assertEqual((note, attempt), ("簽到成功", 2))

    def test_weekly_only_tuesday(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        tue = datetime(2026, 12, 15, 10, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        wed = datetime(2026, 12, 16, 10, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        self.assertTrue(m.weekly_due(tue))
        self.assertFalse(m.weekly_due(wed))


if __name__ == "__main__":
    unittest.main()
