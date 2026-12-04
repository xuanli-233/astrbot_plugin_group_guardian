# -*- coding: utf-8 -*-
import asyncio
import time
from collections import deque
from typing import Dict, Tuple

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

from .commands import CommandsMixin
from .constants import PLUGIN_NAME, PLUGIN_VERSION
from .group_blacklist import GroupBlacklistMixin
from .group_broadcast import GroupBroadcastMixin
from .group_directory import GroupDirectoryMixin
from .code_pipeline import CodePipelineMixin
from .duplicate_members import DuplicateMemberMixin
from .operation_log import OperationLogMixin
from .group_name_task import GroupNameTaskMixin
from .image_recognizer import ImageRecognizerMixin
from .keyword_guard import KeywordGuardMixin
from .leave_recall import LeaveRecallMixin
from .leave_files import LeaveFilesMixin
from .join_lock import JoinLockMixin
from .leave_log import LeaveLogMixin
from .code_limit import CodeLimitMixin
from .card_parse import CardParseMixin
from .group_msg_mask import MsgMaskMixin
from .bot_notify import BotNotifyMixin
from .backup_routes import BackupRoutesMixin
from .live_log import LiveLogMixin
from .batch_queue import BatchQueueMixin
from .code_board import CodeBoardMixin
from .auto_accept import AutoAcceptMixin
from .message_backup import MessageBackupMixin
from .media_store import MediaStoreMixin
from .rule_groups import RuleGroupMixin
from .miniapp import MiniAppMixin
from .link_guard import LinkGuardMixin
from .command_center import CommandCenterMixin
from .group_files import GroupFilesMixin
from .member_lookup import MemberLookupMixin
from .owner_blacklist import OwnerBlacklistMixin
from .storage_admin import StorageAdminMixin
from .retention import RetentionMixin
from .name_guard import NameGuardMixin
from .assoc import AssocMixin
from .report import ReportMixin
from .web_minimal import MinimalWebMixin
from .membership import MembershipMixin
from .moderation import ModerationMixin
from .onebot import OneBotMixin
from .scheduler import SchedulerMixin
from .storage import SQLiteStorage
from .utils import UtilitiesMixin
from .web import WebMixin
from .web_identity import WebIdentityMixin


