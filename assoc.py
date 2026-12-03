# -*- coding: utf-8 -*-
"""关联账号提醒（二次开发新增）：一个人被拉黑时，找出和他发过「完全相同」内容的其他人。

很多广告是一批小号群发，链接 / 码 / 小程序内容一模一样。一个号被拉黑（任何途径：手动、规则组踢出并拉黑、
群主 @拉黑、扫描……，都经过 operation_log._bl_add）后，在后台：
  链接    他发过的每个链接（lk_sends.url_hash：完整链接，含参数，严格相同）还有谁发过
  码      他发过的每个码（code_user_stats.code_hash：码内容完全相同）还有谁发过
  小程序  他发过的每条小程序内容（mp_sends.content_hash：同一个小程序、同一个内容）还有谁发过
找到「还没拉黑、也不是管理员 / 白名单」的人，就生成一条提醒：
  写进 assoc_alerts（WebUI「踢人与黑名单 → 关联账号提醒」里看，可勾选后一键踢出并拉黑，或标记已处理 / 忽略）、
  操作记录「关联账号提醒」、发到勾选了「关联账号提醒」的转发群。只提醒，不自动处理。
太常见的内容不算关联：白名单域名 / 白名单里的码 / 白名单小程序；同一个内容发过的人超过 assoc_max_share（默认 20）人
的也跳过（多半是大家都会转的正常链接）。
批量拉黑时会攒一下（3 秒）一起算，同一批里互相关联的人不重复提醒。
"""
import asyncio
import json
import time
from typing import Dict, List, Optional

from astrbot.api import logger

AS_DELAY = 3
AS_KEEP = 500             # 最多保留多少条提醒
AS_ITEMS_MAX = 200        # 每类最多看他最近的多少个内容


