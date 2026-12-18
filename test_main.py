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
    def test_ajax_then_blank_verify_is_success(self):
        # 齊原版判定：確認頁空白算成功
        s = Fake([Resp(LOGGED), Resp(AJAX_OK), Resp("")])
        s.pages[2].text = ""
        self.assertEqual(m.attempt_signin(s), "簽到成功")

    def test_verify_page_signed_text(self):
        s = Fake([Resp(LOGGED), Resp(WEIRD), Resp(SIGNED)])
        self.assertEqual(m.attempt_signin(s), "今日已簽到")

    def test_blank_verify_page_is_success(self):
        # 齊原版判定：確認頁回空白頁算簽到成功
        s = Fake([Resp(LOGGED), Resp(WEIRD), Resp("")])
        s.pages[2].text = ""
        self.assertEqual(m.attempt_signin(s), "簽到成功")

    def test_button_disappeared_is_success(self):
        # 齊原版判定：確認頁按鈕消失算簽到成功
        s = Fake([Resp(LOGGED), Resp(WEIRD), Resp(WEIRD)])
        self.assertEqual(m.attempt_signin(s), "簽到成功")

    def test_button_still_there_is_transient(self):
        s = Fake([Resp(LOGGED), Resp(WEIRD), Resp(BUTTON_PAGE)])
        with self.assertRaises(m.TransientError):
            m.attempt_signin(s)

    def test_cf_then_success_on_retry(self):
        s = Fake([Resp(CF), Resp(LOGGED), Resp(AJAX_OK), Resp(SIGNED)])
        note, attempt = m.run_signin(s, sleep=lambda x: None)
        self.assertEqual((note, attempt), ("今日已簽到", 2))

    def test_weekly_only_tuesday(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        tue = datetime(2026, 12, 15, 10, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        wed = datetime(2026, 12, 16, 10, 0, tzinfo=ZoneInfo("Asia/Taipei"))
        self.assertTrue(m.weekly_due(tue))
        self.assertFalse(m.weekly_due(wed))


if __name__ == "__main__":
    unittest.main()
