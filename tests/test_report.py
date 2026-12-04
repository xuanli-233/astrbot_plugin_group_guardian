"""成员举报（report.py）：引用 + @机器人 举报、转发群里的辅助信息、回复指令处理、重复举报、限频。"""
import os
import sys
import types
import unittest
from collections import OrderedDict, deque

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _astrbot_stubs  # noqa: E402

_astrbot_stubs.install()
import report  # noqa: E402
from _sqlite_storage import SqliteConnectMixin  # noqa: E402

BOT, GROUP, FWD = "999", "100", "500"


class _Storage(SqliteConnectMixin):
    def __init__(self):
        self.logs = []

    def count_logs_filtered(self, user_id="", **kw):
        return len([l for l in self.logs if l["user_id"] == user_id])

    def list_logs(self, limit, offset, user_id="", **kw):
        return [l for l in self.logs if l["user_id"] == user_id][:limit]


class _Client:
    def __init__(self):
        self.calls = []
        self.mid = 9000
        self.msgs = {}
        self.forward_ok = True

    async def call(self, action, **kw):
        self.calls.append((action, kw))
        if action == "get_msg":
            m = self.msgs.get(str(kw["message_id"]))
            return (True, m, "") if m else (False, None, "没有这条消息")
        if action in ("send_group_msg", "send_group_forward_msg"):
            if action == "send_group_forward_msg" and not self.forward_ok:
                return False, None, "失败"
            self.mid += 1
            return True, {"message_id": self.mid}, ""
        if action == "get_group_member_info":
            lv = {"1": "12", "2": "30"}.get(str(kw["user_id"]), "0")
            return True, {"role": "member", "level": lv, "card": "", "nickname": "", "join_time": 1700000000}, ""
        return True, {}, ""


class _H(report.ReportMixin):
    def __init__(self, cfg=None):
        self.cfg = dict(cfg or {})
        self._storage = _Storage()
        self.client = _Client()
        self.ops, self.kicked, self.jobs = [], [], []
        self._user_black_set = set()
        self._user_white_set = {"8"}
        self.routes = {FWD: ["report"]}
        self.roles = {(GROUP, "7"): "admin"}
        self._ll_messages = OrderedDict()
        self.groups = {"1": [{"group_id": GROUP, "group_name": "测试群", "level": 0, "role": "member", "join_time": 1},
                             {"group_id": "200", "group_name": "二群", "level": 5, "role": "member", "join_time": 2}],
                       "2": [{"group_id": GROUP, "group_name": "测试群", "level": 0, "role": "admin", "join_time": 1}]}

    # ---- 宿主替身 ----
    def _cfg(self, key, default=None, group_id=None):
        return self.cfg.get(key, default)

    def _cfg_int(self, key, default=0, group_id=None):
        return int(self.cfg.get(key, default))

    @staticmethod
    def _get_raw_event(event):
        return event.raw_event

    @staticmethod
    def _safe_int(v, d=0):
        try:
            return int(v)
        except (TypeError, ValueError):
            return d

    async def _get_client(self, event=None):
        return self.client

    async def _get_bot_uin(self, client):
        return int(BOT)

    async def _call_group_api_result(self, client, action, name="", **kw):
        return await client.call(action, **kw)

    async def _call_group_api(self, client, action, name="", **kw):
        ok, _d, err = await client.call(action, **kw)
        return ok, err

    def _blacklist_feature_ready(self, gid):
        return gid != FWD

    def _br_targets(self, kind, rg=None):
        return [g for g, kinds in self.routes.items() if kind in kinds]

    def _backup_targets(self, kind, source=""):
        return [int(g) for g in self._br_targets(kind) if g != str(source)]

    def _is_backup_group(self, gid):
        return str(gid) in self.routes

    def _is_blacklist_exempt(self, uid):
        return uid in self._user_white_set or uid == BOT

    def _dir_member_role(self, gid, uid):
        return self.roles.get((gid, uid), "member")

    def _dir(self):
        return {"groups": {GROUP: {"group_name": "测试群"}, "200": {"group_name": "二群"}}}

    def _dir_learn_info(self, gid, uid, info):
        for g in self.groups.get(uid, []):
            if g["group_id"] == gid:
                g["level"] = int(info["level"])

    def _mbr_groups(self, uid):
        return [dict(g) for g in self.groups.get(uid, [])]

    @staticmethod
    def _ll_summarize(message, raw=""):
        return "".join(s["data"].get("text", "") for s in message if s.get("type") == "text") if isinstance(message, list) else str(message)

    def _record_op(self, action, **kw):
        self.ops.append((action, kw))

    async def _is_plugin_admin(self, event):
        return False

    async def _get_member_role(self, event, gid, uid):
        return self.roles.get((gid, uid), "member")

    async def _kick_targets_in_group(self, client, gid, targets, block, log=None):
        self.kicked.append((gid, list(targets), log))
        return {"kicked": list(targets), "failed": {}, "absent": 0, "skipped": ""}

    async def _bq_kick_job(self, client, targets, block, **kw):
        self.jobs.append((list(targets), kw))
        self._user_black_set.update(targets)
        return {"id": 3, "title": kw.get("title"), "items": 1}, "", {"blacklisted": 1}

    def _bq_created_text(self, job):
        return f"已创建批量任务 #{job['id']}"