class AssocMixin:
    # ------------------------------------------------------------------
    # 存储
    # ------------------------------------------------------------------
    def _as_init_db(self) -> None:
        if getattr(self, "_as_db_ready", False):
            return
        with self._storage._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS assoc_alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, "
                "user_id TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', data TEXT NOT NULL DEFAULT '{}', "
                "state TEXT NOT NULL DEFAULT '', handled_ts INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '')")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_assoc_alerts_state ON assoc_alerts(state, ts)")
            # 按「完全相同的内容」反查发送人要用的索引（链接 / 小程序表是别的模块建的，存在时才补）
            tables = self._as_tables(conn)
            if "lk_sends" in tables:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_lk_sends_url ON lk_sends(url_hash, user_id)")
            if "mp_sends" in tables:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_mp_sends_content ON mp_sends(content_hash, user_id)")
            conn.commit()
        self._as_db_ready = True

    def _as_max_share(self) -> int:
        return min(max(self._cfg_int("assoc_max_share", 20), 2), 1000)

    @staticmethod
    def _as_tables(conn) -> set:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    # ------------------------------------------------------------------
    # 查找
    # ------------------------------------------------------------------
    def _as_find(self, user_id: str, exclude: Optional[set] = None) -> dict:
        """他发过的完全相同的内容还有谁发过 → {items: [{kind, key, label, users}], related: [...]}。"""
        uid = str(user_id)
        limit = self._as_max_share()
        self._as_init_db()
        items: List[dict] = []
        with self._storage._connect() as conn:
            tables = self._as_tables(conn)
            if "lk_sends" in tables:
                for r in conn.execute(
                        "SELECT s.url_hash AS k, MAX(u.url) AS url, MAX(u.host) AS host, MAX(u.url_key) AS url_key, "
                        "MAX(s.ts) AS ts FROM lk_sends s LEFT JOIN lk_urls u ON u.url_hash = s.url_hash "
                        "WHERE s.user_id=? AND s.form != 'qrcode' GROUP BY s.url_hash ORDER BY ts DESC LIMIT ?",   # 二维码里的链接按「码」算
                        (uid, AS_ITEMS_MAX)).fetchall():
                    check = getattr(self, "_lk_check", None)
                    if callable(check) and r["host"] and check({"host": r["host"], "key": r["url_key"] or ""})[0] == "allow":
                        continue
                    others = conn.execute(
                        "SELECT user_id, MAX(user_name) AS name, COUNT(*) AS n, GROUP_CONCAT(DISTINCT group_id) AS gids "
                        "FROM lk_sends WHERE url_hash=? AND user_id!=? AND form != 'qrcode' GROUP BY user_id LIMIT ?",
                        (r["k"], uid, limit + 1)).fetchall()
                    if others and len(others) <= limit:
                        items.append({"kind": "link", "key": r["k"], "label": r["url"] or r["k"], "users": [dict(o) for o in others]})
            if "code_user_stats" in tables:
                allowed = getattr(self, "_code_allowed", lambda _t: False)
                for r in conn.execute(
                        "SELECT code_hash AS k, MAX(code_text) AS text, MAX(last_ts) AS ts FROM code_user_stats "
                        "WHERE user_id=? GROUP BY code_hash ORDER BY ts DESC LIMIT ?", (uid, AS_ITEMS_MAX)).fetchall():
                    if allowed(r["text"]):
                        continue
                    others = conn.execute(
                        "SELECT user_id, MAX(user_name) AS name, SUM(total) AS n, GROUP_CONCAT(DISTINCT group_id) AS gids "
                        "FROM code_user_stats WHERE code_hash=? AND user_id!=? GROUP BY user_id LIMIT ?",
                        (r["k"], uid, limit + 1)).fetchall()
                    if others and len(others) <= limit:
                        items.append({"kind": "code", "key": r["k"], "label": r["text"] or r["k"], "users": [dict(o) for o in others]})
            if "mp_sends" in tables:
                allow_set = getattr(self, "_mp_allowed_set", lambda: set())()
                for r in conn.execute(
                        "SELECT s.content_hash AS k, MAX(s.app_key) AS app_key, MAX(a.name) AS name, MAX(c.title) AS title, "
                        "MAX(c.content) AS content, MAX(s.ts) AS ts FROM mp_sends s LEFT JOIN mp_apps a ON a.app_key = s.app_key "
                        "LEFT JOIN mp_contents c ON c.content_hash = s.content_hash WHERE s.user_id=? "
                        "GROUP BY s.content_hash ORDER BY ts DESC LIMIT ?", (uid, AS_ITEMS_MAX)).fetchall():
                    if str(r["app_key"] or "").casefold() in allow_set:
                        continue
                    others = conn.execute(
                        "SELECT user_id, MAX(user_name) AS name, COUNT(*) AS n, GROUP_CONCAT(DISTINCT group_id) AS gids "
                        "FROM mp_sends WHERE content_hash=? AND user_id!=? GROUP BY user_id LIMIT ?",
                        (r["k"], uid, limit + 1)).fetchall()
                    if others and len(others) <= limit:
                        label = (r["name"] or r["app_key"] or "小程序") + (f"：{r['title'] or r['content']}" if (r["title"] or r["content"]) else "")
                        items.append({"kind": "miniapp", "key": r["k"], "label": label, "users": [dict(o) for o in others]})
        black = getattr(self, "_user_black_set", None) or set()
        exempt = getattr(self, "_is_blacklist_exempt", None)
        exclude = set(exclude or ())
        related: Dict[str, dict] = {}
        for it in items:
            for o in it["users"]:
                ou = str(o["user_id"])
                rel = related.setdefault(ou, {"user_id": ou, "name": o.get("name") or "", "shared": [], "times": 0,
                                              "group_ids": set(), "blacklisted": ou in black or ou in exclude,
                                              "protected": bool(callable(exempt) and exempt(ou))})
                rel["name"] = rel["name"] or o.get("name") or ""
                rel["shared"].append({"kind": it["kind"], "label": it["label"][:200]})
                rel["times"] += int(o.get("n") or 0)
                rel["group_ids"].update(g for g in str(o.get("gids") or "").split(",") if g)
        out = sorted(related.values(), key=lambda x: (-len(x["shared"]), -x["times"]))
        for r in out:
            r["group_ids"] = sorted(r["group_ids"])
        return {"user_id": uid, "max_share": limit,
                "items": [{"kind": i["kind"], "label": i["label"][:300], "users": [str(o["user_id"]) for o in i["users"]]} for i in items],
                "related": out}

    # ------------------------------------------------------------------
    # 拉黑时触发
    # ------------------------------------------------------------------
    def _as_on_blacklisted(self, user_id: str, reason: str = "") -> None:
        """operation_log._bl_add 新拉黑一个人时调用：攒一下，后台一起算。"""
        if not self._cfg("assoc_alert_enabled", True):
            return
        pending = getattr(self, "_as_pending", None)
        if pending is None:
            pending = self._as_pending = {}
        pending[str(user_id)] = str(reason or "")
        if getattr(self, "_as_task", None) is not None and not self._as_task.done():
            return
        try:
            self._as_task = asyncio.get_running_loop().create_task(self._as_run())
        except RuntimeError:
            pass    # 没有事件循环（单独测试）：等下次再算

    async def _as_run(self) -> None:
        await asyncio.sleep(AS_DELAY)
        batch = dict(getattr(self, "_as_pending", {}) or {})
        self._as_pending = {}
        if not batch:
            return
        try:
            alerts = await asyncio.get_running_loop().run_in_executor(None, self._as_build, batch)
        except Exception as e:
            logger.warning(f"[GroupMgr] 查找关联账号失败: {e}")
            return
        for alert in alerts:
            await self._as_notify(alert)
        if getattr(self, "_as_pending", None):   # 算的时候又有人被拉黑
            self._as_task = asyncio.get_running_loop().create_task(self._as_run())

    def _as_build(self, batch: Dict[str, str]) -> List[dict]:
        """（线程里）对这一批被拉黑的人生成提醒。同一批里的人互相不算「还没拉黑」。"""
        self._as_init_db()
        alerts = []
        for uid, reason in batch.items():
            found = self._as_find(uid, exclude=set(batch))
            todo = [r for r in found["related"] if not r["blacklisted"] and not r["protected"]]
            if not todo:
                continue
            found["related"] = todo
            now = int(time.time())
            with self._storage._connect() as conn:
                cur = conn.execute("INSERT INTO assoc_alerts(ts, user_id, reason, data) VALUES(?,?,?,?)",
                                   (now, uid, reason[:300], json.dumps(found, ensure_ascii=False)))
                conn.execute("DELETE FROM assoc_alerts WHERE id NOT IN (SELECT id FROM assoc_alerts ORDER BY id DESC LIMIT ?)",
                             (AS_KEEP,))
                conn.commit()
            alert = {"id": int(cur.lastrowid), "ts": now, "user_id": uid, "reason": reason, "data": found}
            self._record_op("关联账号提醒", source="自动", target=uid, reason=reason[:200],
                            detail=f"{len(todo)} 个还没拉黑的号和他发过完全相同的内容：" +
                                   "、".join(r["user_id"] for r in todo[:20]))
            alerts.append(alert)
        return alerts

    async def _as_notify(self, alert: dict) -> None:
        targets = self._backup_targets("assoc", "") if hasattr(self, "_backup_targets") else []
        if not targets or not self._cfg("backup_enabled", True):
            return
        client = await self._get_client()
        if not client:
            return
        d = alert["data"]
        lines = [f"[关联账号提醒] {alert['user_id']} 被拉黑（{alert['reason'][:80] or '无原因'}）",
                 f"这些还没拉黑的号和他发过完全相同的内容：" + ("" if len(d["related"]) <= 15 else f"（共 {len(d['related'])} 个，下面列出 15 个）")]
        kinds = {"link": "链接", "code": "码", "miniapp": "小程序"}
        for r in d["related"][:15]:
            shared = "；".join(f"{kinds.get(s['kind'], s['kind'])} {s['label'][:60]}" for s in r["shared"][:3])
            lines.append(f"· {r['user_id']}{('（' + r['name'] + '）') if r['name'] else ''}：{shared}")
        lines.append("到管理面板「踢人与黑名单 → 关联账号提醒」里确认后一键处理。")
        text = "\n".join(lines)
        for t in targets:
            try:
                await self._call_group_api_result(client, "send_group_msg", "关联账号提醒", group_id=t,
                                                  message=[{"type": "text", "data": {"text": text}}])
            except Exception as e:
                logger.debug(f"[GroupMgr] 关联账号提醒发到 {t} 失败: {e}")

    # ------------------------------------------------------------------
    # WebUI
    # ------------------------------------------------------------------
    def _as_alerts(self, state: str = "open", limit: int = 100) -> dict:
        self._as_init_db()
        where = "state=''" if state == "open" else "1=1"
        black = getattr(self, "_user_black_set", None) or set()
        with self._storage._connect() as conn:
            rows = conn.execute(f"SELECT * FROM assoc_alerts WHERE {where} ORDER BY id DESC LIMIT ?",
                                (min(max(int(limit), 1), 500),)).fetchall()
            open_n = int(conn.execute("SELECT COUNT(*) FROM assoc_alerts WHERE state=''").fetchone()[0] or 0)
        items = []
        for r in rows:
            try:
                data = json.loads(r["data"] or "{}")
            except ValueError:
                data = {}
            for rel in data.get("related") or []:       # 之后已经被拉黑的标出来
                rel["blacklisted"] = rel["user_id"] in black
            items.append({"id": r["id"], "ts": r["ts"], "user_id": r["user_id"], "reason": r["reason"], "state": r["state"],
                          "handled_ts": r["handled_ts"], "note": r["note"], "data": data})
        return {"items": items, "open": open_n, "enabled": bool(self._cfg("assoc_alert_enabled", True)),
                "max_share": self._as_max_share()}

    def _as_handle(self, alert_id: int, state: str, note: str = "", source: str = "WebUI", operator: str = "") -> str:
        if state not in ("done", "ignored", ""):
            return "state 只能是 done / ignored"
        self._as_init_db()
        with self._storage._connect() as conn:
            n = conn.execute("UPDATE assoc_alerts SET state=?, handled_ts=?, note=? WHERE id=?",
                             (state, int(time.time()) if state else 0, str(note or "")[:200], int(alert_id))).rowcount
            conn.commit()
        if not n:
            return "提醒不存在"
        if state:
            self._record_op("处理关联账号提醒", source=source, operator=operator,
                            detail=f"#{alert_id} {'已处理' if state == 'done' else '忽略'}" + (f"：{note}" if note else ""))
        return ""
