# -*- coding: utf-8 -*-
"""关键词撤回 + 葵花码 / OCR 识别结果过滤（最小化插件，二次开发新增）。

在消息审核流水线中、内置规则审核之前执行（moderation._handle_message 调用 _run_hit_guards）：
  1. 消息正文（含合并转发内容）匹配 keyword_rules；
  2. 图片交给葵花码识别器，识别内容匹配 wxcode_regex_rules；
  3. 图片交给 OCR 识别器（local_ocr_driver，默认关），识别文字再匹配 keyword_rules
     （先按行匹配，没命中再把各行连起来匹配一次，见 _hg_ocr）。
任一命中 → 先备份 / 转发到指定群 → 撤回 →（可选）禁言、群内提示 → 记审核日志 → 结束本条消息。

有规则组（rule_groups.py）时：关键词 / 码内容规则 / 小程序都按规则组匹配，命中组的处理方式（禁言时长、群内提示）
生效；上面的 keyword_rules、wxcode_regex_rules 只在没有规则组（单独测试本模块）时使用。

规则写法（keyword_rules）：
  普通文本        包含即命中（不区分大小写）
  =文本           整条消息（去首尾空白）与之完全相同才命中
  re:正则         正则搜索（不区分大小写）
wxcode_regex_rules 每条都按正则处理（同样不区分大小写）。
正则长度上限 REGEX_MAX_LEN，含嵌套量词（如 (a+)+）的正则会被跳过，防止灾难性回溯。
"""
import asyncio
import re
import time
from typing import List, Optional, Tuple

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

try:  # 实时日志进度（live_log.py）
    from .live_log import live_detail, live_set, live_stage
except ImportError:
    try:
        from live_log import live_detail, live_set, live_stage
    except ImportError:
        def live_set(*_a, **_k):
            return None

        def live_stage(*_a, **_k):
            return None

        def live_detail(*_a, **_k):
            return None