def _event(gid, uid, segs, mid="1"):
    raw = {"post_type": "message", "message_type": "group", "group_id": int(gid), "user_id": int(uid),
           "self_id": int(BOT), "sender": {"user_id": int(uid), "card": f"成员{uid}"}, "message": segs}
    return types.SimpleNamespace(raw_event=raw, message_obj=types.SimpleNamespace(message_id=mid))


def reply(mid):
    return {"type": "reply", "data": {"id": str(mid)}}


def at(qq):
    return {"type": "at", "data": {"qq": str(qq)}}


def tx(t):
    return {"type": "text", "data": {"text": t}}


class ReportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.h = h = _H({"report_ack_seconds": 0})
        h.client.msgs["555"] = {"message_id": 555, "time": 1733300000, "sender": {"user_id": 1, "card": "广告哥"},
                                "message": [tx("加v看福利 vx123")]}
        h._storage.logs = [{"user_id": "1", "ts": 1733000000, "group_id": "200", "action": "撤回", "reason": "关键词「加v」"}]
        h._ll_messages[("200", "1")] = deque([{"id": "41", "ts": 1733200000, "text": "二群里的一条"}], maxlen=10)
        h._ll_messages[(GROUP, "1")] = deque([{"id": "555", "ts": 1733300000, "text": "加v看福利 vx123"}], maxlen=10)

    async def report(self, uid="2", text=" 发广告", mid="1"):
        return await self.h._rp_handle(_event(GROUP, uid, [reply(555), at(1), at(BOT), tx(text)], mid))

    def sent_texts(self, group=None):
        return [kw["message"][-1]["data"]["text"] for a, kw in self.h.client.calls
                if a == "send_group_msg" and (group is None or str(kw["group_id"]) == str(group))]

    def forward_nodes(self):
        fw = [kw for a, kw in self.h.client.calls if a == "send_group_forward_msg"]
        return fw[-1]["messages"]

    async def test_report_forwarded_with_decision_info(self):
        self.assertEqual(await self.report(), "")
        actions = [a for a, kw in self.h.client.calls if a.startswith("send_group") and str(kw["group_id"]) == FWD]
        self.assertEqual(actions, ["send_group_forward_msg", "send_group_msg"])      # 先合并转发详情，再发简短提示
        nodes = self.forward_nodes()
        self.assertEqual(nodes[1], {"type": "node", "data": {"id": "555"}})          # 第二个节点是原消息
        texts = [n["data"]["content"][0]["data"]["text"] for n in nodes if "content" in n["data"]]
        detail = "\n".join(texts)
        for part in ("[成员举报 #1] 详情", "测试群（100）", "理由：发广告", "【被举报人】广告哥（1）", "共在 2 个管理的群（重复进群）",
                     "★ 测试群（100） · 等级 12", "二群（200） · 等级 5", "违规记录：共 1 条", "关键词「加v」",
                     "最近 1 条消息", "[二群] 二群里的一条", "【举报人】成员2（2）", "等级 30 · 管理员"):
            self.assertIn(part, detail)
        self.assertEqual(len(texts), 4)                                             # 概要 / 被举报人 / 最近消息 / 举报人
        self.assertNotIn("加v看福利", texts[2])                                     # 被举报的那条不重复列
        prompt = self.sent_texts(FWD)[0]
        for part in ("🚩 成员举报 #1（测试群）", "被举报：广告哥（1） · 共在 2 个群 · 违规记录 1 条", "举报人：成员2 · 理由：发广告",
                     "内容：加v看福利 vx123", "回复本条处理"):
            self.assertIn(part, prompt)
        self.assertLess(len(prompt), 300)
        self.assertIn("已收到举报", self.sent_texts(GROUP)[0])
        r = self.h._rp_get(1)
        self.assertEqual((r["target_id"], r["message_id"], r["reason"], len(r["reporters"])), ("1", "555", "发广告", 1))
        self.assertEqual(self.h.ops[0][0], "成员举报")

    async def test_duplicate_report_counts_once(self):
        await self.report("2")
        await self.report("3", "")
        await self.report("3", "")
        self.assertEqual(len(self.h._rp_list()["items"]), 1)
        self.assertEqual(len(self.h._rp_get(1)["reporters"]), 2)
        self.assertEqual(len([t for t in self.sent_texts(FWD) if "又有人举报" in t]), 1)

    async def test_not_handled_cases(self):
        h = self.h
        self.assertIsNone(await h._rp_handle(_event(GROUP, "2", [reply(555), tx("哈哈")])))      # 没 @机器人
        self.assertIsNone(await h._rp_handle(_event(GROUP, "2", [at(BOT), tx("你好")])))         # 没引用
        self.assertIsNone(await h._rp_handle(_event(GROUP, "2", [reply(555), at(BOT), tx("全群拉黑 广告")])))
        h.routes = {}
        self.assertIsNone(await self.report())                                                  # 没有转发群收
        h.routes = {FWD: ["report"]}
        h.cfg["report_enabled"] = False
        self.assertIsNone(await self.report())

    async def test_cannot_report_admin_self_or_missing(self):
        h = self.h
        h.client.msgs["556"] = {"message_id": 556, "sender": {"user_id": 7}, "message": [tx("管理员说话")]}
        await h._rp_handle(_event(GROUP, "2", [reply(556), at(BOT)]))
        await h._rp_handle(_event(GROUP, "1", [reply(555), at(BOT)]))
        await h._rp_handle(_event(GROUP, "2", [reply(404), at(BOT)]))
        acks = self.sent_texts(GROUP)
        self.assertIn("不能举报", acks[0])
        self.assertIn("不能举报自己", acks[1])
        self.assertIn("没找到", acks[2])
        self.assertEqual(h._rp_list()["items"], [])

    async def test_missing_msg_falls_back_to_local_record(self):
        self.h.client.msgs.clear()
        await self.report()
        self.assertEqual(self.h._rp_get(1)["target_id"], "1")

    async def test_throttle(self):
        for i in range(report.RP_USER_MAX + 1):
            self.h.client.msgs[str(600 + i)] = {"message_id": 600 + i, "sender": {"user_id": 1}, "message": [tx(f"广告{i}")]}
            await self.h._rp_handle(_event(GROUP, "2", [reply(600 + i), at(BOT)]))
        self.assertEqual(len(self.h._rp_list()["items"]), report.RP_USER_MAX)
        self.assertIn("太频繁", self.sent_texts(GROUP)[-1])

    async def fwd_reply(self, text, uid="3", target_mid=None):
        if target_mid is None:
            target_mid = self._notice_mid()
        return await self.h._rp_handle(_event(FWD, uid, [reply(target_mid), at(BOT), tx(text)]))

    def _notice_mid(self):
        with self.h._storage._connect() as c:
            return c.execute("SELECT message_id FROM report_msgs WHERE group_id=? ORDER BY message_id DESC", (FWD,)).fetchone()[0]

    async def test_forward_group_commands(self):
        await self.report()
        mids = []
        with self.h._storage._connect() as c:
            mids = [r[0] for r in c.execute("SELECT message_id FROM report_msgs WHERE group_id=?", (FWD,))]
        self.assertEqual(len(mids), 2)                  # 合并转发 + 文字通知都能回复
        self.assertIsNone(await self.fwd_reply("这人真烦"))   # 普通聊天不管
        out = await self.fwd_reply("踢")
        self.assertIn("已由 3 处理：踢出", out)
        self.assertEqual(self.h.kicked[0][:2], (GROUP, ["1"]))
        self.assertIn(("delete_msg", {"message_id": 555}), self.h.client.calls)
        out = await self.fwd_reply("拉黑发广告引流", target_mid=mids[0])
        self.assertIn("全群拉黑", out)
        self.assertIn("发广告引流", self.h.jobs[0][1]["reason"])
        self.assertEqual(self.h._rp_get(1)["state"], "block")
        self.assertIn("已经拉黑", await self.fwd_reply("踢"))
        self.assertEqual(len(self.h.kicked), 1)

    async def test_admin_only(self):
        await self.report()
        self.h.cfg["report_handle_admin_only"] = True
        self.assertIn("只有", await self.fwd_reply("拉黑"))
        self.h.roles[(FWD, "3")] = "admin"
        self.assertIn("全群拉黑", await self.fwd_reply("拉黑"))

    async def test_ignore_and_reopen(self):
        await self.report()
        self.assertIn("误报", await self.fwd_reply("忽略"))
        self.assertEqual(self.h._rp_list()["open"], 0)
        await self.h._rp_apply(None, 1, "", operator="web", source="WebUI")
        self.assertEqual(self.h._rp_list()["open"], 1)

    async def test_forward_fallback(self):
        orig_call = self.h.client.call

        async def by_id_fails(action, **kw):          # 按 ID 引用失败 → 用内容拼节点
            if action == "send_group_forward_msg" and "id" in kw["messages"][1]["data"]:
                return False, None, "找不到消息"
            return await orig_call(action, **kw)
        self.h.client.call = by_id_fails
        await self.report()
        fw = [kw for a, kw in self.h.client.calls if a == "send_group_forward_msg"]
        self.assertEqual(len(fw), 1)
        self.assertEqual(fw[0]["messages"][1]["data"]["content"][0]["data"]["text"], "加v看福利 vx123")
        self.assertIn("🚩 成员举报", self.sent_texts(FWD)[0])

    async def test_forward_unavailable_sends_full_text(self):
        self.h.client.forward_ok = False
        await self.report()
        self.assertEqual(len([a for a, _ in self.h.client.calls if a == "send_group_forward_msg"]), 3)
        text = self.sent_texts(FWD)[0]
        for part in ("被举报的消息：加v看福利", "【被举报人】广告哥（1）", "[二群] 二群里的一条", "【举报人】成员2（2）", "回复这条消息处理"):
            self.assertIn(part, text)

    def test_parse_cq_string(self):
        rid, ats, text = report.ReportMixin._rp_parse({"message": f"[CQ:reply,id=55][CQ:at,qq={BOT}] 广告"})
        self.assertEqual((rid, ats, text), ("55", [BOT], "广告"))


if __name__ == "__main__":
    unittest.main()
