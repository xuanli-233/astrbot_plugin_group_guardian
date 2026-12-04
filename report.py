# -*- coding: utf-8 -*-
"""成员举报广告（二次开发新增）。

举报：在机器人管理的群里，任何成员【引用】一条消息并 @机器人（后面可以写几个字当理由），
  机器人用 get_msg 取出原消息，生成一条举报（reports 表，#编号），发到勾选了「成员举报」的转发群：
    1. 合并转发「[成员举报 #N] 详情」，一段一个节点：
       概要（群名 / 群号、时间、被举报人、举报人、理由）→ 被举报的原消息（按消息 ID 引用，图片等完整保留；
       失败时用消息内容拼节点，再失败写一句文字摘要）→ 被举报人（所在的管理群：群名、群号、各群等级、身份；
       共在几个群、违规记录、退群 / 被踢次数、之前被举报过几次、是否已在黑名单）→ 最近 N 条消息
       （report_msg_count，默认 5）→ 举报人（所在的管理群：群名、群号、各群等级）。
    2. 一条简短的普通消息「🚩 成员举报 #N」：关键信息 + 怎么处理。和违规消息备份的合并转发区分开，回复它处理。
    合并转发整个发不出去时，改成一条完整的文字消息。
  在原群回一句「已收到举报」，report_ack_seconds 秒后自动撤回（0 = 不撤回）。
  同一条消息多人举报只算一单，转发群里补一条「又有人举报（共 N 人）」。
  不处理：转发群本身、群主 / 管理员 / 插件管理员 / 白名单的消息、机器人自己的消息、举报自己；
  每人 RP_USER_WINDOW 秒内最多举报 RP_USER_MAX 次。没有转发群收「成员举报」时不接管（交给其它插件）。
处理：在转发群里【回复】机器人发的举报通知（文字或合并转发都行），写：
    踢 / 踢出                    从原群踢出（顺便撤回原消息）
    拉黑 / 全群拉黑 / 踢黑 [理由]  所有管理的群踢出并 QQ 拉黑，加入插件黑名单（顺便撤回原消息）
    撤回                         只撤回原消息
    忽略 / 误报                  标记为误报
  report_handle_admin_only（默认关）打开后只有转发群的群主 / 管理员和插件管理员能处理。
  已拉黑的不再重复处理；处理结果在转发群回复，并写操作记录。WebUI「踢人与黑名单 → 成员举报」也能看和处理。
"""
import asyncio
import json
import re
import time
from typing import Dict, List, Optional, Tuple

from astrbot.api import logger

RP_KIND = "report"
RP_KEEP = 1000                  # 最多保留多少条举报
RP_MSG_KEEP_SECONDS = 30 * 86400  # 转发群里的通知消息 ID 保留多久（过期后回复它就不认了）
RP_USER_WINDOW = 600
RP_USER_MAX = 5
RP_GROUPS_SHOWN = 10
RP_TEXT_MAX = 3800
RP_CMDS = {"踢": "kick", "踢出": "kick", "踢了": "kick", "拉黑": "block", "全群拉黑": "block", "踢黑": "block",
           "撤回": "recall", "忽略": "ignore", "误报": "ignore"}
RP_STATE_NAMES = {"": "待处理", "kick": "已踢出", "block": "已拉黑", "recall": "已撤回", "ignore": "已忽略"}
RP_ACTION_NAMES = {"kick": "踢出", "block": "全群拉黑", "recall": "撤回", "ignore": "忽略", "": "重新打开"}
RP_ROLE_NAMES = {"owner": "群主", "admin": "管理员"}
_CQ_REPLY = re.compile(r"\[CQ:reply,(?:[^\]]*?,)?id=(-?\d+)")
_CQ_AT = re.compile(r"\[CQ:at,(?:[^\]]*?,)?qq=(\d+|all)")
_CQ_ANY = re.compile(r"\[CQ:[^\]]*\]")


def _fmt_ts(ts, fmt="%m-%d %H:%M") -> str:
    try:
        return time.strftime(fmt, time.localtime(int(ts))) if int(ts or 0) > 0 else ""
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


