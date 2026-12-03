"""关联账号提醒（assoc.py）：被拉黑的人发过的完全相同的链接 / 码 / 小程序还有谁发过。"""
import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _astrbot_stubs  # noqa: E402

_astrbot_stubs.install()
import assoc  # noqa: E402
from _sqlite_storage import SqliteConnectMixin  # noqa: E402


class _Storage(SqliteConnectMixin):
    pass


class _H(assoc.AssocMixin):
    def __init__(self, cfg=None):
        self.cfg = dict(cfg or {})
        self._storage = _Storage()
        self._user_black_set = {"1"}
        self.ops, self.sent = [], []
        with self._storage._connect() as c:
            c.execute("CREATE TABLE lk_sends (id INTEGER PRIMARY KEY, ts INTEGER, group_id TEXT, user_id TEXT, user_name TEXT, url_hash TEXT, host TEXT, form TEXT DEFAULT 'text')")
            c.execute("CREATE TABLE lk_urls (url_hash TEXT PRIMARY KEY, url TEXT, host TEXT, url_key TEXT)")
            c.execute("CREATE TABLE code_user_stats (user_id TEXT, code_hash TEXT, group_id TEXT, code_text TEXT, user_name TEXT, total INTEGER, last_ts INTEGER)")
            c.execute("CREATE TABLE mp_sends (id INTEGER PRIMARY KEY, ts INTEGER, group_id TEXT, user_id TEXT, user_name TEXT, app_key TEXT, content_hash TEXT)")
            c.execute("CREATE TABLE mp_apps (app_key TEXT PRIMARY KEY, name TEXT)")
            c.execute("CREATE TABLE mp_contents (content_hash TEXT PRIMARY KEY, title TEXT, content TEXT)")
            c.executemany("INSERT INTO lk_urls VALUES(?,?,?,?)", [
                ("u1", "https://ad.cn/p?id=7", "ad.cn", "ad.cn/p?id=7"), ("u2", "https://ad.cn/p?id=8", "ad.cn", "ad.cn/p?id=8"),
                ("u3", "https://qq.com/ok", "qq.com", "qq.com/ok")])
            c.executemany("INSERT INTO lk_sends(ts, group_id, user_id, user_name, url_hash, host) VALUES(1,?,?,?,?,?)", [
                ("100", "1", "大号", "u1", "ad.cn"), ("200", "2", "小号A", "u1", "ad.cn"), ("300", "3", "小号B", "u1", "ad.cn"),
                ("100", "4", "别人", "u2", "ad.cn"),                       # 参数不同：不算完全相同
                ("100", "1", "大号", "u3", "qq.com"), ("100", "5", "路人", "u3", "qq.com")])   # 白名单域名
            c.executemany("INSERT INTO code_user_stats VALUES(?,?,?,?,?,?,?)", [
                ("1", "c1", "100", "https://u.wechat.com/x", "大号", 1, 1), ("2", "c1", "200", "https://u.wechat.com/x", "小号A", 2, 1),
                ("6", "c1", "200", "https://u.wechat.com/x", "管理员", 1, 1)])
            c.execute("INSERT INTO mp_apps VALUES('wx1', '微店')")
            c.execute("INSERT INTO mp_contents VALUES('m1', '19.9 拼团', '')")
            c.executemany("INSERT INTO mp_sends(ts, group_id, user_id, user_name, app_key, content_hash) VALUES(1,?,?,?,?,?)", [
                ("100", "1", "大号", "wx1", "m1"), ("300", "3", "小号B", "wx1", "m1")])
            c.commit()

    def _cfg(self, key, default=True, group_id=None):
        return self.cfg.get(key, default)

    def _cfg_int(self, key, default=0, group_id=None):
        return int(self.cfg.get(key, default))

    def _lk_check(self, item):
        return ("allow", "qq.com") if item["host"] == "qq.com" else ("", "")

    def _is_blacklist_exempt(self, uid):
        return uid == "6"

    def _record_op(self, action, **kw):
        self.ops.append((action, kw))

    def _backup_targets(self, kind, group_id, rule_group=None):
        return [900]

    async def _get_client(self, event=None):
        return object()

    async def _call_group_api_result(self, client, action, name="", **kw):
        self.sent.append(kw["message"][0]["data"]["text"])
        return True, {}, ""


class AssocTests(unittest.TestCase):
    def test_find_exact_matches(self):
        h = _H()
        d = h._as_find("1")
        rel = {r["user_id"]: r for r in d["related"]}
        self.assertEqual(set(rel), {"2", "3", "6"})                 # 4 的链接参数不同、5 是白名单域名
        self.assertEqual(len(rel["2"]["shared"]), 2)               # 同一个链接 + 同一个码
        self.assertEqual({s["kind"] for s in rel["3"]["shared"]}, {"link", "miniapp"})
        self.assertTrue(rel["6"]["protected"])
        self.assertEqual(d["related"][0]["user_id"], "2")          # 共同内容多的在前
        h.cfg["assoc_max_share"] = 2                                # 同一链接还有 2 人发过：超过上限时跳过
        self.assertNotIn("link", {i["kind"] for i in h._as_find("1")["items"] if len(i["users"]) > 2})

    def test_blacklist_triggers_alert(self):
        h = _H()
        assoc.AS_DELAY = 0

        async def go():
            h._as_on_blacklisted("1", "发广告")
            h._as_on_blacklisted("3", "发广告")                    # 同一批：3 不算「还没拉黑」
            await h._as_task
        asyncio.run(go())
        alerts = h._as_alerts()
        self.assertEqual(alerts["open"], 2)
        one = next(a for a in alerts["items"] if a["user_id"] == "1")
        self.assertEqual([r["user_id"] for r in one["data"]["related"]], ["2"])   # 6 是豁免，3 同批已拉黑
        self.assertTrue(h.sent and "关联账号提醒" in h.sent[0])
        self.assertEqual(h.ops[0][0], "关联账号提醒")
        self.assertEqual(h._as_handle(one["id"], "done"), "")
        self.assertEqual(h._as_alerts()["open"], 1)
        self.assertIn("不存在", h._as_handle(9999, "done"))

    def test_disabled(self):
        h = _H({"assoc_alert_enabled": False})
        h._as_on_blacklisted("1", "x")
        self.assertFalse(getattr(h, "_as_pending", None))


if __name__ == "__main__":
    unittest.main()
