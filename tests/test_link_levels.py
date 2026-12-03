"""链接管理按不同粒度归类（主域名 / 子域名 / 主机名 / 链接忽略参数）和「谁发过」。"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_link_guard as L  # noqa: E402
import link_guard  # noqa: E402


class LevelTests(unittest.TestCase):
    def setUp(self):
        self.h = h = L._H()
        now = int(time.time())
        h._lk_record("100", "1", "甲", h._lk_items("https://qun.qq.com/a?x=1"), now=now)
        h._lk_record("100", "2", "乙", h._lk_items("https://qun.qq.com/a?x=2"), "rule", reason="r", now=now)
        h._lk_record("200", "1", "甲", h._lk_items("https://docs.qq.com/b"), now=now)
        h._lk_record("200", "3", "丙", h._lk_items("https://a.b.qq.com/c"), now=now)
        h._lk_record("200", "4", "丁", h._lk_items("https://evil.com/z"), now=now)

    def keys(self, level, **kw):
        items, _total = self.h._lk_stats(level=level, **kw)
        return {i["key"]: i for i in items}

    def test_group_key(self):
        g = link_guard.group_key
        self.assertEqual(g("sub", "a.b.qq.com", "", "qq.com"), "b.qq.com")
        self.assertEqual(g("sub", "qq.com", "", "qq.com"), "qq.com")
        self.assertEqual(g("path", "qun.qq.com", "qun.qq.com/a/?x=1", "qq.com"), "qun.qq.com/a")
        self.assertEqual(link_guard.key_host("path", "qun.qq.com:8080/a"), "qun.qq.com")

    def test_levels(self):
        d = self.keys("domain")
        self.assertEqual((d["qq.com"]["total"], d["qq.com"]["users"], d["qq.com"]["hosts"]), (4, 3, 3))
        s = self.keys("sub")
        self.assertEqual(set(s), {"qun.qq.com", "docs.qq.com", "b.qq.com", "evil.com"})
        self.assertEqual(s["qun.qq.com"]["users"], 2)
        self.assertIn("a.b.qq.com", self.keys("host"))
        p = self.keys("path")
        self.assertEqual((p["qun.qq.com/a"]["total"], p["qun.qq.com/a"]["urls"]), (2, 2))   # 参数不同也归到一起
        by_user = self.h._lk_stats(level="sub", by="user")[0]
        self.assertEqual(len([i for i in by_user if i["key"] == "qun.qq.com"]), 2)

    def test_detail_children_and_senders(self):
        d = self.h._lk_detail("qq.com", level="domain")
        self.assertEqual(d["child_level"], "sub")
        self.assertEqual({c["key"] for c in d["children"]}, {"qun.qq.com", "docs.qq.com", "b.qq.com"})
        self.assertEqual([s["user_id"] for s in d["senders"]["items"]], ["1", "2", "3"])    # 甲发了 2 次排最前
        sub = self.h._lk_detail("qun.qq.com", level="sub")
        self.assertEqual((len(sub["urls"]), len(sub["sends"]), sub["domain"]), (2, 2, "qq.com"))
        path = self.h._lk_detail("qun.qq.com/a", level="path")
        self.assertEqual(path["senders"]["total"], 2)
        one = self.h._lk_senders(url_hash=sub["urls"][0]["url_hash"])
        self.assertEqual(one["total"], 1)
        self.assertTrue(one["url"].startswith("https://qun.qq.com/a?x="))
        only = self.h._lk_detail("qun.qq.com", level="sub", user_id="2")
        self.assertEqual([s["user_id"] for s in only["sends"]], ["2"])

    def test_state_by_level(self):
        self.h._lk_set_list("block_url", "qun.qq.com/a?x=1", True)
        self.assertEqual(self.keys("path")["qun.qq.com/a"]["state"], "partial")
        self.h._lk_set_list("block_domain", "qun.qq.com", True)
        self.assertEqual(self.keys("sub")["qun.qq.com"]["state"], "block")
        self.assertEqual(self.keys("domain")["qq.com"]["state"], "partial")


class TitleHistoryTests(unittest.TestCase):
    def test_card_title_filled_later_and_history(self):
        h = L._H()
        now = int(time.time())
        card = lambda title, desc="": [{"url": "https://x.cn/p", "title": title, "desc": desc, "source": ""}]
        h._lk_record("1", "9", "甲", h._lk_items("", card("", "只有描述")), now=now - 30)     # 收录时没标题
        d = h._lk_detail("x.cn")
        self.assertEqual((d["urls"][0]["card_title"], d["urls"][0]["titles"]), ("", []))
        h._lk_record("1", "9", "甲", h._lk_items("", card("第一版标题")), now=now - 20)          # 后来带上了
        h._lk_record("1", "8", "乙", h._lk_items("", card("")), now=now - 10)                  # 再来一次没标题：不清掉
        h._lk_record("1", "8", "乙", h._lk_items("", card("改过的标题")), now=now)
        h._lk_record("2", "7", "丙", h._lk_items("", card("改过的标题")), now=now)
        u = h._lk_detail("x.cn")["urls"][0]
        self.assertEqual((u["card_title"], u["card_desc"]), ("改过的标题", "只有描述"))
        self.assertEqual([(t["title"], t["times"]) for t in u["titles"]], [("改过的标题", 2), ("第一版标题", 1)])
        with h._storage._connect() as conn:
            conn.execute("DELETE FROM lk_sends")
            conn.commit()
        h._lk_clean(now + 10 ** 8)
        with h._storage._connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM lk_titles").fetchone()[0], 0)   # 链接清理时一起删


class FullUrlTests(unittest.TestCase):
    def test_full_url_level(self):
        h = L._H()
        now = int(time.time())
        for uid, link in (("1", "https://qun.qq.com/a?x=AbC"), ("2", "https://qun.qq.com/a?x=AbC"),
                          ("3", "https://qun.qq.com/a?x=2"), ("1", "https://Qun.QQ.com/a?x=2")):
            h._lk_record("100", uid, "", h._lk_items(link), now=now)
        items, total = h._lk_stats(level="url", sort="users")
        self.assertEqual(total, 2)                                         # 参数不同 = 不同链接；主机名大小写不算
        top = {i["key"]: i for i in items}["qun.qq.com/a?x=AbC"]
        self.assertEqual((top["key"], top["users"], top["total"]), ("qun.qq.com/a?x=AbC", 2, 2))   # 参数大小写保留
        self.assertEqual(top["url"], "https://qun.qq.com/a?x=AbC")
        d = h._lk_detail("qun.qq.com/a?x=AbC", level="url")
        self.assertEqual((len(d["urls"]), d["senders"]["total"], d["children"]), (1, 2, []))
        p = h._lk_detail("qun.qq.com/a", level="path")
        self.assertEqual((p["child_level"], {c["key"] for c in p["children"]}), ("url", {"qun.qq.com/a?x=AbC", "qun.qq.com/a?x=2"}))
        h._lk_set_list("block_url", "qun.qq.com/a?x=2", True)
        self.assertEqual({i["key"]: i["state"] for i in h._lk_stats(level="url")[0]}["qun.qq.com/a?x=2"], "block")


if __name__ == "__main__":
    unittest.main()