@register(PLUGIN_NAME, "zhaisir（原作者）、xuanli-233（二次开发）", "QQ群智能守护者（精简版）- 多群管理工具集", PLUGIN_VERSION, "https://github.com/xuanli-233/astrbot_plugin_group_guardian")
class Main(ModerationMixin, MembershipMixin, GroupBlacklistMixin, LeaveRecallMixin, LeaveFilesMixin, JoinLockMixin, LeaveLogMixin, LiveLogMixin, BatchQueueMixin, CodeBoardMixin, AutoAcceptMixin, MsgMaskMixin, BotNotifyMixin, GroupBroadcastMixin, GroupNameTaskMixin, GroupDirectoryMixin, DuplicateMemberMixin, OperationLogMixin, KeywordGuardMixin, CodeLimitMixin, CardParseMixin, CodePipelineMixin, ImageRecognizerMixin, MessageBackupMixin, BackupRoutesMixin, MediaStoreMixin, RuleGroupMixin, MiniAppMixin, LinkGuardMixin, CommandCenterMixin, GroupFilesMixin, MemberLookupMixin, OwnerBlacklistMixin, StorageAdminMixin, RetentionMixin, NameGuardMixin, AssocMixin, ReportMixin, SchedulerMixin, MinimalWebMixin, WebMixin, WebIdentityMixin, OneBotMixin, UtilitiesMixin, Star):
    """插件主类。所有 AstrBot 装饰器注册入口，业务逻辑委托给 mixin 模块。"""

    def __init__(self, context: Context, config: AstrBotConfig = None):
        # AstrBot 每次加载/重载插件时通过 @register 实例化本类，注入 context 和 WebUI 配置对象(config)。
        super().__init__(context)
        self.config = config or {}
        # 读取 _conf_schema.json 到 _config_schema，供 WebUI 渲染配置面板
        self._config_schema = self._load_config_schema()
        self._client = None
        # StarTools.get_data_dir() 由框架分配持久化目录(data/plugin_data/插件名/)，更新插件时不会覆盖
        self._data_dir = StarTools.get_data_dir()
        self._storage = SQLiteStorage(self._data_dir, self._get_plugin_dir())
        self._storage.initialize()
        # 多群独立配置缓存：{group_id: {key: value(str)}}，按群懒加载，WebUI 改配置后失效
        self._group_cfg_cache = {}
        # bot 自身 QQ 号缓存（用于群管操作前置权限检测）
        self._bot_uin_cache = 0
        # 单群管理类名单（群白/群黑/用户黑/用户白/管理员）：v2.4.0 起以 SQLite 为准，
        # 首次启动自动从旧 config 迁移。下面会填充 group_white_list / _group_white_set 等内存结构。
        self._migrate_and_load_managed_lists()
        # 保留时长从「天」改为「小时」：旧配置换算一次（retention.py）
        try:
            self._ret_migrate()
        except Exception as e:
            logger.warning(f"[GroupMgr] 换算保留时长失败: {e}")
        # 同步 AstrBot 全局管理员到插件 admin_list（写入 DB managed_lists + 内存）
        self._sync_astrbot_admins()
        self.auto_moderate_enabled = self.config.get("auto_moderate_enabled", True)
        # 审核日志环形缓存 + 自增ID：日志 500 条封顶，持久化到 SQLite
        self._moderation_logs = deque(self._load_logs(), maxlen=500)
        self._next_log_id = max(self._init_next_log_id(), self._storage.max_log_id() + 1)
        # 日志写出节流：_last_log_save + asyncio 定时任务，避免每次审核都写盘
        self._last_log_save = 0.0
        self._log_save_task = None
        # 管理员角色缓存：存"角色字符串"，TTL 10 秒（F5 下管理后最多 10 秒失效）
        self._admin_role_cache: Dict[str, Tuple[str, float]] = {}
        # 过期后先返回旧值并后台刷新（见 _get_member_role），管理员变动通知会立即失效，
        # 因此不必用很短的 TTL 换取"下管理"及时生效。
        self._admin_role_cache_ttl = 30.0
        # 插件启动时间：启动一段时间后本地消息记录已完整，退群撤回 / 退群记录不再拉群历史
        self._plugin_started_at = time.time()
        # 当日统计缓存，reset 键是 today_start 时间戳，跨日自动清零
        self._stats_cache = {"today_start": 0, "blocked": 0, "passed": 0, "total": 0, "group_stats": {}, "user_stats": {}}
        # WebUI 慢接口缓存：群列表/成员列表依赖 OneBot API，短 TTL 避免页面切换时反复阻塞。
        self._web_group_cache = {"ts": 0.0, "data": []}
        self._web_member_cache = {}
        # 图片下载（二维码 / 葵花码识别、OCR）的并发闸门与 HTTP 会话
        self._init_image_audit_resources()
        # 注册 WebUI 面板所需的 Quart 路由
        self._register_web_apis()
        # 后台任务：群名定时 / 倒计时、群成员缓存补齐、批量任务执行器
        self._init_scheduler()
        self._start_scheduler()

    async def terminate(self):
        await self._stop_scheduler()
        # 一次性后台任务（机器人角色补查等）卸载时取消并等待收尾，避免热重载后在旧实例上继续跑
        adhoc = []
        for attr in ("_bot_role_tasks", "_lr_tasks", "_ll_tasks", "_aa_tasks", "_mm_tasks", "_cb_tasks", "_cs_tasks", "_ms_tasks", "_mp_tasks", "_gf_tasks", "_jl_tasks", "_lk_tasks", "_hg_tasks",
                     "_bl_scan_tasks", "_dir_tasks"):
            adhoc.extend(getattr(self, attr, None) or ())
        # 热路径查询合并（single_flight）中尚未完成的协议端查询
        for attr in ("_bot_role_inflight", "_member_role_inflight", "_official_bot_inflight"):
            adhoc.extend((getattr(self, attr, None) or {}).values())
        for task in adhoc:
            if not task.done():
                task.cancel()
        if adhoc:
            await asyncio.gather(*adhoc, return_exceptions=True)
        await self._close_image_audit_resources()
        await self._lk_close()
        logger.info("[GroupMgr] 插件卸载，SQLite 存储已自动持久化")

    async def _search_keyword_in_messages(self, event: AstrMessageEvent, group_id: str, keyword: str, days: int, search_type: str = "all") -> Tuple[int, list]:
        return await CommandsMixin._search_keyword_in_messages(self, event, group_id, keyword, days, search_type)

    # 命令注册区：新增普通命令时，请在 commands.py 写业务逻辑，再在这里添加显式转发入口，
    # 并在 command_center.COMMANDS 里登记（分类、说明、最宽权限）。每个入口都先过 _cmd_guarded：
    # WebUI「指令管理」里的开关和「谁能用」在这里生效（command_center.py）。
    @filter.command("指令列表")
    async def cmd_command_list(self, event: AstrMessageEvent):
        '''查看自己能用的群管指令'''
        async for item in self._cmd_guarded(event, "指令列表", CommandCenterMixin.cmd_command_list(self, event)):
            yield item

    @filter.command("字数统计")
    async def word_count(self, event: AstrMessageEvent):
        '''统计群内关键词出现次数'''
        async for item in self._cmd_guarded(event, "字数统计", CommandsMixin.word_count(self, event)):
            yield item

    @filter.command("群统计")
    async def group_stats(self, event: AstrMessageEvent):
        '''显示群内今日消息统计和活跃排行'''
        async for item in self._cmd_guarded(event, "群统计", CommandsMixin.group_stats(self, event)):
            yield item

    # 管理命令注册区：权限校验由插件内部 _is_admin / _is_plugin_admin 统一处理，
    # 不使用框架级 @filter.permission_type(ADMIN)，否则会阻断插件管理员/群主/群超管等非 AstrBot 全局管理员。
    @filter.command("搜索成员")
    async def search_member(self, event: AstrMessageEvent):
        '''按昵称或QQ号搜索群成员'''
        async for item in self._cmd_guarded(event, "搜索成员", CommandsMixin.search_member(self, event)):
            yield item

    @filter.command("撤回最新消息")
    async def recall_last(self, event: AstrMessageEvent):
        '''撤回群内最新一条或多条消息'''
        async for item in self._cmd_guarded(event, "撤回最新消息", CommandsMixin.recall_last(self, event)):
            yield item

    @filter.command("禁言")
    async def cmd_ban(self, event: AstrMessageEvent):
        '''禁言指定群成员。用法: /禁言 <QQ号或@某人> <分钟>'''
        async for item in self._cmd_guarded(event, "禁言", CommandsMixin.cmd_ban(self, event)):
            yield item

    @filter.command("解禁")
    async def cmd_unban(self, event: AstrMessageEvent):
        '''解除指定群成员禁言。用法: /解禁 <QQ号或@某人>'''
        async for item in self._cmd_guarded(event, "解禁", CommandsMixin.cmd_unban(self, event)):
            yield item

    @filter.command("踢人")
    async def cmd_kick(self, event: AstrMessageEvent):
        '''将成员移出群聊。用法: /踢人 <QQ号或@某人>'''
        async for item in self._cmd_guarded(event, "踢人", CommandsMixin.cmd_kick(self, event)):
            yield item

    @filter.command("全体禁言")
    async def cmd_whole_ban(self, event: AstrMessageEvent):
        '''开启或关闭全员禁言。用法: /全体禁言 开启/关闭'''
        async for item in self._cmd_guarded(event, "全体禁言", CommandsMixin.cmd_whole_ban(self, event)):
            yield item

    @filter.command("设置名片")
    async def cmd_set_card(self, event: AstrMessageEvent):
        '''修改成员群名片。用法: /设置名片 <QQ号或@某人> <新名称>'''
        async for item in self._cmd_guarded(event, "设置名片", CommandsMixin.cmd_set_card(self, event)):
            yield item

    @filter.command("发公告")
    async def cmd_send_notice(self, event: AstrMessageEvent):
        '''发布群公告。用法: /发公告 <内容>'''
        async for item in self._cmd_guarded(event, "发公告", CommandsMixin.cmd_send_notice(self, event)):
            yield item

    @filter.command("删公告")
    async def cmd_delete_notice(self, event: AstrMessageEvent):
        '''删除群公告。用法: /删公告 <公告ID>'''
        async for item in self._cmd_guarded(event, "删公告", CommandsMixin.cmd_delete_notice(self, event)):
            yield item

    @filter.command("公告列表")
    async def cmd_list_notices(self, event: AstrMessageEvent):
        '''查看群公告列表'''
        async for item in self._cmd_guarded(event, "公告列表", CommandsMixin.cmd_list_notices(self, event)):
            yield item

    @filter.command("文件列表")
    async def cmd_list_files(self, event: AstrMessageEvent):
        '''查看群文件列表'''
        async for item in self._cmd_guarded(event, "文件列表", CommandsMixin.cmd_list_files(self, event)):
            yield item

    @filter.command("删文件")
    async def cmd_delete_file(self, event: AstrMessageEvent):
        '''删除群文件。用法: /删文件 <文件ID>'''
        async for item in self._cmd_guarded(event, "删文件", CommandsMixin.cmd_delete_file(self, event)):
            yield item

    @filter.command("成员列表")
    async def cmd_member_list(self, event: AstrMessageEvent):
        '''查看群成员列表'''
        async for item in self._cmd_guarded(event, "成员列表", CommandsMixin.cmd_member_list(self, event)):
            yield item

    @filter.command("禁言列表")
    async def cmd_banned_list(self, event: AstrMessageEvent):
        '''查看当前被禁言的成员'''
        async for item in self._cmd_guarded(event, "禁言列表", CommandsMixin.cmd_banned_list(self, event)):
            yield item

    @filter.command("群名")
    async def cmd_set_name(self, event: AstrMessageEvent):
        '''修改群聊名称。用法: /群名 <新群名>'''
        async for item in self._cmd_guarded(event, "群名", CommandsMixin.cmd_set_name(self, event)):
            yield item

    @filter.command("头衔")
    async def cmd_set_title(self, event: AstrMessageEvent):
        '''设置成员专属头衔。用法: /头衔 <QQ号> <头衔名>'''
        async for item in self._cmd_guarded(event, "头衔", CommandsMixin.cmd_set_title(self, event)):
            yield item

    @filter.command("设精华")
    async def cmd_set_essence(self, event: AstrMessageEvent):
        '''设置精华消息。用法: /设精华 <消息ID>'''
        async for item in self._cmd_guarded(event, "设精华", CommandsMixin.cmd_set_essence(self, event)):
            yield item

    @filter.command("取消精华")
    async def cmd_del_essence(self, event: AstrMessageEvent):
        '''取消精华消息。用法: /取消精华 <消息ID>'''
        async for item in self._cmd_guarded(event, "取消精华", CommandsMixin.cmd_del_essence(self, event)):
            yield item

    # 设置管理：权限在方法内精细校验（白名单群群主 / 插件管理员），故不加框架级 ADMIN 限制
    @filter.command("设置管理")
    async def cmd_set_admin(self, event: AstrMessageEvent):
        '''设置群管理员。用法: /设置管理 @某人 或 <QQ号> [设置/取消]'''
        async for item in self._cmd_guarded(event, "设置管理", CommandsMixin.cmd_set_admin(self, event, default_enable=True)):
            yield item

    @filter.command("取消管理")
    async def cmd_unset_admin(self, event: AstrMessageEvent):
        '''取消群管理员。用法: /取消管理 @某人 或 <QQ号>（Issue #40）'''
        async for item in self._cmd_guarded(event, "取消管理", CommandsMixin.cmd_set_admin(self, event, default_enable=False)):
            yield item

    @filter.command("加群方式")
    async def cmd_join_verify(self, event: AstrMessageEvent):
        '''修改入群验证方式。用法: /加群方式 <需要验证/允许/禁止>'''
        async for item in self._cmd_guarded(event, "加群方式", CommandsMixin.cmd_join_verify(self, event)):
            yield item

    @filter.command("自动审核")
    async def cmd_auto_moderate(self, event: AstrMessageEvent):
        '''开关智能审核功能。用法: /自动审核 开启/关闭/状态'''
        async for item in self._cmd_guarded(event, "自动审核", CommandsMixin.cmd_auto_moderate(self, event)):
            yield item

    @filter.command("设置管理插件")
    async def cmd_plugin_admin(self, event: AstrMessageEvent):
        '''管理插件管理员列表。用法: /设置管理插件 <QQ号> 添加/移除'''
        async for item in self._cmd_guarded(event, "设置管理插件", CommandsMixin.cmd_plugin_admin(self, event)):
            yield item

    @filter.command("批量撤回")
    async def recall_all(self, event: AstrMessageEvent):
        '''批量撤回最近消息。用法: /批量撤回 [条数] 或 /批量撤回 @用户 [条数]'''
        async for item in self._cmd_guarded(event, "批量撤回", CommandsMixin.recall_all(self, event)):
            yield item

    # 群成员缓存顺带更新（发送者身份 / 群名片 / 昵称），以及退群撤回 / 退群记录：记录每条群消息（撤回只记 ID 与时间；退群记录另存最近 N 条的文字摘要，只在内存）。
    # 注册在审核入口之前，保证被审核撤回、stop_event 的消息也已记下。功能关闭时不记录。
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_track_group_message(self, event: AiocqhttpMessageEvent):
        try:
            # 群成员缓存：消息自带发送者的身份、群名片、昵称，变了就更新（group_directory.py）
            GroupDirectoryMixin._dir_learn_from_event(self, event)
        except Exception as e:
            logger.debug(f"[GroupMgr] 用消息更新群成员缓存出错: {e}")
        try:
            gid = self._get_group_id(event)
            if gid and self._cfg("leave_recall_enabled", False, group_id=gid):
                LeaveRecallMixin._lr_track_event(self, event)
            if gid and self._cfg("leave_log_enabled", True, group_id=gid):
                LeaveLogMixin._ll_track_event(self, event)
        except Exception as e:
            logger.debug(f"[GroupMgr] 记录群消息出错: {e}")
    # 成员举报（report.py）：引用一条消息并 @机器人 = 举报，发到转发群；转发群里回复举报通知「踢 / 拉黑 / 撤回 / 忽略」= 处理。
    # 注册在群主 @拉黑、审核入口之前；处理了就 stop_event，其它消息原样往下走。
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_member_report(self, event: AiocqhttpMessageEvent):
        try:
            reply = await ReportMixin._rp_handle(self, event)
        except Exception as e:
            logger.warning(f"[GroupMgr] 成员举报处理出错: {e}")
            return
        if reply is None:
            return
        if reply:
            yield event.plain_result(reply)
        event.stop_event()

    # 群主 @ 全群拉黑（owner_blacklist.py）：「@某人 全群拉黑 理由」；群主 / 插件管理员单独 @机器人 拿到指令帮助。
    # 注册在审核入口之前；处理了就 stop_event，其它消息原样往下走。
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_owner_at_blacklist(self, event: AiocqhttpMessageEvent):
        try:
            reply = await OwnerBlacklistMixin._ob_handle(self, event)
        except Exception as e:
            logger.warning(f"[GroupMgr] 群主@拉黑处理出错: {e}")
            return
        if reply is None:
            return
        if reply:
            yield event.plain_result(reply)
        event.stop_event()

    # 消息监听注册区：审核主流程由 moderation.py 实现，这里只负责注册事件入口。
    # moderation._handle_message 是 async generator，必须用 async for/yield 转发，不能 await。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _handle_message(self, event: AiocqhttpMessageEvent):
        # 实时日志（live_log.py）：登记本条消息，处理过程中各步骤更新进度，结束时写入结果与耗时
        live = LiveLogMixin._live_begin(self, event)
        try:
            async for item in ModerationMixin._handle_message(self, event):
                yield item
        except Exception as e:
            LiveLogMixin._live_end(live, error=e)
            raise
        finally:
            stopped = False
            try:
                stopped = bool(event.is_stopped())
            except Exception:
                pass
            LiveLogMixin._live_end(live, stopped=stopped)

    # 机器人进群 / 新好友推送到备份群（bot_notify.py）。注册在加群 / 好友申请处理之前：
    # 自动同意会 stop_event，之后的监听收不到好友申请，验证消息就记不下来了。广播型，不 stop_event。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_bot_event_notify(self, event: AiocqhttpMessageEvent):
        try:
            await BotNotifyMixin._handle_bot_event_notify(self, event)
        except Exception as e:
            logger.warning(f"[GroupMgr] 推送进群 / 加好友到备份群出错: {e}")

    # F1 入群自动审核：监听加群申请事件（与 _handle_message 共用 ALL 监听，互不干扰）。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_group_request(self, event: AiocqhttpMessageEvent):
        if not self._is_group_request_event(event):
            return
        try:
            # 机器人被邀请进群（sub_type=invite）：开启自动接受时由 auto_accept.py 处理，不走入群审核
            if await AutoAcceptMixin._handle_group_invite(self, event):
                event.stop_event()
                return
            # 踢人后暂停加群（协议端不能改加群方式时）：暂停期间的加群申请直接拒绝，不再走入群审核
            if await JoinLockMixin._jl_reject_request(self, event):
                event.stop_event()
                return
            handled = await MembershipMixin._handle_group_request(self, event)
            if handled:
                event.stop_event()
        except Exception as e:
            logger.warning(f"[GroupMgr] 入群审核出错: {e}")

    # 自动同意好友申请（auto_accept.py，默认关闭）
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_friend_request(self, event: AiocqhttpMessageEvent):
        if not AutoAcceptMixin._aa_is_friend_request(self, event):
            return
        try:
            if await AutoAcceptMixin._handle_friend_request(self, event):
                event.stop_event()
        except Exception as e:
            logger.warning(f"[GroupMgr] 处理好友申请出错: {e}")

    # 管理员任免（group_admin 通知）：可能涉及机器人自己，立即失效该群的机器人 / 成员角色缓存，
    # 让「机器人被设为管理员后恢复处理」不必等缓存过期。广播型通知，不 stop_event。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_group_admin_change(self, event: AiocqhttpMessageEvent):
        raw = self._get_raw_event(event)
        if not (isinstance(raw, dict) and raw.get("post_type") == "notice"
                and raw.get("notice_type") == "group_admin"):
            return
        try:
            self._invalidate_bot_role(raw.get("group_id"))
            self._invalidate_member_roles(raw.get("group_id"))
        except Exception as e:
            logger.debug(f"[GroupMgr] 失效机器人角色缓存失败: {e}")

    # 机器人进新群后，把这个群的消息设为「接收消息但不提醒」（group_msg_mask.py，默认关）。广播型通知，不 stop_event。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_bot_join_msg_mask(self, event: AiocqhttpMessageEvent):
        try:
            await MsgMaskMixin._handle_bot_join_msg_mask(self, event)
        except Exception as e:
            logger.warning(f"[GroupMgr] 进群设置消息接收方式出错: {e}")

    # 群成员缓存：入群 / 退群 / 被踢 / 管理员任免 / 改名片通知实时更新本地缓存。广播型通知，不 stop_event。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_directory_notice(self, event: AiocqhttpMessageEvent):
        try:
            await GroupDirectoryMixin._dir_handle_notice(self, event)
        except Exception as e:
            logger.debug(f"[GroupMgr] 群成员缓存更新出错: {e}")

    # 退群记录：成员主动退群 / 被踢时记下时间、群、退群前的最近 N 条消息。必须注册在退群自动拉黑之前
    # （拉黑按退群记录计次）。广播型通知，不 stop_event。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_member_leave_log(self, event: AiocqhttpMessageEvent):
        try:
            await LeaveLogMixin._handle_leave_log(self, event)
        except Exception as e:
            logger.warning(f"[GroupMgr] 退群记录出错: {e}")

    # 退群自动拉黑：成员主动退群（group_decrease / leave）时加入插件用户黑名单。广播型通知，不 stop_event。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_member_leave_blacklist(self, event: AiocqhttpMessageEvent):
        try:
            await GroupBlacklistMixin._handle_member_leave_blacklist(self, event)
        except Exception as e:
            logger.warning(f"[GroupMgr] 退群拉黑处理出错: {e}")

    # 退群撤回：成员主动退群 / 被踢后，后台撤回其最近 N 条、最近 M 分钟的消息。广播型通知，不 stop_event。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_member_leave_recall(self, event: AiocqhttpMessageEvent):
        try:
            await LeaveRecallMixin._handle_leave_recall(self, event)
        except Exception as e:
            logger.warning(f"[GroupMgr] 退群撤回处理出错: {e}")

    # 退群删文件：成员主动退群 / 被踢后，后台删除他上传的群文件。广播型通知，不 stop_event。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_member_leave_files(self, event: AiocqhttpMessageEvent):
        try:
            await LeaveFilesMixin._handle_leave_files(self, event)
        except Exception as e:
            logger.warning(f"[GroupMgr] 退群删文件处理出错: {e}")

    # 踢人后暂停加群：成员被踢后把群改成禁止加群几小时，到点恢复（join_lock.py，默认关）。广播型通知，不 stop_event。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_member_kick_join_lock(self, event: AiocqhttpMessageEvent):
        try:
            await JoinLockMixin._handle_kick_join_lock(self, event)
        except Exception as e:
            logger.warning(f"[GroupMgr] 踢人后暂停加群处理出错: {e}")

    # 黑名单用户被邀请等方式绕过加群申请入群时，立即踢出并原生拉黑。
    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def _on_blacklisted_member_join(self, event: AiocqhttpMessageEvent):
        try:
            await GroupBlacklistMixin._handle_blacklisted_join(self, event)
        except Exception as e:
            logger.warning(f"[GroupMgr] 黑名单入群处理出错: {e}")

    # F4 批量管理指令
    @filter.command("批量禁言")
    async def cmd_batch_ban(self, event: AstrMessageEvent):
        '''批量禁言多人。用法: /批量禁言 <QQ1> <QQ2> ... [时长分钟]'''
        async for item in self._cmd_guarded(event, "批量禁言", CommandsMixin.cmd_batch_ban(self, event)):
            yield item

    @filter.command("批量踢人")
    async def cmd_batch_kick(self, event: AstrMessageEvent):
        '''批量踢出多人。用法: /批量踢人 <QQ1> <QQ2> ...'''
        async for item in self._cmd_guarded(event, "批量踢人", CommandsMixin.cmd_batch_kick(self, event)):
            yield item

    @filter.command("批量踢黑")
    async def cmd_batch_kick_block(self, event: AstrMessageEvent):
        '''在当前群批量踢出并拉黑（拒绝再次加群）。用法: /批量踢黑 <QQ1> <QQ2> ...'''
        async for item in self._cmd_guarded(event, "批量踢黑", GroupBlacklistMixin.cmd_batch_kick_block(self, event)):
            yield item

    @filter.command("全群踢人")
    async def cmd_kick_all_groups(self, event: AstrMessageEvent):
        '''在所有管理的群踢出这些人（仅插件管理员）。用法: /全群踢人 <QQ1> <QQ2> ...'''
        async for item in self._cmd_guarded(event, "全群踢人", GroupBlacklistMixin.cmd_kick_all_groups(self, event, block=False)):
            yield item

    @filter.command("全群踢黑")
    async def cmd_kick_block_all_groups(self, event: AstrMessageEvent):
        '''在所有管理的群踢出并拉黑，同时加入用户黑名单（仅插件管理员）。用法: /全群踢黑 <QQ1> <QQ2> ...'''
        async for item in self._cmd_guarded(event, "全群踢黑", GroupBlacklistMixin.cmd_kick_all_groups(self, event, block=True)):
            yield item

    # 批量发布（group_broadcast.py）：LuckyLilliaBot 无群待办接口，待办用置顶 + 需确认的公告替代
    @filter.command("全群公告")
    async def cmd_broadcast_notice(self, event: AstrMessageEvent):
        '''批量发布群公告（仅插件管理员）。用法: /全群公告 [群号,群号] [-置顶] [-确认] [-新人] [-弹窗] 内容'''
        async for item in self._cmd_guarded(event, "全群公告", GroupBroadcastMixin.cmd_broadcast_notice(self, event, todo=False)):
            yield item

    @filter.command("全群待办")
    async def cmd_broadcast_todo(self, event: AstrMessageEvent):
        '''批量发布待办公告：置顶 + 需确认 + 弹窗（仅插件管理员）。用法: /全群待办 [群号,群号] 内容'''
        async for item in self._cmd_guarded(event, "全群待办", GroupBroadcastMixin.cmd_broadcast_notice(self, event, todo=True)):
            yield item

    @filter.command("确认发布")
    async def cmd_broadcast_confirm(self, event: AstrMessageEvent):
        '''确认执行 /全群公告 或 /全群待办'''
        async for item in self._cmd_guarded(event, "确认发布", GroupBroadcastMixin.cmd_broadcast_confirm(self, event)):
            yield item

    @filter.command("取消发布")
    async def cmd_broadcast_cancel(self, event: AstrMessageEvent):
        '''取消待确认的 /全群公告 或 /全群待办'''
        async for item in self._cmd_guarded(event, "取消发布", GroupBroadcastMixin.cmd_broadcast_cancel(self, event)):
            yield item

    @filter.command("待办确认情况")
    async def cmd_todo_ack_status(self, event: AstrMessageEvent):
        '''查看最近一次待办公告在各群的确认人数'''
        async for item in self._cmd_guarded(event, "待办确认情况", GroupBroadcastMixin.cmd_todo_ack_status(self, event)):
            yield item

    # 群名任务（group_name_task.py）
    @filter.command("群名后缀")
    async def cmd_group_suffix(self, event: AstrMessageEvent):
        '''批量改群名后缀（仅插件管理员）。用法: /群名后缀 <后缀|清除> [定时 YYYY-MM-DD HH:MM] [群号,群号]'''
        async for item in self._cmd_guarded(event, "群名后缀", GroupNameTaskMixin.cmd_group_suffix(self, event)):
            yield item

    @filter.command("群名倒计时")
    async def cmd_group_countdown(self, event: AstrMessageEvent):
        '''群名倒计时（仅插件管理员）。用法: /群名倒计时 <YYYY-MM-DD> <模板含{days}> [群号,群号] | 列表 | 停止 | 立即更新'''
        async for item in self._cmd_guarded(event, "群名倒计时", GroupNameTaskMixin.cmd_group_countdown(self, event)):
            yield item

    # F5 群管理员授权开关指令
    @filter.command("群管理授权")
    async def cmd_group_admin_grant(self, event: AstrMessageEvent):
        '''群管理员授权开关。用法: /群管理授权 开启/关闭/状态'''
        async for item in self._cmd_guarded(event, "群管理授权", CommandsMixin.cmd_group_admin_grant(self, event)):
            yield item

    # F5 群主移除/恢复本群某群管的 bot 权限（权限在方法内校验：群主或插件管理员）
    @filter.command("移除群管权限")
    async def cmd_revoke_admin_perm(self, event: AstrMessageEvent):
        '''群主移除本群某群管的bot管理权限。用法: /移除群管权限 <QQ号>'''
        async for item in self._cmd_guarded(event, "移除群管权限", CommandsMixin.cmd_revoke_admin_perm(self, event, restore=False)):
            yield item

    @filter.command("恢复群管权限")
    async def cmd_restore_admin_perm(self, event: AstrMessageEvent):
        '''群主恢复本群某群管的bot管理权限。用法: /恢复群管权限 <QQ号>'''
        async for item in self._cmd_guarded(event, "恢复群管权限", CommandsMixin.cmd_revoke_admin_perm(self, event, restore=True)):
            yield item

    @filter.command("回复撤回")
    async def cmd_recall_reply(self, event: AstrMessageEvent):
        '''引用一条消息并发送本指令，撤回被引用的消息（Issue #36）'''
        async for item in self._cmd_guarded(event, "回复撤回", CommandsMixin.cmd_recall_reply(self, event)):
            yield item