class KeywordGuardMixin:
    REGEX_MAX_LEN = 300
    MATCH_TEXT_MAX = 8000
    _NESTED_QUANTIFIER = re.compile(r"\([^()]*[+*][^()]*\)\s*[+*{]")

    # ------------------------------------------------------------------
    # 规则解析
    # ------------------------------------------------------------------
    @staticmethod
    def _rule_list(value) -> List[str]:
        if value is None:
            return []
        if isinstance(value, str):
            value = value.replace("\r", "\n").split("\n")
        if not isinstance(value, (list, tuple)):
            value = [value]
        return [str(v).strip() for v in value if str(v).strip()]

    def _compile_regex_rule(self, pattern: str) -> Optional["re.Pattern"]:
        if not pattern or len(pattern) > self.REGEX_MAX_LEN:
            logger.warning(f"[GroupMgr] 正则规则过长或为空，已跳过: {pattern[:40]}")
            return None
        if self._NESTED_QUANTIFIER.search(pattern):
            logger.warning(f"[GroupMgr] 正则规则含嵌套量词（可能导致卡死），已跳过: {pattern}")
            return None
        try:
            return re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            logger.warning(f"[GroupMgr] 正则规则无效，已跳过: {pattern} ({e})")
            return None

    def _compiled_rules(self, config_key: str, regex_only: bool = False) -> list:
        """[(kind, 原始规则, 匹配值)]，kind 为 contains / exact / regex。按规则内容缓存。"""
        raw = tuple(self._rule_list(self.config.get(config_key, [])))
        cache = getattr(self, "_keyword_rule_cache", None)
        if cache is None:
            cache = self._keyword_rule_cache = {}
        hit = cache.get(config_key)
        if hit and hit[0] == raw and hit[1] == regex_only:
            return hit[2]
        compiled = self._compile_rule_list(raw, regex_only)
        cache[config_key] = (raw, regex_only, compiled)
        return compiled

    def _compile_rule_list(self, raw, regex_only: bool = False) -> list:
        """一组规则原文 → [(kind, 原始规则, 匹配值)]（规则组也用它）。"""
        compiled = []
        for rule in raw:
            if regex_only or rule.lower().startswith("re:"):
                pattern = rule[3:].strip() if rule.lower().startswith("re:") else rule
                regex = self._compile_regex_rule(pattern)
                if regex is not None:
                    compiled.append(("regex", rule, regex))
            elif rule.startswith("="):
                exact = rule[1:].strip().casefold()
                if exact:
                    compiled.append(("exact", rule, exact))
            else:
                compiled.append(("contains", rule, rule.casefold()))
        return compiled

    def _match_compiled(self, text: str, compiled: list, first: bool = True):
        """在编译好的规则里匹配。first=True 返回第一条命中的规则原文（没有返回 None），否则返回全部命中。"""
        hits = []
        if not text:
            return None if first else hits
        text = str(text)[: self.MATCH_TEXT_MAX]
        folded = text.casefold()
        stripped = folded.strip()
        for kind, rule, value in compiled:
            if ((kind == "contains" and value in folded)
                    or (kind == "exact" and stripped == value)
                    or (kind == "regex" and value.search(text))):
                if first:
                    return rule
                hits.append(rule)
        return None if first else hits

    def _validate_rule(self, rule: str, regex_only: bool = False) -> str:
        """校验单条规则，返回错误说明；合法返回空串。WebUI 保存规则前调用。"""
        rule = str(rule or "").strip()
        if not rule:
            return "规则为空"
        if regex_only or rule.lower().startswith("re:"):
            pattern = rule[3:].strip() if rule.lower().startswith("re:") else rule
            if not pattern:
                return "正则为空"
            if len(pattern) > self.REGEX_MAX_LEN:
                return f"正则过长（上限 {self.REGEX_MAX_LEN} 字符）"
            if self._NESTED_QUANTIFIER.search(pattern):
                return "含嵌套量词（如 (a+)+），可能导致卡死，请改写"
            try:
                re.compile(pattern, re.IGNORECASE)
            except re.error as e:
                return f"正则写法有误：{e}"
            return ""
        if rule.startswith("=") and not rule[1:].strip():
            return "精确匹配的内容为空"
        return ""

    def _match_all_rules(self, text: str, config_key: str, regex_only: bool = False,
                         rules: Optional[List[str]] = None) -> List[str]:
        """返回所有命中的规则原文（WebUI 测试用）。rules 不为空时测试这组规则而不读配置。"""
        if not text:
            return []
        if rules is not None:
            # 用临时键测试未保存的规则，不改动真实配置
            temp_key = f"__rule_test__{config_key}"
            self.config[temp_key] = list(rules)
            try:
                return self._match_all_rules(text, temp_key, regex_only)
            finally:
                self.config.pop(temp_key, None)
        text = str(text)[: self.MATCH_TEXT_MAX]
        folded = text.casefold()
        stripped = folded.strip()
        hits = []
        for kind, rule, value in self._compiled_rules(config_key, regex_only):
            if ((kind == "contains" and value in folded)
                    or (kind == "exact" and stripped == value)
                    or (kind == "regex" and value.search(text))):
                hits.append(rule)
        return hits

    def _match_rules(self, text: str, config_key: str, regex_only: bool = False) -> Optional[str]:
        """返回第一条命中的规则原文；未命中返回 None。"""
        if not text:
            return None
        text = str(text)[: self.MATCH_TEXT_MAX]
        folded = text.casefold()
        stripped = folded.strip()
        for kind, rule, value in self._compiled_rules(config_key, regex_only):
            if kind == "contains" and value in folded:
                return rule
            if kind == "exact" and stripped == value:
                return rule
            if kind == "regex" and value.search(text):
                return rule
        return None

    # ------------------------------------------------------------------
    # 命中处理
    # ------------------------------------------------------------------
    HIT_THROTTLE_SECONDS = 60

    def _hit_throttled(self, kind: str, group_id: str, user_id: str) -> bool:
        """同一个人连续命中时，群内提示 / 禁言 / 警告 HIT_THROTTLE_SECONDS 秒内只做一次（撤回照常每条都做）。

        返回 True = 本次应跳过；False = 本次执行并开始计时。
        """
        store = getattr(self, "_hit_throttle", None)
        if store is None:
            store = self._hit_throttle = {}
        now = time.time()
        key = (kind, str(group_id), str(user_id))
        if now - store.get(key, 0) < self.HIT_THROTTLE_SECONDS:
            return True
        store[key] = now
        if len(store) > 5000:
            for k in [k for k, t in store.items() if now - t >= self.HIT_THROTTLE_SECONDS]:
                store.pop(k, None)
        return False

    async def _execute_hit_action(self, event: AstrMessageEvent, group_id: str, user_id: str,
                                  user_name: str, text: str, reason: str,
                                  kind: str = "keyword", extra_text: str = "",
                                  image_urls: list = None, action: Optional[dict] = None) -> Optional[str]:
        """备份 → 撤回 →（可选）禁言 → 记日志。返回要发到群里的提示（未开启提示时为 None）。

        action：命中的规则组的处理方式（rule_groups.py）；不传时用默认组的（码黑名单、码超限、解不出的码等），
        没有规则组（单独测试本模块）时用原配置 hit_mute_enabled / hit_notice_enabled。

        规则组关掉「撤回」（action.recall = False）时只抄送到转发群提醒，消息留在群里，不发群内提示
        （提示文字写的是「已撤回」）；禁言、踢人照规则组设置。只看传进来的 action：不传 action 的
        （码黑名单、码超限、解不出的码、已拉黑的链接）总是撤回。处理结果里不出现「撤回」二字，
        这样审核统计不会把它算成拦截；self._last_hit_notify 告诉调用方这次是「只提醒」。
        """
        recall_on = not (action and action.get("recall", True) is False)
        if action is None and callable(getattr(self, "_rg_default_action", None)):
            try:
                action = self._rg_default_action()
            except Exception as e:
                logger.debug(f"[GroupMgr] 读取默认规则组失败: {e}")
        if action:
            mute_on = bool(action.get("mute"))
            duration = int(action.get("mute_minutes", 30) or 30) * 60
            notice_on = bool(action.get("notice"))
            template = action.get("notice_template") or self._cfg_str(
                "hit_notice_template", "[群管] {name} 的消息含违规内容，已撤回", group_id=group_id)
            if action.get("group") and kind != "code_limit":
                reason = f"{reason}（{action['group']}）"
        else:
            mute_on = bool(self._cfg("hit_mute_enabled", False, group_id=group_id))
            duration = self._cfg_int("moderation_ban_duration", 1800, group_id=group_id)
            notice_on = bool(self._cfg("hit_notice_enabled", False, group_id=group_id))
            template = self._cfg_str("hit_notice_template", "[群管] {name} 的消息含违规内容，已撤回", group_id=group_id)
        self._last_hit_reason = reason
        self._last_hit_notify = not recall_on
        # 转发群可以只订阅部分规则组：码超限不属于任何规则组，不按规则组筛选
        rule_group = action.get("group_id") if action and kind != "code_limit" else None
        backed_up = await self._backup_message(
            event, group_id, user_id, user_name, reason, extra_text=extra_text,
            kind="keyword" if kind == "groupcard" else kind,   # 群名片命中归到「关键词命中」这一类转发
            **({} if recall_on else {"notify_only": True}),
            **({"rule_group": rule_group} if rule_group else {}),
        )
        recalled = False
        if recall_on:
            msg_id = self._event_message_id(event)
            recall_result = await self._recall_msg(event, msg_id) if msg_id else None
            recalled = recall_result is True

        # 规则组设了「命中后踢人」：只踢符合条件的人（见 _hg_kick_check），踢了就不用再禁言
        kicked, kick_note = "", ""
        if action and action.get("kick"):
            try:
                kicked, kick_note = await self._hg_kick(event, group_id, user_id, action, reason)
            except Exception as e:
                kick_note = f"踢人出错：{type(e).__name__}"
                logger.warning(f"[GroupMgr] 命中后踢人出错({group_id}/{user_id}): {e}")
            if kicked:
                mute_on = False

        # 群名片 / 昵称违规（name_guard.py）：没踢的话把群名片改成干净的名字
        name_reset = ""
        if kind == "name" and action and not kicked and action.get("name_reset") \
                and callable(getattr(self, "_nm_reset_card", None)):
            client = await self._get_client(event)
            if client:
                ok, err = await self._nm_reset_card(client, group_id, user_id, action)
                name_reset = "重置名片" if ok else "重置名片失败"
                if not ok and err:
                    kick_note = f"{kick_note}；改名片失败：{err}" if kick_note else f"改名片失败：{err}"

        muted = False
        if mute_on and not self._hit_throttled("mute", group_id, user_id):
            muted = await self._mute_member(event, duration)
            if muted and hasattr(self, "_schedule_unban"):
                self._schedule_unban(group_id, user_id, duration)

        if recall_on:
            parts = ["撤回" if recalled else "命中（撤回失败）"]
        else:
            parts = ["仅提醒"]
        if muted:
            parts.append("禁言")
        if kicked:
            parts.append(kicked)
        if name_reset:
            parts.append(name_reset)
        if backed_up:
            parts.append("已备份" if recall_on else "已抄送")
        elif not recall_on:
            parts.append("没有抄送成功")   # 没有收这类内容的转发群，或发送失败
        if kick_note:
            reason = f"{reason}；{kick_note}"
        action = "+".join(parts)
        live_set("hit", action, reason)
        logger.info(f"[GroupMgr] {reason}: {user_name}({user_id}) in {group_id} -> {action}")
        op = {"wxcode": "葵花码撤回", "code_limit": "码发送超限撤回", "miniapp": "小程序撤回",
              "link": "链接撤回", "groupcard": "群名片撤回", "name": "名片违规撤回"}.get(kind, "关键词撤回")
        self._record_op(
            op if recall_on else op[:-2] + "提醒",
            source="自动", group_id=group_id,
            target=user_id, reason=reason, result=action,
            detail=(f"{user_name}：" if user_name else "") + (text or "")[:200]
            + (f"｜{extra_text[:200]}" if extra_text else ""),
        )
        log_text = text if not extra_text else f"{text}\n{extra_text}"
        self._log_moderation(group_id, user_id, user_name, log_text, action, reason, image_urls or [])
        event.stop_event()

        if recalled and notice_on and not self._hit_throttled("notice", group_id, user_id):
            return (template.replace("{name}", user_name or user_id)
                    .replace("{uid}", user_id).replace("{group}", group_id))
        return None

    # ------------------------------------------------------------------
    # 命中后踢人（规则组的 kick / kick_days）
    # ------------------------------------------------------------------
    async def _hg_join_days(self, client, group_id: str, user_id: str) -> Optional[float]:
        """这个人进群多少天了；不知道入群时间返回 None。先查本地成员缓存，没有再问一次协议端。"""
        join_time = 0
        cached = getattr(self, "_dir_cached_member", None)
        if callable(cached):
            try:
                join_time = int((cached(group_id, user_id) or {}).get("join_time") or 0)
            except Exception:
                join_time = 0
        if not join_time and client is not None and callable(getattr(self, "_call_group_api_result", None)):
            try:
                ok, info, _err = await self._call_group_api_result(
                    client, "get_group_member_info", "查询入群时间",
                    group_id=self._safe_int(group_id, 0), user_id=self._safe_int(user_id, 0), no_cache=True)
                if ok and isinstance(info, dict):
                    join_time = int(info.get("join_time") or 0)
            except Exception as e:
                logger.debug(f"[GroupMgr] 查询入群时间失败({group_id}/{user_id}): {e}")
        if join_time <= 0:
            return None
        return max(0.0, (time.time() - join_time) / 86400)

    def _hg_user_groups(self, user_id: str) -> int:
        """这个人在几个管理的群里（群成员缓存，备份群不算）。"""
        find = getattr(self, "_dir_find_user", None)
        if not callable(find):
            return 0
        is_backup = getattr(self, "_is_backup_group", None)
        try:
            return len([g for g in find(user_id) if not (callable(is_backup) and is_backup(g["group_id"]))])
        except Exception:
            return 0

    async def _hg_max_level(self, client, group_id: str, user_id: str) -> Optional[int]:
        """这个人在所有管理的群里最高的群等级（群成员缓存，备份群不算）；都不知道时问一次本群的协议端，仍不知道返回 None。"""
        best = 0
        groups = getattr(self, "_mbr_groups", None)
        if callable(groups):
            is_backup = getattr(self, "_is_backup_group", None)
            try:
                for g in groups(str(user_id)):
                    if not (callable(is_backup) and is_backup(g["group_id"])):
                        best = max(best, int(g.get("level") or 0))
            except Exception:
                best = 0
        if not best and client is not None and callable(getattr(self, "_call_group_api_result", None)):
            try:
                ok, info, _err = await self._call_group_api_result(
                    client, "get_group_member_info", "查询群等级",
                    group_id=self._safe_int(group_id, 0), user_id=self._safe_int(user_id, 0), no_cache=True)
                if ok and isinstance(info, dict):
                    lvl = getattr(self, "_dir_level", None)
                    best = lvl(info.get("level")) if callable(lvl) else self._safe_int(info.get("level"), 0)
            except Exception:
                best = 0
        return best or None

    def _hg_leave_counts(self, user_id: str) -> Tuple[int, int]:
        """(被踢次数, 主动退群次数)，退群记录里所有群合计。"""
        summary = getattr(self, "_ll_user_summary", None)
        if not callable(summary):
            return 0, 0
        try:
            s = summary(user_id)
            return int(s.get("kicks", 0) or 0), int(s.get("leaves", 0) or 0)
        except Exception:
            return 0, 0

    async def _hg_kick_eval(self, client, group_id: str, user_id: str, action: dict) -> Tuple[bool, str]:
        """按规则组的「踢谁」条件判断 → (踢不踢, 说明)。说明：踢时写满足了哪几项，不踢时写为什么。

        条件（都是 0 = 不看）：入群不满 kick_days 天、在 ≥ kick_groups 个群、被踢过 ≥ kick_kicked 次、
        主动退群 ≥ kick_left 次、所有群最高等级低于 kick_level 级；kick_match = any 满足任意一项 / all 全部满足。一项都没填 = 命中就踢。
        入群时间查不到的，「入群天数」这一项算不满足（宁可不踢）。
        """
        exempt = getattr(self, "_is_blacklist_exempt", None)
        if callable(exempt) and exempt(user_id):
            return False, "插件管理员 / 白名单用户，不踢"
        results = []          # (满足?, 说明)
        days_limit = int(action.get("kick_days", 0) or 0)
        if days_limit > 0:
            days = await self._hg_join_days(client, group_id, user_id)
            if days is None:
                results.append((False, "不知道入群时间"))
            else:
                results.append((days <= days_limit, f"入群已 {int(days)} 天" + ("" if days <= days_limit else f"（超过 {days_limit} 天）")))
        need_groups = int(action.get("kick_groups", 0) or 0)
        if need_groups > 0:
            n = self._hg_user_groups(user_id)
            results.append((n >= need_groups, f"在 {n} 个群" + ("" if n >= need_groups else f"（不到 {need_groups} 个）")))
        level_limit = int(action.get("kick_level", 0) or 0)
        if level_limit > 0:
            level = await self._hg_max_level(client, group_id, user_id)
            if level is None:
                results.append((False, "不知道群等级"))
            else:
                results.append((level < level_limit, f"最高群等级 {level} 级"
                                + ("" if level < level_limit else f"（不低于 {level_limit} 级）")))
        need_kicked, need_left = int(action.get("kick_kicked", 0) or 0), int(action.get("kick_left", 0) or 0)
        if need_kicked > 0 or need_left > 0:
            kicked, left = self._hg_leave_counts(user_id)
            if need_kicked > 0:
                results.append((kicked >= need_kicked, f"被踢过 {kicked} 次" + ("" if kicked >= need_kicked else f"（不到 {need_kicked} 次）")))
            if need_left > 0:
                results.append((left >= need_left, f"主动退群 {left} 次" + ("" if left >= need_left else f"（不到 {need_left} 次）")))
        if not results:
            return True, ""
        if action.get("kick_match") == "all":
            ok = all(r[0] for r in results)
            return ok, "、".join(r[1] for r in results) if ok else "条件没有全部满足：" + "、".join(r[1] for r in results) + "，没有踢"
        ok = any(r[0] for r in results)
        return ok, "、".join(r[1] for r in results if r[0]) if ok else "条件都不满足：" + "、".join(r[1] for r in results) + "，没有踢"

    async def _hg_kick_check(self, client, group_id: str, user_id: str, action: dict) -> str:
        """这个人能不能自动踢 → 不能踢的原因（空 = 可以踢）。宁可不踢：拿不准就按禁言处理。"""
        ok, why = await self._hg_kick_eval(client, group_id, user_id, action)
        return "" if ok else why

    async def _hg_kick(self, event, group_id: str, user_id: str, action: dict, reason: str) -> Tuple[str, str]:
        """按规则组设置踢人 → (结果：踢出 / 踢出并拉黑 / 空, 说明)。

        block：先加入插件黑名单，在本群踢出并勾选「拒绝再次加群」，再在后台把他从其它管理的群里踢出。
        群主 / 管理员踢不了（_kick_targets_in_group 会跳过并记失败）。
        """
        if not callable(getattr(self, "_kick_targets_in_group", None)):
            return "", ""
        client = await self._get_client(event)
        if not client:
            return "", "没有可用的 QQ 连接，没有踢"
        return await self._hg_kick_client(client, group_id, user_id, action, reason)

    async def _hg_kick_client(self, client, group_id: str, user_id: str, action: dict, reason: str) -> Tuple[str, str]:
        """同 _hg_kick，传入 QQ 连接（改名片 / 入群 / 扫描这些没有消息的场合用）。

        action._name_hit：因群名片 / 昵称违规被踢——踢之前先把群名片改掉（name_guard._nm_before_kick），
        不然「XXX 被移出群聊」又把广告名字展示一次。
        """
        kicker = getattr(self, "_kick_targets_in_group", None)
        if not callable(kicker):
            return "", ""
        ok, why = await self._hg_kick_eval(client, group_id, user_id, action)
        if not ok:
            return "", why
        pre_note = ""
        if action.get("_name_hit") and callable(getattr(self, "_nm_before_kick", None)):
            pre_note = await self._nm_before_kick(client, group_id, user_id, action)
        block = action.get("kick") == "block"
        label = "踢出并拉黑" if block else "踢出"
        why_text = (f"命中规则自动{label}：{reason}" + (f"（{why}）" if why else ""))[:200]
        if block:
            self._add_user_blacklist(user_id, why_text, source="自动", group_id=group_id)
        log = {"source": "自动", "operator": "", "reason": why_text}
        result = await kicker(client, group_id, [str(user_id)], block, assume_present=True, log=log)
        if str(user_id) not in [str(u) for u in result.get("kicked", [])]:
            fail = result.get("skipped") or (result.get("failed") or {}).get(str(user_id)) or "踢人失败"
            return "", f"{label}失败：{fail}" + ("（已加入黑名单）" if block else "") + (f"；{pre_note}" if pre_note else "")
        if block and callable(getattr(self, "_kick_users_across_groups", None)):
            # 其它群放到后台：逐个群查成员、踢人，不拖住这条消息后面的处理
            tasks = getattr(self, "_hg_tasks", None)
            if tasks is None:
                tasks = self._hg_tasks = set()

            async def others():
                try:
                    groups, _err = await self._list_managed_groups(client)
                    rest = [g for g in groups if str(g) != str(group_id)]
                    if rest:
                        await self._kick_users_across_groups(client, [str(user_id)], True, groups=rest,
                                                             reason=why_text, source="自动")
                except Exception as e:
                    logger.warning(f"[GroupMgr] 在其它群踢出 {user_id} 出错: {e}")

            task = asyncio.create_task(others())
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        return label, pre_note

    # ------------------------------------------------------------------
    # 流水线入口
    # ------------------------------------------------------------------
    def _hg_rule_groups(self) -> bool:
        """是否使用规则组（rule_groups.py）。单独测试本模块、没有存储时用原配置。"""
        active = getattr(self, "_rg_active", None)
        return callable(active) and active()

    def _hg_text(self, text: str, group_id: str = "") -> Tuple[Optional[str], Optional[dict]]:
        """文字（消息 / OCR）→ (命中的规则, 处理方式)。"""
        if self._hg_rule_groups():
            group, rule = self._rg_match_text(text, group_id)
            return rule, self._rg_action(group)
        return self._match_rules(text, "keyword_rules"), None

    def _hg_ocr(self, texts: List[str], group_id: str = "") -> Tuple[Optional[str], Optional[dict]]:
        """OCR 识别出的各行文字 → (命中的规则, 处理方式)。

        先按行（换行分隔）匹配；没命中再把各行直接连起来匹配一次：图片里的字常被排版断成两行
        （「加微」/「信」），按行匹配会漏。
        """
        lines = [str(t).strip() for t in texts or [] if str(t or "").strip()]
        if not lines:
            return None, None
        rule, action = self._hg_text("\n".join(lines), group_id)
        if not rule and len(lines) > 1:
            rule, action = self._hg_text("".join(lines), group_id)
        return rule, action

    QR_LINK_PREFIX = "二维码里的链接已拉黑: "

    def _hg_code_links(self, text: str, group_id: str = "") -> List[dict]:
        """码内容里的链接（link_guard.extract_urls，带链接黑名单 / 白名单状态）。链接管理关着时为空。"""
        lk = getattr(self, "_lk_items", None)
        if not callable(lk) or not text or not self._cfg("link_guard_enabled", True, group_id=group_id):
            return []
        try:
            return lk(text)
        except Exception as e:
            logger.debug(f"[GroupMgr] 识别码内容里的链接失败: {e}")
            return []

    def _hg_code_link(self, text: str, group_id: str = "") -> Optional[str]:
        """码内容里有已拉黑的域名 / 链接 → 命中说明，否则 None。"""
        hit = next((i for i in self._hg_code_links(text, group_id) if i.get("state") == "block"), None)
        return f"{self.QR_LINK_PREFIX}{hit['url'][:120]}（名单 {hit['entry']}）" if hit else None

    def _hg_code_reason(self, rule: str, prefix: str) -> Tuple[str, str]:
        """码命中说明 → (撤回原因, 类别)。码里的链接命中链接黑名单算「链接命中」（转发群按链接命中这一类发）。"""
        if str(rule).startswith(self.QR_LINK_PREFIX):
            return rule, "link"
        return f"{prefix}{rule}", "wxcode"

    def _hg_record_qr_links(self, group_id: str, user_id: str, user_name: str, texts: List[str],
                            outcome: str, reason: str = "") -> None:
        """二维码里的链接记进链接管理（形式「二维码」），和消息文字里的链接一起统计。"""
        record = getattr(self, "_lk_record", None)
        if not callable(record) or not texts:
            return
        try:
            items, seen = [], set()
            for t in texts:
                for it in self._hg_code_links(t, group_id):
                    if it["key"] not in seen and len(items) < 10:
                        seen.add(it["key"])
                        it["form"] = "qrcode"
                        it["_text"] = t
                        items.append(it)
            for it in items:
                record(group_id, user_id, user_name, [it], outcome, reason=reason, text=it.pop("_text"))
        except Exception as e:
            logger.debug(f"[GroupMgr] 记录二维码里的链接失败: {e}")

    def _hg_code(self, text: str, group_id: str = "") -> Tuple[Optional[str], Optional[dict]]:
        """一个码的内容 → (命中说明, 处理方式)。白名单放行；已拉黑的码、码里有已拉黑的链接用默认组的处理方式（None）。"""
        t = str(text or "").strip()
        allowed = getattr(self, "_code_allowed", None)
        if not t or (callable(allowed) and allowed(t)):
            return None, None
        blocked = getattr(self, "_code_list_set", None)   # 只看全局码黑名单（=默认组）；拉黑到其它组的在规则组里匹配
        if callable(blocked) and t in blocked("block"):
            return "已拉黑的码", None
        link = self._hg_code_link(t, group_id)
        if link:
            return link, None
        if self._hg_rule_groups():
            group, rule = self._rg_match_code(t, group_id)
            return rule, self._rg_action(group)
        return self._match_rules(t, "wxcode_regex_rules", regex_only=True), None

    def _hg_first_code(self, texts: List[str], joined: str, group_id: str = "") -> Tuple[Optional[str], Optional[dict]]:
        """一条消息里所有码：逐个匹配，再把（白名单以外的）码拼起来整体匹配一次。"""
        for t in texts:
            rule, action = self._hg_code(t, group_id)
            if rule:
                return rule, action
        if not joined:
            return None, None
        if self._hg_rule_groups():
            group, rule = self._rg_match_code(joined, group_id)
            return rule, self._rg_action(group)
        return self._match_rules(joined, "wxcode_regex_rules", regex_only=True), None

    async def _run_hit_guards(self, event: AstrMessageEvent, group_id: str, user_id: str,
                              user_name: str, text: str, image_urls: list,
                              mp_items: Optional[list] = None) -> Tuple[bool, Optional[str]]:
        """依次执行小程序、关键词、葵花码、OCR 检查。返回 (是否已处理, 群内提示)。

        mp_items：这条消息里的小程序（miniapp.py，白名单的已标 _allowed），按规则组的「小程序」条目匹配。
        """
        if mp_items and self._hg_rule_groups():
            live_stage("检查小程序")
            for item in mp_items:
                if item.get("_allowed"):
                    continue
                group, entry = self._rg_match_app(item, group_id)
                if group:
                    label = "小程序卡片" if item.get("form") == "card" else "小程序链接"
                    notice = await self._execute_hit_action(
                        event, group_id, user_id, user_name, text, f"{label}: {item.get('name') or entry}（规则 {entry}）",
                        kind="miniapp", image_urls=image_urls, action=self._rg_action(group),
                    )
                    return True, notice

        if self._cfg("keyword_guard_enabled", True, group_id=group_id):
            live_stage("检查关键词")
            rule, action = self._hg_text(text, group_id)
            if rule:
                notice = await self._execute_hit_action(
                    event, group_id, user_id, user_name, text, f"关键词: {rule}",
                    kind="keyword", image_urls=image_urls, action=action,
                )
                return True, notice

        if not image_urls:
            return False, None

        # 图片看板（code_board.py）：码识别没命中时先不生成卡片，等 OCR 做完把图片文字一起放上去
        board_schedule = getattr(self, "_cb_schedule", None)
        board_pending = None

        if not self._cfg("wxcode_enabled", False, group_id=group_id):
            live_detail("葵花码识别未开启，图片未做码识别")
        if self._cfg("wxcode_enabled", False, group_id=group_id):
            driver = self._cfg_str("wxcode_driver", "two_stage").strip().lower()
            if driver == "two_stage" and callable(getattr(self, "_code_scan_images", None)):
                # 两阶段：定位服务 → 扩大框裁剪 → 解码服务（code_pipeline.py）
                # 命中即停：解出一个码就匹配规则，命中后不再解码剩下的码 / 图，尽快撤回
                # 命中 = 已拉黑的码（完全一致）或码内容正则规则（code_board._code_rule_hit）
                def hit_rule(t):
                    return self._hg_code(t, group_id)[0]
                # 二维码看板 / 码记录（保存图片）要用到原图字节
                keep_images = self._cfg("code_board_enabled", True) or self._cfg("code_store_enabled", True)
                collected = [] if keep_images else None
                scans = await self._code_scan_images(image_urls, stop_when=lambda t: bool(hit_rule(t)),
                                                     collect=collected)
                texts = self._code_texts(scans)
                allowed = getattr(self, "_code_allowed", None)
                # 白名单里的码不参与正则匹配（包括多个码拼起来的整体匹配）
                joined = "\n".join(t for t in texts if not (callable(allowed) and allowed(t)))
                summary = self._code_describe(scans)
                live_lines = getattr(self, "_code_live_lines", None)
                if callable(live_lines):
                    live_detail(live_lines(scans, hit_rule=hit_rule))
                rule, code_action = self._hg_first_code(texts, joined, group_id)
                reason, hit_kind = self._hg_code_reason(rule, "码内容规则: ") if rule else ("", "wxcode")
                if not rule and self._code_undecoded(scans) and \
                        self._cfg_str("code_undecoded_action", "pass", group_id=group_id) == "recall":
                    labels = "、".join(sorted({c["label"] for c in self._code_undecoded(scans)}))
                    reason = f"检测到{labels}但无法解码"
                notice = None
                if reason:
                    notice = await self._execute_hit_action(
                        event, group_id, user_id, user_name, text or "[图片]", reason,
                        kind=hit_kind, extra_text=f"识别结果：\n{summary}", image_urls=image_urls,
                        action=code_action,
                    )
                    log_rule = getattr(self, "_cs_log_rule", None)
                    if callable(log_rule) and texts:
                        log_rule(group_id, user_id, user_name, texts, collected,
                                 outcome="notify" if getattr(self, "_last_hit_notify", False) else "rule")
                elif texts and callable(getattr(self, "_cl_enforce", None)):
                    # 没命中规则：记录码；同一个码在时间窗口内发送次数超限也撤回（code_limit.py）
                    limited, notice = await self._cl_enforce(
                        event, group_id, user_id, user_name, text, texts, image_urls, summary=summary,
                        collected=collected)
                    if limited:
                        reason = "同一个码发送次数超限"
                if texts:
                    self._hg_record_qr_links(
                        group_id, user_id, user_name, texts,
                        ("notify" if getattr(self, "_last_hit_notify", False) else "rule") if reason else "pass",
                        reason=getattr(self, "_last_hit_reason", "") if reason else "")
                # 图片看板：撤回之后再在后台生成缩略图。没命中的留到 OCR 之后一起生成
                if reason:
                    if callable(board_schedule) and collected:
                        board_schedule(collected, group_id, user_id, user_name, text, reason,
                                       **({"notify": True} if getattr(self, "_last_hit_notify", False) else {}))
                    return True, notice
                board_pending = collected or None
            else:
                live_stage("识别葵花码")
                texts = await self._recognize_images(image_urls, "wxcode")
                allowed = getattr(self, "_code_allowed", None)
                joined = "\n".join(t for t in texts if not (callable(allowed) and allowed(t)))
                per_text = [(t, self._hg_code(t, group_id)[0]) for t in texts]
                rule, code_action = self._hg_first_code(texts, joined, group_id)
                live_detail([f"码内容：{t}" + (f" ← 命中规则 {r}" if r else "") for t, r in per_text]
                            or ["识别模块未返回码内容"])
                if rule:
                    reason, hit_kind = self._hg_code_reason(rule, "葵花码规则: ")
                    notice = await self._execute_hit_action(
                        event, group_id, user_id, user_name, text or "[图片]", reason,
                        kind=hit_kind, extra_text=f"识别内容：\n{joined}", image_urls=image_urls,
                        action=code_action,
                    )
                    self._hg_record_qr_links(group_id, user_id, user_name, texts,
                                             "notify" if getattr(self, "_last_hit_notify", False) else "rule",
                                             reason=getattr(self, "_last_hit_reason", ""))
                    log_rule = getattr(self, "_cs_log_rule", None)
                    if callable(log_rule):
                        log_rule(group_id, user_id, user_name, texts, None,
                                 outcome="notify" if getattr(self, "_last_hit_notify", False) else "rule")
                    return True, notice
                limited = False
                if texts and callable(getattr(self, "_cl_enforce", None)):
                    limited, notice = await self._cl_enforce(
                        event, group_id, user_id, user_name, text, texts, image_urls, summary=joined)
                self._hg_record_qr_links(group_id, user_id, user_name, texts, "rule" if limited else "pass",
                                         reason=getattr(self, "_last_hit_reason", "") if limited else "")
                if limited:
                    return True, notice

        if self._cfg("keyword_guard_enabled", True, group_id=group_id) and \
                self._cfg_str("local_ocr_driver", "off", group_id=group_id) != "off":
            live_stage("OCR 识别图片文字")
            texts = await self._recognize_images(image_urls, "local_ocr")
            joined = "\n".join(texts)
            rule, ocr_action = self._hg_ocr(texts, group_id)
            ocr_text = " ".join(t.strip() for t in texts if t and t.strip())
            lines = [f"OCR 文字：{ocr_text[:150]}" + ("…" if len(ocr_text) > 150 else "")
                     + (f" ← 命中规则 {rule}" if rule else "")] if ocr_text else []
            # 没识别成功的图片说明原因（下载失败、服务不可用、格式跳过），不笼统写成「未识别到文字」
            notes = getattr(self, "_recognize_last_notes", None)
            lines += [f"OCR：{n}" for n in (notes() if callable(notes) else [])]
            live_detail(lines or ["OCR 未识别到文字"])
            reason = f"图片文字关键词: {rule}" if rule else ""
            notice = None
            if rule:
                notice = await self._execute_hit_action(
                    event, group_id, user_id, user_name, text or "[图片]", reason,
                    kind="keyword", extra_text=f"OCR 内容：\n{joined}", image_urls=image_urls,
                    action=ocr_action,
                )
            # 图片看板：每张图带上自己的 OCR 结果。没做码识别的图片（只开了 OCR）也生成卡片
            if callable(board_schedule):
                details_fn = getattr(self, "_recognize_last_details", None)
                details = details_fn() if callable(details_fn) else []
                ocr = {d["url"]: {k: v for k, v in d.items() if k != "data"} for d in details if d.get("url")}
                items = board_pending or [{"url": d["url"], "data": d.get("data"), "scan": None}
                                          for d in details if d.get("url")]
                if items:
                    board_schedule(items, group_id, user_id, user_name, text, reason, ocr=ocr,
                                   **({"notify": True} if rule and getattr(self, "_last_hit_notify", False) else {}))
            if rule:
                return True, notice
        elif callable(board_schedule) and board_pending:
            board_schedule(board_pending, group_id, user_id, user_name, text, "")
        return False, None
