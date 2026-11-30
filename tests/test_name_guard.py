"""群名片 / 昵称打广告（name_guard.py）：整理名字、匹配、发言时 / 没有消息时的处理、先改名片再踢。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_auto_kick as K  # noqa: E402  （先装好 astrbot 桩）
import name_guard  # noqa: E402

GID, UID = K.GID, K.UID


class _N(name_guard.NameGuardMixin, K._H):
    def __init__(self, card="", nickname="", role="member", **kw):
        super().__init__(**kw)
        self.sender = {"user_id": int(UID), "card": card, "nickname": nickname, "role": role}
        self.calls = []
        self.recalls = 0

    def _get_raw_event(self, event):
        return {"sender": self.sender}

    async def _call_group_api_result(self, client, action, name="", **kw):
        self.calls.append((action, kw))
        if action == "get_group_member_info":
            return True, {"card": self.sender["card"], "nickname": self.sender["nickname"], "role": "member"}, ""
        return True, {}, ""

    async def _kick_targets_in_group(self, client, group_id, targets, block, assume_present=False, log=None):
        self.calls.append(("kick", {"user_id": targets[0]}))
        return await super()._kick_targets_in_group(client, group_id, targets, block, assume_present, log)

    async def _recall_msg(self, event, msg_id):
        self.recalls += 1
        return True

    def _backup_targets(self, kind, group_id, rule_group=None):
        return []

    def name_group(self, **action):
        base = {"recall": True, "mute": False, "mute_minutes": 30, "kick": "", "kick_days": 0}
        base.update(action)
        saved, err, _ = self._rg_save({"name": "名片广告", "names": ["加v", "re:\\d{6,}"], "action": base})
        assert not err, err
        return saved


class NormalizeTests(unittest.TestCase):
    def test_normalize(self):
        n = name_guard.normalize_name
        self.assertEqual(n("加 ｖ：①②③④⑤⑥"), "加v123456")
        self.assertEqual(n("加V 一二三四五六"), "加v123456")
        self.assertEqual(n("小薇 Q群：壹贰叁肆伍陆柒"), "小vq群1234567")
        self.assertEqual(n("一二三"), "一二三")            # 不到 5 位的中文数字不换
        self.assertEqual(n("正常昵称😊~"), "正常昵称")

    def test_match(self):
        h = _N()
        h.name_group()
        self.assertEqual(h._rg_match_name("加 Ｖ 看资料", GID)[1], "加v")
        self.assertEqual(h._rg_match_name("咨询①②③④⑤⑥⑦", GID)[1], "re:\\d{6,}")   # 正则也试整理后的名字
        self.assertEqual(h._rg_match_name("张三", GID), (None, None))
        out = h._rg_test(name="加 微 信")
        self.assertEqual((out["name"]["group"], out["name_normalized"]), ("名片广告", "加v信"))


class MessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_kick_renames_card_first(self):
        h = _N(card="加v 123", join_days=1)
        h.name_group(kick="block", kick_days=7, name_card="违规{uid4}")
        handled, _notice = await h._nm_check_message(K._Event(), GID, UID, "荒")
        await h.drain()
        self.assertTrue(handled)
        order = [c[0] for c in h.calls]
        self.assertLess(order.index("set_group_card"), order.index("kick"))      # 先改名片再踢
        card = dict(h.calls[order.index("set_group_card")][1])["card"]
        self.assertEqual(card, "违规" + UID[-4:])
        self.assertEqual(h.recalls, 1)
        self.assertIn("踢前已改名片", h.kicks[0][4]["reason"] + h.ops[-1][1]["reason"])
        self.assertEqual(h.ops[-1][0], "名片违规撤回")

    async def test_not_kicked_resets_card(self):
        h = _N(nickname="加V领资料", join_days=400)        # 没有群名片：看昵称
        h.name_group(kick="kick", kick_days=7, mute=True)
        handled, _ = await h._nm_check_message(K._Event(), GID, UID, "荒")
        self.assertTrue(handled)
        self.assertEqual([c[0] for c in h.calls].count("kick"), 0)                # 老成员不满足踢人条件
        self.assertIn("重置名片", h.ops[-1][1]["result"])
        self.assertEqual(dict(h.calls[-1][1]).get("card") or dict(h.calls[0][1]).get("card"), name_guard.NM_DEFAULT_CARD)

    async def test_skips(self):
        h = _N(card="加v 123", role="admin")
        h.name_group()
        self.assertEqual(await h._nm_check_message(K._Event(), GID, UID, "荒"), (False, None))
        h = _N(card="张三", nickname="加v123")                                      # 群名片干净：广告昵称被盖住了，不管
        h.name_group()
        self.assertEqual(await h._nm_check_message(K._Event(), GID, UID, "荒"), (False, None))
        h = _N(card="加v 123")
        h._cfg = lambda key, default=True, group_id=None: False if key == "name_guard_enabled" else default
        h.name_group()
        self.assertEqual(await h._nm_check_message(K._Event(), GID, UID, "荒"), (False, None))


class OfflineTests(unittest.IsolatedAsyncioTestCase):
    async def test_card_change_reset_and_cooldown(self):
        h = _N(join_days=400)
        h.name_group(mute=True, mute_minutes=10)
        res = await h._nm_handle(object(), GID, UID, "加v 看主页", "", "改群名片")
        self.assertEqual(res, "重置名片+禁言")
        self.assertEqual([c[0] for c in h.calls], ["set_group_card", "set_group_ban"])
        self.assertEqual(h.ops[-1][0], "名片违规处理")
        self.assertIn("原群名片：加v 看主页", h.ops[-1][1]["detail"])
        self.assertIsNone(await h._nm_handle(object(), GID, UID, "加v 看主页", "", "改群名片"))   # 10 分钟内不重复

    async def test_join_kicks_after_rename(self):
        h = _N(nickname="加v领取", join_days=0)
        h.name_group(kick="block", kick_days=7)
        name_guard.NM_JOIN_DELAY = 0
        await h._nm_on_join(K._Event(), GID, UID)
        await h.drain()
        order = [c[0] for c in h.calls]
        self.assertEqual(order[:3], ["get_group_member_info", "set_group_card", "kick"])
        self.assertEqual(h.blacklist[0][0], UID)

    def test_preview_hits(self):
        h = _N()
        h.name_group(kick="kick")
        hits = h._nm_hits_in(GID, {"1": {"card": "加v 1", "nickname": "", "role": "member"},
                                   "2": {"card": "", "nickname": "张三", "role": "member"},
                                   "3": {"card": "加v", "nickname": "", "role": "owner"}})
        self.assertEqual([x["user_id"] for x in hits], ["1"])
        self.assertIn("先改名片再踢出本群", hits[0]["action"])


if __name__ == "__main__":
    unittest.main()
