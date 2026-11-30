# -*- coding: utf-8 -*-
"""群名片 / 昵称打广告（二次开发新增）。

规则写在规则组的「名片 / 昵称」里（rule_groups.py：names，写法同关键词），匹配群里显示的名字：
有群名片看群名片，没有看昵称（别人的 QQ 昵称机器人改不了，但群名片优先显示，把名片改掉就盖住了广告昵称）。
比对前先整理名字（normalize_name）：全角转半角、转小写，去掉空格 / 符号 / 表情，「威 / 薇 / 微」当成 v，
连续 5 位以上的数字（含「①」「一二三」「壹贰叁」这类写法）统一成阿拉伯数字。规则里的普通文字和「=完全相同」
也按同样方法整理，所以「加 ｖ：①②③④⑤」和「加v12345」是一回事；re: 正则对原名字和整理后的名字都试。

什么时候检查（开关 name_guard_enabled，默认开；没有任何名片规则时什么也不做）：
  发言时      消息里带着发送者的群名片 / 昵称，命中按规则组的处理方式（可撤回这条消息、转发备份）
  改名片时    group_card 通知（协议端推送时）
  入群时      进群几秒后查一次成员资料（一次 get_group_member_info）
  刷新成员时  拉到某群成员列表后整群过一遍（抓只挂名片、不说话的号），只读缓存
页面上还可以按规则把所有群的缓存过一遍，先列出来，确认后再处理。

命中后（规则组的处理方式）：
  踢人（踢出本群 / 踢出并拉黑，按「踢谁」条件）——踢之前总是先把群名片改掉，再踢：
      「XXX 被移出群聊」的提示显示的是群名片，不改的话广告名字会再被展示一次
  没踢时：name_reset 把群名片改成 name_card（默认「名片已重置」，可用 {uid4} QQ 号后 4 位、{uid}），可同时禁言
  都没有 = 只提醒：发到勾选了「名片 / 昵称命中」的转发群
不处理：群主、管理员、插件管理员、白名单用户。同一个人在同一个群，非发言触发的处理 10 分钟内只做一次。
每次处理写操作记录「名片违规处理」和违规记录，记下原来的名字。
"""
import asyncio
import re
import time
import unicodedata
from typing import Dict, List, Optional, Tuple

from astrbot.api import logger

NM_DEFAULT_CARD = "名片已重置"
NM_COOLDOWN = 600            # 非发言触发：同一个人同一个群 10 分钟内只处理一次
NM_SCAN_GAP = 1.5            # 扫描命中多人时，每处理一个隔多久（改名片 / 踢人有频率限制）
NM_SCAN_MAX = 50             # 一次刷新最多自动处理多少人，其余等下次
NM_JOIN_DELAY = 3
NM_PREVIEW_MAX = 500
_NUM_MAP = str.maketrans("〇零一二三四五六七八九两壹贰叁肆伍陆柒捌玖", "00123456789" "2" "123456789")
_NUM_RUN = re.compile(r"[0-9〇零一二三四五六七八九两壹贰叁肆伍陆柒捌玖]{5,}")
_V_CHARS = str.maketrans({"威": "v", "薇": "v", "微": "v", "溦": "v"})


def normalize_name(value) -> str:
    """名字整理成便于比对的样子（见文件头）。"""
    t = unicodedata.normalize("NFKC", str(value or "")).casefold()
    t = t.translate(_V_CHARS)
    t = _NUM_RUN.sub(lambda m: m.group(0).translate(_NUM_MAP), t)
    return "".join(ch for ch in t if unicodedata.category(ch)[0] in "LN")