class ReportMixin:
    # ------------------------------------------------------------------
    # 存储
    # ------------------------------------------------------------------
    def _rp_init_db(self) -> None:
        if getattr(self, "_rp_db_ready", False):
            return
        with self._storage._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, "
                "group_id TEXT NOT NULL, group_name TEXT NOT NULL DEFAULT '', message_id TEXT NOT NULL, "
                "target_id TEXT NOT NULL, target_name TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '', "
                "reporters TEXT NOT NULL DEFAULT '[]', reason TEXT NOT NULL DEFAULT '', "
                "state TEXT NOT NULL DEFAULT '', handler TEXT NOT NULL DEFAULT '', handled_ts INTEGER NOT NULL DEFAULT 0, "
                "note TEXT NOT NULL DEFAULT '')")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_reports_msg ON reports(group_id, message_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_reports_target ON reports(target_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_reports_state ON reports(state, id)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS report_msgs (message_id TEXT NOT NULL, group_id TEXT NOT NULL, "
                "report_id INTEGER NOT NULL, ts INTEGER NOT NULL, PRIMARY KEY(group_id, message_id))")
            conn.commit()
        self._rp_db_ready = True

    @staticmethod
    def _rp_row(r) -> dict:
        try:
            reporters = json.loads(r["reporters"] or "[]")
        except ValueError:
            reporters = []
        return {"id": r["id"], "ts": r["ts"], "group_id": r["group_id"], "group_name": r["group_name"],
                "message_id": r["message_id"], "target_id": r["target_id"], "target_name": r["target_name"],
                "content": r["content"], "reporters": reporters if isinstance(reporters, list) else [],
                "reason": r["reason"], "state": r["state"], "state_name": RP_STATE_NAMES.get(r["state"], r["state"]),
                "handler": r["handler"], "handled_ts": r["handled_ts"], "note": r["note"]}

    def _rp_get(self, report_id) -> Optional[dict]:
        self._rp_init_db()
        with self._storage._connect() as conn:
            r = conn.execute("SELECT * FROM reports WHERE id=?", (int(report_id),)).fetchone()
        return self._rp_row(r) if r else None

    def _rp_find_open(self, group_id: str, message_id: str) -> Optional[dict]:
        self._rp_init_db()
        with self._storage._connect() as conn:
            r = conn.execute("SELECT * FROM reports WHERE group_id=? AND message_id=? ORDER BY id DESC LIMIT 1",
                             (str(group_id), str(message_id))).fetchone()
        return self._rp_row(r) if r else None

    def _rp_create(self, group_id: str, group_name: str, message_id: str, target_id: str, target_name: str,
                   content: str, reporter: dict, reason: str, now: Optional[int] = None) -> int:
        self._rp_init_db()
        now = int(now or time.time())
        with self._storage._connect() as conn:
            cur = conn.execute(
                "INSERT INTO reports(ts, group_id, group_name, message_id, target_id, target_name, content, reporters, reason) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (now, str(group_id), group_name or "", str(message_id), str(target_id), target_name or "",
                 (content or "")[:1000], json.dumps([reporter], ensure_ascii=False), (reason or "")[:300]))
            conn.execute("DELETE FROM reports WHERE id NOT IN (SELECT id FROM reports ORDER BY id DESC LIMIT ?)", (RP_KEEP,))
            conn.execute("DELETE FROM report_msgs WHERE ts < ? OR report_id NOT IN (SELECT id FROM reports)",
                         (now - RP_MSG_KEEP_SECONDS,))
            conn.commit()
        return int(cur.lastrowid)

    def _rp_add_reporter(self, report: dict, reporter: dict, reason: str = "") -> int:
        """同一条消息又有人举报：加进举报人列表（同一个人不重复算）。返回举报人数。"""
        reporters = list(report["reporters"])
        if any(str(x.get("user_id")) == str(reporter["user_id"]) for x in reporters):
            return len(reporters)
        reporters.append(reporter)
        merged = report["reason"]
        if reason and reason not in merged:
            merged = (merged + "；" + reason).strip("；")[:300]
        with self._storage._connect() as conn:
            conn.execute("UPDATE reports SET reporters=?, reason=? WHERE id=?",
                         (json.dumps(reporters, ensure_ascii=False), merged, report["id"]))
            conn.commit()
        return len(reporters)

    def _rp_remember_msg(self, group_id, message_id, report_id: int) -> None:
        if not message_id:
            return
        self._rp_init_db()
        with self._storage._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO report_msgs(message_id, group_id, report_id, ts) VALUES(?,?,?,?)",
                         (str(message_id), str(group_id), int(report_id), int(time.time())))
            conn.commit()

    def _rp_lookup_msg(self, group_id, message_id) -> int:
        self._rp_init_db()
        with self._storage._connect() as conn:
            r = conn.execute("SELECT report_id FROM report_msgs WHERE group_id=? AND message_id=?",
                             (str(group_id), str(message_id))).fetchone()
        return int(r[0]) if r else 0

    def _rp_set_state(self, report_id: int, state: str, handler: str, note: str = "") -> None:
        with self._storage._connect() as conn:
            conn.execute("UPDATE reports SET state=?, handler=?, handled_ts=?, note=? WHERE id=?",
                         (state, handler or "", int(time.time()) if state else 0, (note or "")[:300], int(report_id)))
            conn.commit()

    def _rp_target_count(self, target_id: str, exclude_id: int = 0) -> int:
        self._rp_init_db()
        with self._storage._connect() as conn:
            r = conn.execute("SELECT COUNT(*) FROM reports WHERE target_id=? AND id != ?", (str(target_id), int(exclude_id))).fetchone()
        return int(r[0] or 0)

    # ------------------------------------------------------------------
    # 解析
    # ------------------------------------------------------------------
    @staticmethod
    def _rp_parse(raw: dict) -> Tuple[str, List[str], str]:
        """→ (被引用的消息 ID, @ 到的 QQ, 其余文字)。"""
        message = raw.get("message")
        reply_id, ats, texts = "", [], []
        if isinstance(message, list):
            for seg in message:
                if not isinstance(seg, dict):
                    continue
                data = seg.get("data") or {}
                t = seg.get("type")
                if t == "reply" and not reply_id:
                    reply_id = str(data.get("id", "") or "")
                elif t == "at":
                    qq = str(data.get("qq", "") or "").strip()
                    if qq and qq not in ats:
                        ats.append(qq)
                elif t == "text":
                    texts.append(str(data.get("text", "") or ""))
            text = "".join(texts)
        else:
            s = str(message or raw.get("raw_message") or "")
            m = _CQ_REPLY.search(s)
            reply_id = m.group(1) if m else ""
            for qq in _CQ_AT.findall(s):
                if qq not in ats:
                    ats.append(qq)
            text = _CQ_ANY.sub("", s)
        return reply_id, ats, " ".join(text.split())

    def _rp_throttled(self, user_id: str) -> bool:
        store = getattr(self, "_rp_user_ts", None)
        if store is None:
            store = self._rp_user_ts = {}
        now = time.time()
        recent = [t for t in store.get(str(user_id), []) if now - t < RP_USER_WINDOW]
        if len(recent) >= RP_USER_MAX:
            store[str(user_id)] = recent
            return True
        recent.append(now)
        store[str(user_id)] = recent
        if len(store) > 5000:
            for k in [k for k, v in store.items() if not v or now - v[-1] >= RP_USER_WINDOW]:
                store.pop(k, None)
        return False

    def _rp_targets(self, source_group="") -> List[int]:
        getter = getattr(self, "_backup_targets", None)
        return getter(RP_KIND, source_group) if callable(getter) else []

    def _rp_is_target_group(self, group_id) -> bool:
        getter = getattr(self, "_br_targets", None)
        return callable(getter) and str(group_id) in [str(g) for g in getter(RP_KIND)]

    # ------------------------------------------------------------------
    # 入口
    # ------------------------------------------------------------------
    async def _rp_handle(self, event) -> Optional[str]:
        """群消息入口。返回要回复的话（空串 = 处理了但不回复），None = 不是举报 / 处理指令，交给后面的流程。"""
        raw = self._get_raw_event(event) if hasattr(self, "_get_raw_event") else None
        if not isinstance(raw, dict) or raw.get("message_type") != "group":
            return None
        gid = str(raw.get("group_id", "") or "")
        uid = str(raw.get("user_id", "") or "")
        bot = str(raw.get("self_id", "") or getattr(self, "_bot_uin_cache", 0) or "")
        if not gid or not uid or uid == bot:
            return None
        reply_id, ats, text = self._rp_parse(raw)
        if not reply_id:
            return None
        # 转发群里回复举报通知 → 处理
        if self._rp_is_target_group(gid):
            rid = self._rp_lookup_msg(gid, reply_id)
            if not rid:
                return None
            return await self._rp_command(event, gid, uid, rid, text)
        if not bot or bot not in ats:
            return None
        if text.lstrip("/／").startswith("全群拉黑"):
            return None                      # 群主「@某人 全群拉黑」
        if not self._blacklist_feature_ready(gid) or not self._cfg("report_enabled", True, group_id=gid):
            return None
        is_backup = getattr(self, "_is_backup_group", None)
        if callable(is_backup) and is_backup(gid):
            return None
        targets = self._rp_targets(gid)
        if not targets:
            return None
        sender = raw.get("sender") if isinstance(raw.get("sender"), dict) else {}
        reporter = {"user_id": uid, "name": str(sender.get("card") or sender.get("nickname") or ""), "ts": int(time.time())}
        reason = re.sub(r"^(举报|广告)\s*[:：]?\s*", "", text).strip()[:200] if text not in ("举报", "广告") else ""
        try:
            await self._rp_submit(event, gid, reporter, reply_id, reason, targets)
        except Exception as e:
            logger.warning(f"[GroupMgr] 处理举报失败: {e}")
        return ""

    async def _rp_ack(self, client, group_id: str, reply_to: str, text: str) -> None:
        """在原群回一句，report_ack_seconds 秒后撤回。"""
        if not client:
            return
        msg = ([{"type": "reply", "data": {"id": str(reply_to)}}] if reply_to else []) + [{"type": "text", "data": {"text": text}}]
        ok, data, _err = await self._call_group_api_result(client, "send_group_msg", "举报回复",
                                                           group_id=self._safe_int(group_id, 0), message=msg)
        delay = self._cfg_int("report_ack_seconds", 15)
        mid = data.get("message_id") if ok and isinstance(data, dict) else None
        if not mid or delay <= 0:
            return

        async def later():
            await asyncio.sleep(delay)
            await self._call_group_api(client, "delete_msg", "撤回举报回复", message_id=mid)
        try:
            task = asyncio.get_running_loop().create_task(later())
            tasks = getattr(self, "_rp_tasks", None)
            if tasks is None:
                tasks = self._rp_tasks = set()
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        except RuntimeError:
            pass

    async def _rp_fetch_msg(self, client, message_id: str, group_id: str) -> Optional[dict]:
        """被引用的消息 → {user_id, name, segments, ts, text}；取不到时查本地最近消息记录（只有文字摘要）。"""
        mid = self._safe_int(message_id, 0) or message_id
        ok, data, _err = await self._call_group_api_result(client, "get_msg", "获取被举报的消息", message_id=mid)
        if ok and isinstance(data, dict):
            sender = data.get("sender") or {}
            uid = str(sender.get("user_id", data.get("user_id", "")) or "")
            message = data.get("message")
            if isinstance(message, str):
                segs = [{"type": "text", "data": {"text": message}}] if message else []
            else:
                segs = [s for s in (message or []) if isinstance(s, dict)]
            summarize = getattr(self, "_ll_summarize", None)
            text = summarize(message, str(data.get("raw_message") or "")) if callable(summarize) else str(data.get("raw_message") or "")
            if uid:
                return {"user_id": uid, "name": str(sender.get("card") or sender.get("nickname") or ""),
                        "segments": segs, "ts": int(data.get("time") or 0), "text": text}
        store = getattr(self, "_ll_messages", None) or {}
        for (g, u), bucket in list(store.items()):
            if g != str(group_id):
                continue
            for m in bucket:
                if str(m.get("id")) == str(message_id):
                    names = getattr(self, "_ll_name_cache", None) or {}
                    return {"user_id": u, "name": names.get(u, ""), "segments": [], "ts": int(m.get("ts") or 0),
                            "text": m.get("text", "")}
        return None

    async def _rp_submit(self, event, gid: str, reporter: dict, reply_id: str, reason: str, targets: List[int]) -> None:
        client = await self._get_client(event)
        if not client:
            return
        uid = reporter["user_id"]
        own_mid = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
        if self._rp_throttled(uid):
            await self._rp_ack(client, gid, own_mid, f"举报太频繁了，{RP_USER_WINDOW // 60} 分钟内最多举报 {RP_USER_MAX} 次")
            return
        msg = await self._rp_fetch_msg(client, reply_id, gid)
        if not msg:
            await self._rp_ack(client, gid, own_mid, "没找到被引用的消息（可能已经撤回了），没法举报")
            return
        target = msg["user_id"]
        bot = str(await self._get_bot_uin(client) or "")
        if target == bot:
            return
        if target == uid:
            await self._rp_ack(client, gid, own_mid, "不能举报自己的消息")
            return
        role = ""
        role_of = getattr(self, "_dir_member_role", None)
        if callable(role_of):
            try:
                role = role_of(gid, target) or ""
            except Exception:
                role = ""
        if self._is_blacklist_exempt(target) or role in ("owner", "admin"):
            await self._rp_ack(client, gid, own_mid, "这条消息是管理员 / 白名单成员发的，不能举报")
            return
        existing = self._rp_find_open(gid, reply_id)
        if existing:
            n = self._rp_add_reporter(existing, reporter, reason)
            if existing["state"]:
                await self._rp_ack(client, gid, own_mid, f"这条消息已经处理过了（{existing['state_name']}），谢谢")
                return
            if n > len(existing["reporters"]):
                note = (f"🚩 成员举报 #{existing['id']} 又有人举报：{reporter['name'] or uid}（{uid}）"
                        + (f"，理由：{reason}" if reason else "") + f"。共 {n} 人举报，还没处理")
                for t in targets:
                    await self._rp_send_text(client, t, note, existing["id"])
            await self._rp_ack(client, gid, own_mid, f"已收到举报，这条消息共 {n} 人举报，管理员会尽快处理")
            return
        await self._rp_fetch_group_names(client, [gid])
        group_name = self._rp_group_name(gid)
        rid = self._rp_create(gid, group_name, reply_id, target, msg["name"], msg["text"], reporter, reason)
        self._record_op("成员举报", source="成员举报", operator=uid, group_id=gid, target=target,
                        reason=reason[:200], detail=f"#{rid} {msg['text'][:200]}")
        report = self._rp_get(rid)
        built = await self._rp_build(client, report, msg)
        for t in targets:
            await self._rp_send_report(client, t, report, msg, built)
        await self._rp_ack(client, gid, own_mid, "已收到举报，管理员会尽快处理，谢谢")

    def _rp_group_name(self, gid: str) -> str:
        known = (getattr(self, "_rp_gnames", None) or {}).get(str(gid))
        if known:
            return known
        try:
            state = self._dir()
            return str((state["groups"].get(str(gid)) or {}).get("group_name", "") or "")
        except Exception:
            return ""

    async def _rp_fetch_group_names(self, client, gids) -> None:
        """群成员缓存里没有群名的群现查一次（结果记在内存里）。"""
        names = getattr(self, "_rp_gnames", None)
        if names is None:
            names = self._rp_gnames = {}
        for gid in dict.fromkeys(str(g) for g in gids if g):
            if self._rp_group_name(gid):
                continue
            ok, data, _err = await self._call_group_api_result(client, "get_group_info", "查群名", group_id=self._safe_int(gid, 0))
            if ok and isinstance(data, dict) and data.get("group_name"):
                names[gid] = str(data["group_name"])
                if len(names) > 500:
                    names.pop(next(iter(names)))

    async def _rp_send_text(self, client, target: int, text: str, report_id: int) -> None:
        ok, data, err = await self._call_group_api_result(client, "send_group_msg", "举报通知", group_id=target,
                                                          message=[{"type": "text", "data": {"text": text[:RP_TEXT_MAX]}}])
        if ok and isinstance(data, dict):
            self._rp_remember_msg(target, data.get("message_id"), report_id)
        elif not ok:
            logger.warning(f"[GroupMgr] 举报通知发到群 {target} 失败: {err}")

    async def _rp_send_report(self, client, target: int, report: dict, msg: dict, built: dict) -> None:
        """发到一个转发群：先发合并转发（概要 + 原消息 + 被举报人 + 最近消息 + 举报人），再发一条简短提示。

        原消息先按 ID 引用，失败时用消息内容拼节点，再失败就不带原消息；合并转发整个发不出去时改发完整的文字。
        合并转发和提示都能回复来处理。
        """
        bot_uin = str(await self._get_bot_uin(client) or report["target_id"])

        def node(text):
            return {"type": "node", "data": {"name": "群管举报", "uin": bot_uin, "content": [{"type": "text", "data": {"text": text}}]}}
        info = [node(built[k]) for k in ("target", "recent", "reporter") if built.get(k)]
        originals = [{"type": "node", "data": {"id": str(report["message_id"])}}]
        segs = [s for s in msg.get("segments") or [] if s.get("type") != "reply"]
        if segs:
            originals.append({"type": "node", "data": {"name": report["target_name"] or report["target_id"],
                                                       "uin": report["target_id"], "content": segs}})
        originals.append(node("（原消息转发不了，可能已经撤回）\n" + (msg.get("text") or "")[:300]))
        sent = False
        for orig in originals:
            ok, data, _err = await self._call_group_api_result(client, "send_group_forward_msg", "举报详情",
                                                               group_id=target, messages=[node(built["summary"]), orig] + info)
            if ok:
                sent = True
                if isinstance(data, dict):
                    self._rp_remember_msg(target, data.get("message_id"), report["id"])
                break
        await self._rp_send_text(client, target, built["prompt"] if sent else built["full"], report["id"])

    # ------------------------------------------------------------------
    # 辅助决策的信息
    # ------------------------------------------------------------------
    async def _rp_user_groups(self, client, gid: str, uid: str) -> List[dict]:
        """他在哪些管理的群（本地群成员缓存）；本群先现查一次，拿到最新的等级 / 身份。"""
        ok, data, _err = await self._call_group_api_result(client, "get_group_member_info", "查成员信息",
                                                           group_id=self._safe_int(gid, 0), user_id=self._safe_int(uid, 0))
        if ok and isinstance(data, dict):
            learn = getattr(self, "_dir_learn_info", None)
            if callable(learn):
                try:
                    learn(gid, uid, data)
                except Exception:
                    pass
        groups_of = getattr(self, "_mbr_groups", None)
        groups = list(groups_of(uid)) if callable(groups_of) else []
        if ok and isinstance(data, dict) and not any(g["group_id"] == str(gid) for g in groups):
            lvl = getattr(self, "_dir_level", None)
            groups.append({"group_id": str(gid), "group_name": self._rp_group_name(gid), "role": data.get("role") or "member",
                           "card": data.get("card") or "", "nickname": data.get("nickname") or "",
                           "level": lvl(data.get("level")) if callable(lvl) else int(data.get("level") or 0),
                           "join_time": int(data.get("join_time") or 0)})
        groups.sort(key=lambda g: (g["group_id"] != str(gid), g.get("join_time") or 1 << 62))
        return groups

    @staticmethod
    def _rp_groups_lines(groups: List[dict], gid: str, compact: bool = False) -> List[str]:
        if not groups:
            return ["  所在群：本地群成员缓存里没有他（可以在管理面板刷新群成员缓存）"]
        lines = [f"  共在 {len(groups)} 个管理的群" + ("（重复进群）" if len(groups) > 1 else "") + "："]
        for g in groups[:RP_GROUPS_SHOWN]:
            parts = [f"{g.get('group_name') or '未知群名'}（{g['group_id']}）",
                     f"等级 {g['level']}" if g.get("level") else "等级未知"]
            if g.get("role") in RP_ROLE_NAMES:
                parts.append(RP_ROLE_NAMES[g["role"]])
            if not compact and g.get("join_time"):
                parts.append(_fmt_ts(g["join_time"], "%Y-%m-%d") + " 入群")
            lines.append(("  ★ " if g["group_id"] == str(gid) else "  · ") + " · ".join(parts))
        if len(groups) > RP_GROUPS_SHOWN:
            lines.append(f"  ……还有 {len(groups) - RP_GROUPS_SHOWN} 个群")
        return lines

    def _rp_history_lines(self, uid: str, report_id: int) -> List[str]:
        lines = []
        black = getattr(self, "_user_black_set", None) or set()
        if uid in black:
            lines.append("  ⚠ 已在插件黑名单里")
        try:
            total = int(self._storage.count_logs_filtered(user_id=uid))
            logs = self._storage.list_logs(3, 0, user_id=uid) if total else []
        except Exception:
            total, logs = 0, []
        if total:
            lines.append(f"  违规记录：共 {total} 条" + ("，最近 3 条：" if total > 3 else "："))
            for lg in logs:
                lines.append(f"    · {_fmt_ts(lg.get('ts')) or lg.get('time', '')} 群{lg.get('group_id', '')} "
                             f"{lg.get('action', '')}：{(lg.get('reason') or lg.get('msg_preview') or '')[:60]}")
        else:
            lines.append("  违规记录：无")
        summary = getattr(self, "_ll_user_summary", None)
        if callable(summary):
            try:
                s = summary(uid)
                if s.get("total"):
                    lines.append(f"  退群记录：主动退群 {s['leaves']} 次、被踢 {s['kicks']} 次（{len(s['groups'])} 个群）")
            except Exception:
                pass
        n = self._rp_target_count(uid, report_id)
        if n:
            lines.append(f"  之前被举报过 {n} 次")
        return lines

    async def _rp_recent(self, client, gid: str, uid: str, exclude_id: str, n: int) -> List[dict]:
        """他最近 n 条消息（所有管理的群；本地记录不够时拉一次本群的历史消息补）。"""
        out: Dict[str, dict] = {}
        store = getattr(self, "_ll_messages", None) or {}
        for (g, u), bucket in list(store.items()):
            if u != uid:
                continue
            for m in bucket:
                key = str(m.get("id") or f"{g}:{m.get('ts')}:{m.get('text')}")
                out[key] = {"group_id": g, "ts": int(m.get("ts") or 0), "text": m.get("text", ""), "id": str(m.get("id") or "")}
        if len(out) < n + 1:
            history = getattr(self, "_recent_group_history", None)
            if callable(history):
                try:
                    msgs = await history(client, gid)
                except Exception:
                    msgs = []
                summarize = getattr(self, "_ll_summarize", None)
                for m in msgs or []:
                    sender = m.get("sender") or {}
                    if str(sender.get("user_id", m.get("user_id", "")) or "") != uid:
                        continue
                    mid = str(m.get("message_id") or "")
                    text = summarize(m.get("message"), str(m.get("raw_message") or "")) if callable(summarize) else str(m.get("raw_message") or "")
                    out.setdefault(mid or f"{gid}:{m.get('time')}", {"group_id": str(gid), "ts": int(m.get("time") or 0), "text": text, "id": mid})
        items = [m for m in out.values() if not (exclude_id and m["id"] == str(exclude_id))]
        items.sort(key=lambda m: m["ts"], reverse=True)
        return items[:n]

    async def _rp_build(self, client, report: dict, msg: dict) -> dict:
        """举报的辅助信息，分成几段（合并转发里一段一个节点）+ 一条简短提示（普通消息，回复它处理）。

        → {"summary", "target", "recent", "reporter", "prompt", "full"}（full：合并转发发不出去时整段发普通消息）
        """
        gid, target = report["group_id"], report["target_id"]
        reporter = report["reporters"][0] if report["reporters"] else {"user_id": "", "name": ""}
        rname = reporter.get("name") or reporter.get("user_id")
        n = min(max(self._cfg_int("report_msg_count", 5), 0), 20)
        target_groups = await self._rp_user_groups(client, gid, target)
        reporter_groups = await self._rp_user_groups(client, gid, reporter.get("user_id", ""))
        recent = await self._rp_recent(client, gid, target, report["message_id"], n) if n else []
        await self._rp_fetch_group_names(client, [g["group_id"] for g in target_groups + reporter_groups if not g.get("group_name")]
                                         + [m["group_id"] for m in recent])
        for g in target_groups + reporter_groups:
            g["group_name"] = g.get("group_name") or self._rp_group_name(g["group_id"])
        gname = report["group_name"] or "未知群名"
        tname = f"{report['target_name'] or target}（{target}）"
        summary = "\n".join([
            f"[成员举报 #{report['id']}] 详情",
            f"群：{gname}（{gid}）",
            f"时间：{_fmt_ts(report['ts'], '%Y-%m-%d %H:%M:%S')}",
            f"被举报人：{tname}",
            f"举报人：{rname}（{reporter.get('user_id')}）",
            f"理由：{report['reason'] or '（没写）'}",
            "下一条是被举报的原消息"])
        history = self._rp_history_lines(target, report["id"])
        target_text = "\n".join([f"【被举报人】{tname}"] + self._rp_groups_lines(target_groups, gid) + history)
        if recent:
            recent_lines = [f"【被举报人最近 {len(recent)} 条消息】"]
            for m in recent:
                where = "" if m["group_id"] == str(gid) else f"[{self._rp_group_name(m['group_id']) or m['group_id']}] "
                recent_lines.append(f"· {_fmt_ts(m['ts'])} {where}{(m['text'] or '')[:120]}")
            recent_text = "\n".join(recent_lines)
        else:
            recent_text = "【被举报人最近消息】没有记录" if n else ""
        reporter_text = "\n".join([f"【举报人】{rname}（{reporter.get('user_id')}）"]
                                  + self._rp_groups_lines(reporter_groups, gid, compact=True))
        # 简短提示：一眼看出是举报（和违规消息备份的合并转发区分开），回复它处理
        try:
            violations = int(self._storage.count_logs_filtered(user_id=target))
        except Exception:
            violations = 0
        before = self._rp_target_count(target, report["id"])
        facts = [f"共在 {len(target_groups)} 个群" if target_groups else "",
                 f"违规记录 {violations} 条" if violations else "",
                 f"之前被举报 {before} 次" if before else "",
                 "已在黑名单" if target in (getattr(self, "_user_black_set", None) or set()) else ""]
        prompt = "\n".join([
            f"🚩 成员举报 #{report['id']}（{gname}）",
            f"被举报：{tname}" + "".join(f" · {f}" for f in facts if f),
            f"举报人：{rname}" + (f" · 理由：{report['reason']}" if report["reason"] else ""),
            f"内容：{(msg.get('text') or '')[:60] or '（见上面的合并转发）'}",
            "详情在上面的合并转发里。回复本条处理：踢 / 拉黑 理由 / 撤回 / 忽略"])
        full = "\n\n".join(x for x in (summary.replace("下一条是被举报的原消息", f"被举报的消息：{(msg.get('text') or '')[:120]}"),
                                       target_text, recent_text, reporter_text,
                                       "回复这条消息处理：踢 / 拉黑 理由 / 撤回 / 忽略") if x)
        return {"summary": summary, "target": target_text, "recent": recent_text, "reporter": reporter_text,
                "prompt": prompt, "full": full[:RP_TEXT_MAX]}

    # ------------------------------------------------------------------
    # 处理
    # ------------------------------------------------------------------
    async def _rp_command(self, event, fwd_gid: str, operator: str, report_id: int, text: str) -> Optional[str]:
        t = text.strip().lstrip("/／")
        word, _sp, rest = t.partition(" ")
        cmd = RP_CMDS.get(word)
        if cmd is None:
            for k in sorted(RP_CMDS, key=len, reverse=True):     # 「拉黑发广告」不带空格
                if t.startswith(k):
                    cmd, rest = RP_CMDS[k], t[len(k):]
                    break
        if cmd is None:
            if t in ("", "帮助", "help", "处理"):
                return f"回复举报 #{report_id} 的通知处理：踢 / 拉黑 理由 / 撤回 / 忽略"
            return None                       # 普通聊天
        if self._cfg("report_handle_admin_only", False):
            allowed = await self._is_plugin_admin(event)
            if not allowed:
                try:
                    allowed = (await self._get_member_role(event, fwd_gid, operator)) in ("owner", "admin")
                except Exception:
                    allowed = False
            if not allowed:
                return "只有本群群主 / 管理员和机器人管理员能处理举报"
        client = await self._get_client(event)
        return await self._rp_apply(client, report_id, cmd, operator=operator, source="转发群",
                                    reason=rest.strip(" ：:，,"), notify_group=fwd_gid)

    async def _rp_apply(self, client, report_id: int, action: str, operator: str = "", source: str = "",
                        reason: str = "", notify_group: str = "") -> str:
        """执行处理。action：kick / block / recall / ignore / ""（重新打开，WebUI 用）。返回给人看的结果。"""
        report = self._rp_get(report_id)
        if not report:
            return f"举报 #{report_id} 不存在（可能太久被清理了）"
        rid, gid, target = report["id"], report["group_id"], report["target_id"]
        if action not in RP_ACTION_NAMES:
            return "不认识的处理方式"
        if action and report["state"] in ("block", action):
            return f"举报 #{rid} 已经{report['state_name'][1:]}了（{report['handler'] or '未知'} 处理）"
        if action == "":
            self._rp_set_state(rid, "", "")
            self._record_op("处理举报", source=source, operator=operator, group_id=gid, target=target, detail=f"#{rid} 重新打开")
            return f"举报 #{rid} 已重新打开"
        if action in ("kick", "block") and self._is_blacklist_exempt(target):
            return f"{target} 是插件管理员 / 白名单成员，不处理"
        if action != "ignore" and not client:
            return "无法获取 QQ 客户端"
        lines = []
        if action in ("kick", "block", "recall"):
            ok, err = await self._call_group_api(client, "delete_msg", "撤回被举报的消息",
                                                 message_id=self._safe_int(report["message_id"], 0) or report["message_id"])
            if action == "recall" and not ok:
                return f"举报 #{rid}：撤回失败：{err or '未知原因'}（消息可能已经撤回了）"
            lines.append("原消息已撤回" if ok else "原消息没撤回成功（可能已经撤回了）")
        why = reason or report["reason"] or "发广告"
        who = f"{operator}（{source}）" if operator else source
        if action == "kick":
            res = await self._kick_targets_in_group(client, gid, [target], False, log={
                "action": "举报踢出", "source": "成员举报", "operator": operator, "reason": f"{why}（举报 #{rid}）"})
            if res["kicked"]:
                lines.insert(0, f"已把 {target} 踢出群 {report['group_name'] or gid}")
            elif res["skipped"]:
                return f"举报 #{rid}：没踢成：{res['skipped']}" + ("；" + lines[0] if lines else "")
            elif res["absent"]:
                lines.insert(0, f"{target} 已经不在群 {gid} 里了")
            else:
                return f"举报 #{rid}：踢人失败：{'；'.join(res['failed'].values()) or '未知原因'}"
        elif action == "block":
            job, err, info = await self._bq_kick_job(
                client, [target], True, reason=f"{why}（成员举报 #{rid}，{who}处理）", source="成员举报",
                operator=operator, notify_group=notify_group, title=f"举报 #{rid} 全群拉黑 {target}")
            if err and info.get("blacklisted", -1) < 0:
                return f"举报 #{rid}：拉黑失败：{err}"
            lines.insert(0, f"已把 {target} 加入黑名单，理由：{why}")
            lines.append(f"没有踢人：{err}" if err else self._bq_created_text(job))
        else:
            lines.insert(0, f"举报 #{rid} 已标记为误报" if action == "ignore" else f"举报 #{rid}：")
        self._rp_set_state(rid, action, who, reason)
        self._record_op("处理举报", source=source or "成员举报", operator=operator, group_id=gid, target=target,
                        reason=why[:200], detail=f"#{rid} {RP_ACTION_NAMES[action]}")
        head = f"举报 #{rid} 已由 {operator or source} 处理：{RP_ACTION_NAMES[action]}"
        return head + "\n" + "\n".join(x for x in lines if x and x != f"举报 #{rid}：")

    # ------------------------------------------------------------------
    # WebUI
    # ------------------------------------------------------------------
    def _rp_list(self, state: str = "open", limit: int = 100) -> dict:
        self._rp_init_db()
        where = "state=''" if state == "open" else "1=1"
        with self._storage._connect() as conn:
            rows = conn.execute(f"SELECT * FROM reports WHERE {where} ORDER BY id DESC LIMIT ?",
                                (min(max(int(limit), 1), 500),)).fetchall()
            open_n = int(conn.execute("SELECT COUNT(*) FROM reports WHERE state=''").fetchone()[0] or 0)
        black = getattr(self, "_user_black_set", None) or set()
        items = []
        for r in rows:
            it = self._rp_row(r)
            it["blacklisted"] = it["target_id"] in black
            items.append(it)
        getter = getattr(self, "_br_targets", None)
        return {"items": items, "open": open_n, "enabled": bool(self._cfg("report_enabled", True)),
                "targets": list(getter(RP_KIND)) if callable(getter) else []}