class NameGuardMixin:
    # ------------------------------------------------------------------
    # 基础
    # ------------------------------------------------------------------
    @staticmethod
    def _nm_normalize(value) -> str:
        return normalize_name(value)

    def _nm_has_rules(self) -> bool:
        lister = getattr(self, "_rg_list", None)
        active = getattr(self, "_rg_active", None)
        if not callable(lister) or not (callable(active) and active()):
            return False
        try:
            return any(g["enabled"] and g.get("_names") for g in lister())
        except Exception:
            return False

    def _nm_enabled(self, group_id: str = "") -> bool:
        if not self._cfg("name_guard_enabled", True, group_id=group_id or None):
            return False
        is_backup = getattr(self, "_is_backup_group", None)
        if group_id and callable(is_backup) and is_backup(group_id):
            return False
        return self._nm_has_rules()

    @staticmethod
    def _nm_display(card: str, nickname: str) -> Tuple[str, str]:
        """群里显示的名字 → (名字, card / nickname)。"""
        card = str(card or "").strip()
        return (card, "card") if card else (str(nickname or "").strip(), "nickname")

    def _nm_protected(self, user_id: str, role: str = "") -> str:
        """不处理的原因（空 = 可以处理）。"""
        if role in ("owner", "admin"):
            return "群主 / 管理员"
        exempt = getattr(self, "_is_blacklist_exempt", None)
        if callable(exempt) and exempt(user_id):
            return "插件管理员 / 白名单用户"
        return ""

    def _nm_cooldown(self, group_id: str, user_id: str, touch: bool = True) -> bool:
        """True = 刚处理过，这次跳过。"""
        store = getattr(self, "_nm_recent", None)
        if store is None:
            store = self._nm_recent = {}
        now = time.time()
        key = (str(group_id), str(user_id))
        if now - store.get(key, 0) < NM_COOLDOWN:
            return True
        if touch:
            store[key] = now
            if len(store) > 5000:
                for k in [k for k, ts in store.items() if now - ts >= NM_COOLDOWN]:
                    store.pop(k, None)
        return False

    @staticmethod
    def _nm_card_text(action: dict, user_id: str) -> str:
        tpl = str(action.get("name_card") or "").strip() or NM_DEFAULT_CARD
        uid = str(user_id)
        return tpl.replace("{uid4}", uid[-4:]).replace("{uid}", uid)[:60]

    @staticmethod
    def _nm_label(which: str) -> str:
        return "群名片" if which == "card" else "昵称"

    # ------------------------------------------------------------------
    # 处理
    # ------------------------------------------------------------------
    async def _nm_reset_card(self, client, group_id: str, user_id: str, action: dict) -> Tuple[bool, str]:
        """把群名片改成干净的名字。返回 (成功?, 失败原因)。"""
        card = self._nm_card_text(action, user_id)
        try:
            ok, _data, err = await self._call_group_api_result(
                client, "set_group_card", "重置群名片", group_id=self._safe_int(group_id, 0),
                user_id=self._safe_int(user_id, 0), card=card)
        except Exception as e:
            ok, err = False, f"{type(e).__name__}: {e}"
        if ok:
            upsert = getattr(self, "_dir_upsert_member", None)
            if callable(upsert):
                try:
                    upsert(str(group_id), str(user_id), card=card)
                except Exception:
                    pass
        return bool(ok), str(err or "")

    async def _nm_before_kick(self, client, group_id: str, user_id: str, action: dict) -> str:
        """因名字被踢：先改群名片再踢（keyword_guard._hg_kick_client 调用）。返回说明。"""
        ok, err = await self._nm_reset_card(client, group_id, user_id, action)
        if ok:
            await asyncio.sleep(1)   # 等 QQ 那边更新名片，再踢，「被移出群聊」才显示新名字
            return "踢前已改名片"
        return f"踢前改名片失败（{err or '未知原因'}），照常踢"

    async def _nm_check_message(self, event, group_id: str, user_id: str, user_name: str) -> Tuple[bool, Optional[str]]:
        """发言时检查发送者的名字 → (已处理?, 群内提示)。"""
        if not self._nm_enabled(group_id):
            return False, None
        raw = self._get_raw_event(event) if hasattr(self, "_get_raw_event") else None
        sender = (raw or {}).get("sender") if isinstance(raw, dict) else None
        if not isinstance(sender, dict):
            return False, None
        name, which = self._nm_display(sender.get("card"), sender.get("nickname"))
        if not name or self._nm_protected(user_id, str(sender.get("role") or "")):
            return False, None
        group, rule = self._rg_match_name(name, group_id)
        if not group:
            return False, None
        action = dict(self._rg_action(group), _name_hit=True)
        reason = f"{self._nm_label(which)}违规: {name[:40]}（规则 {rule}）"
        text = str(getattr(event, "message_str", "") or "")
        notice = await self._execute_hit_action(event, group_id, user_id, user_name, text,
                                                reason, kind="name", extra_text=f"{self._nm_label(which)}：{name}",
                                                action=action)
        return True, notice

    async def _nm_handle(self, client, group_id: str, user_id: str, card: str, nickname: str, trigger: str,
                         role: str = "") -> Optional[str]:
        """没有消息的场合（改名片 / 入群 / 扫描）：命中就处理 → 处理结果；没命中 / 不处理返回 None。"""
        group_id, user_id = str(group_id), str(user_id)
        if not client or not self._nm_enabled(group_id):
            return None
        name, which = self._nm_display(card, nickname)
        if not name or self._nm_protected(user_id, role):
            return None
        group, rule = self._rg_match_name(name, group_id)
        if not group or self._nm_cooldown(group_id, user_id):
            return None
        action = dict(self._rg_action(group), _name_hit=True)
        reason = f"{self._nm_label(which)}违规: {name[:40]}（规则 {rule}）（{group['name']}）"
        parts, notes = [], []
        kicked = ""
        if action.get("kick") and callable(getattr(self, "_hg_kick_client", None)):
            try:
                kicked, note = await self._hg_kick_client(client, group_id, user_id, action, reason)
            except Exception as e:
                kicked, note = "", f"踢人出错：{type(e).__name__}"
            if kicked:
                parts.append(kicked)
            if note:
                notes.append(note)
        if not kicked:
            if action.get("name_reset"):
                ok, err = await self._nm_reset_card(client, group_id, user_id, action)
                parts.append("重置名片" if ok else "重置名片失败")
                if not ok and err:
                    notes.append(f"改名片失败：{err}")
            if action.get("mute"):
                seconds = int(action.get("mute_minutes", 30) or 30) * 60
                try:
                    ok, _d, err = await self._call_group_api_result(
                        client, "set_group_ban", "禁言", group_id=self._safe_int(group_id, 0),
                        user_id=self._safe_int(user_id, 0), duration=seconds)
                except Exception as e:
                    ok, err = False, str(e)
                if ok:
                    parts.append("禁言")
                    if hasattr(self, "_schedule_unban"):
                        self._schedule_unban(group_id, user_id, seconds)
                elif err:
                    notes.append(f"禁言失败：{err}")
        result = "+".join(parts) or "仅提醒"
        full_reason = reason + (f"；{'；'.join(notes)}" if notes else "")
        sent = await self._nm_notify(client, group_id, user_id, name, which, full_reason, result, trigger,
                                     group.get("id"))
        if sent:
            result += "+已抄送"
        self._record_op("名片违规处理", source="自动", group_id=group_id, target=user_id, reason=full_reason,
                        result=result, detail=f"触发：{trigger}；原{self._nm_label(which)}：{name}")
        log = getattr(self, "_log_moderation", None)
        if callable(log):
            try:
                log(group_id, user_id, name, f"[{trigger}] {self._nm_label(which)}：{name}", result, full_reason, [])
            except Exception as e:
                logger.debug(f"[GroupMgr] 写名片违规记录失败: {e}")
        logger.info(f"[GroupMgr] {full_reason}: {user_id} in {group_id}（{trigger}）-> {result}")
        return result

    async def _nm_notify(self, client, group_id: str, user_id: str, name: str, which: str, reason: str,
                         result: str, trigger: str, rule_group=None) -> bool:
        """没有消息可以转发时，发一段文字到收「名片 / 昵称命中」的转发群。"""
        if not self._cfg("backup_enabled", True):
            return False
        targets = self._backup_targets("name", group_id, rule_group) if hasattr(self, "_backup_targets") else []
        if not targets:
            return False
        text = (f"[名片 / 昵称违规]\n来源群：{group_id}\n成员：{user_id}\n原{self._nm_label(which)}：{name}\n"
                f"发现于：{trigger}\n原因：{reason}\n处理：{result}\n时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")
        sent = False
        for target in targets:
            try:
                ok, _d, _e = await self._call_group_api_result(client, "send_group_msg", "发送提醒", group_id=target,
                                                               message=[{"type": "text", "data": {"text": text}}])
                sent = sent or bool(ok)
            except Exception as e:
                logger.debug(f"[GroupMgr] 名片违规提醒发到 {target} 失败: {e}")
        return sent

    # ------------------------------------------------------------------
    # 触发：改名片 / 入群 / 刷新成员
    # ------------------------------------------------------------------
    async def _nm_on_card_change(self, event, group_id: str, user_id: str, card_new: str) -> None:
        if not self._nm_enabled(group_id):
            return
        client = await self._get_client(event)
        cached = getattr(self, "_dir_cached_member", None)
        member = (cached(group_id, user_id) if callable(cached) else None) or {}
        await self._nm_handle(client, group_id, user_id, card_new, member.get("nickname", ""), "改群名片",
                              role=str(member.get("role") or ""))

    async def _nm_on_join(self, event, group_id: str, user_id: str) -> None:
        if not self._nm_enabled(group_id):
            return
        await asyncio.sleep(NM_JOIN_DELAY)
        client = await self._get_client(event)
        if not client:
            return
        try:
            ok, info, _err = await self._call_group_api_result(
                client, "get_group_member_info", "查询新成员", group_id=self._safe_int(group_id, 0),
                user_id=self._safe_int(user_id, 0), no_cache=True)
        except Exception as e:
            logger.debug(f"[GroupMgr] 查询新成员 {user_id} 失败: {e}")
            return
        if not ok or not isinstance(info, dict):
            return
        await self._nm_handle(client, group_id, user_id, info.get("card", ""), info.get("nickname", ""), "入群",
                              role=str(info.get("role") or "member"))

    def _nm_hits_in(self, group_id: str, members: Dict[str, dict]) -> List[dict]:
        bot = str(getattr(self, "_bot_uin_cache", 0) or "")
        hits = []
        for uid, m in (members or {}).items():
            if uid == bot or self._nm_protected(uid, str(m.get("role") or "")):
                continue
            name, which = self._nm_display(m.get("card"), m.get("nickname"))
            if not name:
                continue
            group, rule = self._rg_match_name(name, group_id)
            if group:
                hits.append({"group_id": str(group_id), "user_id": uid, "name": name, "which": which,
                             "card": m.get("card", ""), "nickname": m.get("nickname", ""), "role": m.get("role", ""),
                             "rule_group": group["name"], "rule": rule, "action": self._nm_action_text(group)})
        return hits

    def _nm_action_text(self, group: dict) -> str:
        a = group["action"]
        parts = []
        if a.get("kick"):
            cond = self._rg_kick_cond_text(a) if callable(getattr(self, "_rg_kick_cond_text", None)) else ""
            parts.append(("先改名片再" + ("踢出并拉黑" if a["kick"] == "block" else "踢出本群"))
                         + (f"（{cond}）" if cond and "不看条件" not in cond else ""))
        if a.get("name_reset"):
            parts.append(("否则" if a.get("kick") else "") + "重置名片")
        if a.get("mute"):
            parts.append("禁言")
        return "，".join(parts) or "只提醒"

    def _nm_scan_schedule(self, client, group_id: str, members: Dict[str, dict], trigger: str = "") -> None:
        """刷新到某群成员后：整群过一遍，命中的在后台逐个处理。"""
        if not self._nm_enabled(group_id):
            return
        hits = [h for h in self._nm_hits_in(group_id, members) if not self._nm_cooldown(group_id, h["user_id"], touch=False)]
        if hits:
            self._nm_spawn(self._nm_process(client, hits[:NM_SCAN_MAX], trigger or "刷新群成员"))

    async def _nm_process(self, client, hits: List[dict], trigger: str) -> List[dict]:
        out = []
        for i, h in enumerate(hits):
            if i:
                await asyncio.sleep(NM_SCAN_GAP)
            try:
                res = await self._nm_handle(client, h["group_id"], h["user_id"], h.get("card", ""), h.get("nickname", ""),
                                            trigger, role=h.get("role", ""))
            except Exception as e:
                logger.warning(f"[GroupMgr] 处理名片违规 {h['user_id']} 出错: {e}")
                res = f"出错：{type(e).__name__}"
            out.append(dict(h, result=res or "跳过（刚处理过或已不命中）"))
        return out

    def _nm_spawn(self, coro) -> None:
        tasks = getattr(self, "_nm_tasks", None)
        if tasks is None:
            tasks = self._nm_tasks = set()
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            return
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    # ------------------------------------------------------------------
    # WebUI：按规则检查所有群（只列出），确认后处理
    # ------------------------------------------------------------------
    def _nm_preview(self) -> dict:
        state = self._dir()
        allowed = getattr(self, "_group_id_allowed", lambda _g: True)
        is_backup = getattr(self, "_is_backup_group", lambda _g: False)
        hits: List[dict] = []
        cached = 0
        for gid, members in state["members"].items():
            if not allowed(gid) or is_backup(gid):
                continue
            cached += 1
            for h in self._nm_hits_in(gid, members):
                h["group_name"] = (state["groups"].get(gid) or {}).get("group_name", "")
                hits.append(h)
        hits.sort(key=lambda h: (h["user_id"], h["group_id"]))
        return {"items": hits[:NM_PREVIEW_MAX], "total": len(hits), "groups_cached": cached,
                "groups_total": len(state["groups"]), "enabled": bool(self._cfg("name_guard_enabled", True)),
                "has_rules": self._nm_has_rules()}

    async def _nm_apply(self, client, items: List[dict], source: str = "WebUI", operator: str = "") -> int:
        """页面上确认处理：按当前缓存重新核对一遍（名字可能已经改了），在后台逐个处理。返回排队的人次。"""
        state = self._dir()
        want = {(str(i.get("group_id")), str(i.get("user_id"))) for i in items if isinstance(i, dict)}
        hits = []
        for gid, members in state["members"].items():
            picked = {uid: m for uid, m in members.items() if (gid, uid) in want}
            if picked:
                hits.extend(self._nm_hits_in(gid, picked))
        for h in hits:   # 手动处理不受 10 分钟冷却限制
            getattr(self, "_nm_recent", {}).pop((h["group_id"], h["user_id"]), None)
        if hits:
            self._record_op("名片违规扫描", source=source, operator=operator,
                            detail=f"手动处理 {len(hits)} 人次：" + "、".join(f"{h['user_id']}@{h['group_id']}" for h in hits[:20]))
            self._nm_spawn(self._nm_process(client, hits, f"{source}手动扫描"))
        return len(hits)
