"""
astrbot_plugin_impression（交互印象）
为每个人（按用户ID全局）维护一段「我（AI）对这个人的印象」，在每次 LLM 交互时把该印象作为提示词注入。

核心特性：
  - 印象以第一人称自述口吻生成（"我记得…" "你给我的感觉是…"），
    严格禁止他/她/该用户/机器人等第三人称叙述；
  - 生成结构化 JSON（summary / topics / key_facts / sentiment），summary 可直接注入提示词；
  - 印象全局可用：同一个人的印象在所有群聊和私聊中共享（按用户ID而非会话ID存储）；
  - 可按交互次数触发总结（如每5次交互总结一次），到次数直接生成跳过决定LLM；
  - 每次总结和上一轮同id总结合并（增量更新），只保留最近N条总结历史（默认3条）；
  - 每次和同一个人聊天时都会注入印象，无注入频次限制。

工作流程：
  1. on_llm_request：
     a) 若该用户已有印象 → 注入到 system_prompt / message_str；
     b) 交互计数 +1；
     c) 若配置了 summary_trigger_count 且达到次数 → 直接触发生成；
     d) 否则按 decide_interval 节流触发「决定LLM → 生成LLM」流程。
  2. 生成流程（异步，不阻塞主请求）：
     a) 等待 decide_after_seconds 秒，让本次 AI 回复写入对话历史；
     b) 读取最近对话历史；
     c) 若 summary_trigger_count > 0 → 跳过决定LLM，直接生成；
       否则调用「决定LLM」判断是否需要更新；
     d) 调用「生成印象LLM」，传入上一轮总结做增量合并，生成新印象；
     e) 新印象追加到 history 列表，只保留最近 max_history_count 条。

用户 key：
  user:<sender_id>  （全局，群聊/私聊统一）
"""

import asyncio
import json
import os
import re
import time
from datetime import datetime
from typing import Any, Optional

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, json_response, request

PLUGIN_NAME = "astrbot_plugin_impression"
DATA_FILENAME = "summary_data.json"

DEFAULT_HEADER = (
    "以下是我对这个人的当前印象（每次和这个人聊天我都会以此为参考来保持语气和记忆连贯）："
)

DEFAULT_SUMMARY_PROMPT = (
    "你是一名「AI印象助理」，需要严格基于下面给出的「我（AI本人）的人设」，"
    "以第一人称视角生成一段「我对这个人的印象」文本，"
    "用于在我每次回复这个人时注入到提示词，保持语气和记忆连贯。\n\n"
    "⚠️ 绝对禁止（违反任意一条即视为不合格输出）：\n"
    "- 禁止在印象中自我介绍或编造任何AI默认身份（如 Agnes / Sapiens AI / 模型名 / 开发者名称 等），"
    "我是谁完全由「我的人设」字段决定，不要去设想我叫什么名字、由谁开发。\n"
    "- 禁止使用第三人称代词：禁止出现「他/她/该用户/用户本人/这个用户/机器人本身/模型/AI本身」等旁观者口吻。\n"
    "- 禁止凭空捏造不存在的经历、情绪或关系。\n\n"
    "输入信息：\n"
    "- 【我的人设】：我（AI）当前使用的人设设定（语气、称呼、性格、背景等，必须严格遵守）\n"
    "- 【首次记录名称】：我第一次见到这个人时他用的名称（永久固定，作为身份锚点）\n"
    "- 【最新名称】：这个人当前在用的名称（可能改名了）\n"
    "- 【偏好名称】：这个人希望我称呼他用的名称（优先级最高，可能为空表示沿用首次/最新名称）\n"
    "- 这个人的ID\n"
    "- 我之前对这个人的印象（如有，含上一轮总结）\n"
    "- 最近对话内容（用户消息与我（AI）的回复）\n\n"
    "名称处理规则：\n"
    "1. 生成印象时，可自由决定在 summary 哪里提及这个人的名称；如果决定不提及，则放在正文开头一行："
    "「【这是关于XX的印象：】」（XX 用偏好名称 > 首次记录名称 > 最新名称 的优先级选取）。\n"
    "2. 如果在最近对话中明确识别到这个人要求改名（如「叫我XX」「我改名为XX」「以后叫我XX」），"
    "请在输出 JSON 的 preferred_name 字段填入新名称；否则填 null 表示不更改。\n"
    "3. 不要把旧名称从印象里抹除，改名只在 preferred_name 字段体现，正文里可顺带提及「以前叫XX」。\n\n"
    "生成要求（必须严格遵守，否则输出视为无效）：\n"
    "1. summary 必须是「我（AI）」的第一人称自述口吻。使用「我记得」「我认为」「你给我的感觉是」「我和你谈到」等日记/自述式表达。\n"
    "2. 必须直接称呼对方为「你」或对方的偏好名称。\n"
    "3. 印象必须包含这个人的性格、兴趣、说话风格、和我（AI）的关系状态，以及我观察到的群聊表现（如果来自群聊）。\n"
    "4. 印象必须基于真实对话事实，不要凭空捏造不存在的经历或情绪。\n"
    "5. 若已有印象（含上一轮总结），要在保留重要信息的基础上增量合并更新；历史事实不能因为新对话而抹除。\n"
    "6. 不要使用「今天/昨天/前天」等相对时间词，改用具体日期（如 2026-08-11）。\n"
    "7. topics 是印象的主题标签（2-6 个短语）\n"
    "8. key_facts 是我要长期记住的关键事实列表（每项一句话，最多 8 条）\n"
    "9. sentiment 表示整体情感倾向：positive / neutral / negative\n"
    "10. 整体字数控制在 500-800 字左右。\n\n"
    "请严格只输出如下 JSON，不要输出任何解释、Markdown 或其他格式：\n"
    "{\n"
    '  "summary": "第一人称自述印象正文（我/我记得/你…）",\n'
    '  "topics": ["主题1", "主题2"],\n'
    '  "key_facts": ["关键事实1", "关键事实2"],\n'
    '  "sentiment": "positive|neutral|negative",\n'
    '  "preferred_name": "用户希望被称呼的名称（识别到改名请求时填新名称，否则填null）"\n'
    "}"
)

DEFAULT_DECIDE_PROMPT = (
    "你是「印象更新判断助手」。请根据我对这个人的已有印象，加上最近的对话内容，"
    "判断本次是否需要更新我的印象。\n\n"
    "判断标准：\n"
    "- 对话中出现了新的人物特征、兴趣、关系变化、重要事件等有效信息 → 需要更新\n"
    "- 对话只是普通问候、闲聊、问答，没有新的有效信息 → 不需要更新\n"
    "- 我还没有对这个人建立任何印象，且本次对话有实质内容 → 需要更新\n"
    "- 已有印象与对话一致，无新信息 → 不需要更新\n\n"
    "请严格只输出如下 JSON，不要输出任何其他文字或解释：\n"
    '{"need_update": true, "reason": "简要原因，不超过30字"}\n'
    "或\n"
    '{"need_update": false, "reason": "无"}'
)


class ImpressionPlugin(Star):
    """为每个人（全局按用户ID）维护印象，每次交互注入并由双 LLM 决定/生成更新。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        # key=user:<uid> -> {summary, topics, key_facts, sentiment, type, user_id, user_name,
        #                    group_id, group_name, history: [...], created_at, updated_at,
        #                    interaction_count, update_count}
        self._summaries: dict[str, dict] = {}
        self._data_path = os.path.join(os.path.dirname(__file__), DATA_FILENAME)
        self._pending_tasks: dict[str, asyncio.Task] = {}
        self._last_decide_ts: dict[str, float] = {}
        self._interaction_count: dict[str, int] = {}
        self._save_task: Any = None
        self._dirty = False
        self._stopping = False
        self._load()
        self._register_web_apis()

    # ------------------------------------------------------------------ 生命周期

    @filter.on_astrbot_loaded()
    async def _on_loaded(self, *args, **kwargs):
        self._start_save_task()
        logger.info(
            f"[交互印象] 已启动，加载 {len(self._summaries)} 条印象；"
            f"注入方式={self._inject_mode()}，"
            f"触发次数={self._summary_trigger_count()}，"
            f"历史保留={self._max_history_count()}条，"
            f"决定等待={self._decide_after_seconds()}s。"
        )

    async def terminate(self):
        self._stopping = True
        for t in list(self._pending_tasks.values()):
            if not t.done():
                t.cancel()
        self._pending_tasks.clear()
        if self._save_task is not None and not self._save_task.done():
            self._save_task.cancel()
            try:
                await self._save_task
            except asyncio.CancelledError:
                pass
        self._save_now()

    def _start_save_task(self):
        if self._save_task is None or self._save_task.done():
            self._save_task = asyncio.create_task(self._save_loop())

    async def _save_loop(self):
        try:
            while not self._stopping:
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    break
                if self._dirty:
                    self._save_now()
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------ 持久化

    def _load(self):
        if not bool(self.config.get("persist", True)):
            return
        try:
            if not os.path.exists(self._data_path):
                # 兼容旧文件名
                old_path = os.path.join(os.path.dirname(__file__), "impression_data.json")
                if os.path.exists(old_path):
                    with open(old_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    self._migrate_old_data(data)
                return
            with open(self._data_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            sums = data.get("summaries", {}) if isinstance(data, dict) else {}
            if isinstance(sums, dict):
                self._summaries = {}
                for k, v in sums.items():
                    if not isinstance(v, dict) or not v.get("summary"):
                        continue
                    # 兼容旧格式：如果没有 history 字段，用当前 summary 构造
                    if not v.get("history"):
                        v["history"] = [{
                            "summary": v["summary"],
                            "topics": v.get("topics", []),
                            "key_facts": v.get("key_facts", []),
                            "sentiment": v.get("sentiment", "neutral"),
                            "created_at": v.get("updated_at", v.get("created_at", time.time())),
                        }]
                    self._summaries[k] = v
                logger.debug(f"[交互印象] 已从文件恢复 {len(self._summaries)} 条印象。")
        except Exception as e:
            logger.warning(f"[交互印象] 加载持久化数据失败: {e}")

    def _migrate_old_data(self, data: dict):
        """从旧格式（impression_data.json）迁移到新格式。"""
        try:
            old_imps = data.get("impressions", data.get("summaries", {}))
            if not isinstance(old_imps, dict):
                return
            count = 0
            for key, v in old_imps.items():
                if not isinstance(v, dict):
                    continue
                imp = v.get("impression", "") or v.get("summary", "")
                if not imp:
                    continue
                record = dict(v)
                record["summary"] = imp
                record.pop("impression", None)
                record.setdefault("topics", [])
                record.setdefault("key_facts", [])
                record.setdefault("sentiment", "neutral")
                now = time.time()
                record["history"] = [{
                    "summary": imp,
                    "topics": record.get("topics", []),
                    "key_facts": record.get("key_facts", []),
                    "sentiment": record.get("sentiment", "neutral"),
                    "created_at": record.get("updated_at", record.get("created_at", now)),
                }]
                self._summaries[key] = record
                count += 1
            if count:
                self._dirty = True
                logger.info(f"[交互印象] 从旧格式迁移 {count} 条印象（兼容格式）。")
        except Exception as e:
            logger.warning(f"[交互印象] 迁移旧数据失败: {e}")

    def _save_now(self):
        if not bool(self.config.get("persist", True)):
            return
        try:
            data = {"summaries": self._summaries}
            tmp = self._data_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self._data_path)
            self._dirty = False
        except Exception as e:
            logger.warning(f"[交互印象] 保存失败: {e}")

    # ------------------------------------------------------------------ 配置读取

    def _summary_provider_id(self) -> str:
        return (str(self.config.get("summary_provider_id") or self.config.get("impression_provider_id") or "")).strip()

    def _decide_provider_id(self) -> str:
        return (str(self.config.get("decide_provider_id") or "")).strip()

    def _inject_mode(self) -> str:
        m = (str(self.config.get("inject_mode") or "system_prompt")).strip()
        return m if m in ("system_prompt", "append_message", "both") else "system_prompt"

    def _summary_trigger_count(self) -> int:
        """每N次交互触发一次总结。0=每次都走决定LLM判断。"""
        try:
            v = int(self.config.get("summary_trigger_count", 5) or 5)
        except Exception:
            v = 5
        return max(0, v)

    def _max_history_count(self) -> int:
        """每个用户最多保留多少条总结历史。"""
        try:
            v = int(self.config.get("max_history_count", 3) or 3)
        except Exception:
            v = 3
        return max(1, v)

    def _decide_interval(self) -> int:
        try:
            v = int(self.config.get("decide_interval", 0) or 0)
        except Exception:
            v = 0
        return max(0, v)

    def _decide_after_seconds(self) -> float:
        try:
            v = float(self.config.get("decide_after_seconds", 5) or 5)
        except Exception:
            v = 5
        return max(0, v)

    def _max_summary_length(self) -> int:
        try:
            v = int(self.config.get("max_summary_length") or self.config.get("max_impression_length") or 800)
        except Exception:
            v = 800
        return max(50, v)

    def _whitelist_groups(self) -> list[str]:
        return [str(x) for x in (self.config.get("whitelist_groups") or [])]

    def _blacklist_groups(self) -> list[str]:
        return [str(x) for x in (self.config.get("blacklist_groups") or [])]

    # ------------------------------------------------------------------ 用户 key（全局）

    def _get_key(self, event: AstrMessageEvent) -> tuple[str, str, dict]:
        """返回 (key, type, info)。key 统一为 user:<sender_id>，全局共享。"""
        try:
            uid = str(event.get_sender_id() or "")
        except Exception:
            uid = ""
        try:
            uname = str(event.get_sender_name() or "")
        except Exception:
            uname = ""
        try:
            is_private = event.is_private_chat()
        except Exception:
            is_private = False
        info = {"user_id": uid, "user_name": uname}
        if not is_private:
            try:
                gid = str(event.get_group_id() or "")
            except Exception:
                gid = ""
            info["group_id"] = gid
            info["group_name"] = self._get_group_name(event)
            type_ = "group"
        else:
            type_ = "private"
        return f"user:{uid}", type_, info

    def _get_group_name(self, event: AstrMessageEvent) -> str:
        """尝试从事件获取群名称。失败返回空字符串。"""
        for method_name in ("get_group_name",):
            try:
                m = getattr(event, method_name, None)
                if callable(m):
                    r = m()
                    if r and not asyncio.iscoroutine(r):
                        return str(r)
            except Exception:
                pass
        try:
            raw = getattr(event, "raw_message", None)
            if isinstance(raw, dict):
                if raw.get("group_name"):
                    return str(raw["group_name"])
                gi = raw.get("group_info")
                if isinstance(gi, dict) and gi.get("group_name"):
                    return str(gi["group_name"])
        except Exception:
            pass
        return ""

    def _is_allowed(self, type_: str, info: dict) -> bool:
        """根据黑白名单与 include_private 判断是否处理。"""
        if type_ == "private":
            return bool(self.config.get("include_private", True))
        gid = info.get("group_id", "")
        wl = self._whitelist_groups()
        bl = self._blacklist_groups()
        if wl and gid not in wl:
            return False
        if gid in bl:
            return False
        return True

    # ------------------------------------------------------------------ LLM 请求钩子

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, *args, **kwargs):
        """LLM 请求前：注入已有印象 + 计数 + 异步触发更新。"""
        try:
            if not bool(self.config.get("enable", True)):
                return
            key, type_, info = self._get_key(event)
            if not self._is_allowed(type_, info):
                return
            # 1. 每次都注入印象（无频次限制）
            self._inject_summary(event, key)
            # 2. 交互计数
            self._interaction_count[key] = self._interaction_count.get(key, 0) + 1
            if key in self._summaries:
                self._summaries[key]["interaction_count"] = self._interaction_count[key]
            # 3. 判断是否触发总结
            self._schedule_update(event, key, type_, info)
        except Exception as e:
            logger.warning(f"[交互印象] on_llm_request 异常: {e}")

    def _inject_summary(self, event: AstrMessageEvent, key: str):
        """注入最新一条印象到 LLM 请求。
        同时把名称信息（首次记录/最新/偏好）注入 system_prompt，
        让 LLM 在对话里能正确称呼对方。
        """
        obj = self._summaries.get(key)
        if not obj or not obj.get("summary"):
            return
        text = obj["summary"]
        header = str(self.config.get("header_text") or DEFAULT_HEADER)
        block = f"{header}\n{text}"

        # 构造名称信息块（注入到 system_prompt）
        first_seen = obj.get("first_seen_name", "") or obj.get("user_name", "") or ""
        latest = obj.get("latest_name", "") or first_seen
        preferred = obj.get("user_preferred_name", "") or ""
        # 用于对话称呼的名称：偏好 > 首次 > 最新
        call_name = preferred or first_seen or latest
        name_lines = []
        if call_name:
            name_lines.append(f"当前对话用户称呼：{call_name}")
        if first_seen and first_seen != call_name:
            name_lines.append(f"首次记录名称：{first_seen}")
        if latest and latest != first_seen and latest != call_name:
            name_lines.append(f"最新名称：{latest}")
        if preferred and preferred != call_name:
            name_lines.append(f"用户偏好名称：{preferred}")
        name_block = ""
        if name_lines:
            name_block = "【对话人名称信息】\n" + "\n".join(name_lines) + "\n\n"

        # 名称信息只注入到 system_prompt（不污染 message_str）
        full_block_system = name_block + block if name_block else block
        # append_message 不带名称信息
        full_block_msg = block

        mode = self._inject_mode()
        if mode in ("system_prompt", "both"):
            self._append_attr(event, "system_prompt", full_block_system)
        if mode in ("append_message", "both"):
            self._append_attr(event, "message_str", full_block_msg)

    @staticmethod
    def _append_attr(obj: Any, attr: str, block: str):
        try:
            cur = getattr(obj, attr, "") or ""
            new = (cur + "\n\n" + block) if cur else block
            setattr(obj, attr, new)
        except Exception as e:
            logger.warning(f"[交互印象] 注入 {attr} 失败: {e}")

    def _schedule_update(self, event: AstrMessageEvent, key: str, type_: str, info: dict):
        """根据配置决定是否触发印象更新流程。"""
        trigger_count = self._summary_trigger_count()
        interaction = self._interaction_count.get(key, 0)

        if trigger_count > 0:
            # 按交互次数触发：只有达到次数倍数时才触发
            if interaction % trigger_count != 0:
                return
        else:
            # 每次都走决定LLM，受 decide_interval 节流
            now = time.time()
            interval = self._decide_interval()
            last = self._last_decide_ts.get(key, 0)
            if interval > 0 and now - last < interval:
                return
            self._last_decide_ts[key] = now

        old = self._pending_tasks.get(key)
        if old is not None and not old.done():
            old.cancel()
        task = asyncio.create_task(self._update_summary(event, key, type_, info))
        self._pending_tasks[key] = task

    async def _update_summary(
        self, event: AstrMessageEvent, key: str, type_: str, info: dict
    ):
        """异步：等待回复 → 读取对话 → (决定) → 生成 → 保存。"""
        try:
            wait_s = self._decide_after_seconds()
            if wait_s > 0:
                try:
                    await asyncio.sleep(wait_s)
                except asyncio.CancelledError:
                    return

            conversation = await self._get_recent_conversation(event)
            if not conversation:
                return

            old_obj = self._summaries.get(key, {})
            old_summary = old_obj.get("summary", "")
            trigger_count = self._summary_trigger_count()

            # 按交互次数触发 → 跳过决定LLM，直接生成
            if trigger_count > 0:
                need_update = True
                reason = f"达到触发次数({trigger_count})"
            else:
                need_update, reason = await self._decide_update(event, old_summary, conversation)

            if not need_update:
                logger.debug(f"[交互印象] {key} 无需更新: {reason}")
                return

            # 调用「生成印象 LLM」（传入上一轮总结做增量合并）
            new_data = await self._generate_summary(
                event, type_, info, old_summary, conversation
            )
            if new_data:
                self._save_summary(key, type_, info, new_data)
                logger.info(
                    f"[交互印象] {key} 印象已更新 ({len(new_data.get('summary', ''))} 字)，原因: {reason}"
                )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"[交互印象] 更新流程异常: {e}")
        finally:
            self._pending_tasks.pop(key, None)

    # ------------------------------------------------------------------ 对话历史

    async def _get_recent_conversation(self, event: AstrMessageEvent) -> str:
        """获取最近对话历史文本。"""
        umo = getattr(event, "unified_msg_origin", "") or ""
        user_msg = (getattr(event, "message_str", "") or "").strip()
        history_msgs: list = []

        # 方式1：context.get_conversation_history
        if not history_msgs:
            try:
                getter = getattr(self.context, "get_conversation_history", None)
                if callable(getter):
                    result = getter(umo=umo)
                    if asyncio.iscoroutine(result):
                        result = await result
                    if result:
                        history_msgs = list(result)
            except Exception:
                pass

        # 方式2：通过 user_manager
        if not history_msgs:
            try:
                um = getattr(self.context, "user_manager", None)
                if um:
                    user = None
                    get_user = (
                        getattr(um, "get_or_create_user", None)
                        or getattr(um, "get_user", None)
                    )
                    if callable(get_user):
                        try:
                            user = get_user(umo)
                        except Exception:
                            try:
                                r = get_user(umo)
                                if asyncio.iscoroutine(r):
                                    user = await r
                            except Exception:
                                user = None
                    if user is not None:
                        conv = None
                        for attr in (
                            "conversation_history",
                            "history",
                            "messages",
                            "llm_history",
                        ):
                            conv = getattr(user, attr, None)
                            if conv:
                                break
                        if conv:
                            try:
                                history_msgs = list(conv)
                            except Exception:
                                history_msgs = []
            except Exception:
                pass

        # 构造对话文本
        if history_msgs:
            lines: list[str] = []
            for m in history_msgs[-10:]:
                if isinstance(m, dict):
                    role = str(m.get("role", "") or m.get("role_name", "") or "")
                    content = (
                        m.get("content", "")
                        or m.get("text", "")
                        or m.get("message", "")
                    )
                else:
                    role = str(getattr(m, "role", "") or "")
                    content = (
                        getattr(m, "content", "")
                        or getattr(m, "text", "")
                        or getattr(m, "message", "")
                    )
                if not content:
                    continue
                content_str = content if isinstance(content, str) else str(content)
                lines.append(f"{role}: {content_str}")
            if lines:
                return "\n".join(lines)

        # 降级：仅用户消息
        return f"user: {user_msg}" if user_msg else ""

    # ------------------------------------------------------------------ LLM 调用

    def _get_persona_prompt(self, event: Any = None) -> str:
        """获取 AstrBot 人设（全局系统提示词）。
        优先级：
          1. 从 event 对象上取已经注入的 system_prompt（如果是 on_llm_request 事件）
          2. 从 AstrBot 全局 config 读取 persona / system_prompt 相关字段
          3. 降级为空字符串
        """
        try:
            if event is not None:
                sp = getattr(event, "system_prompt", "") or ""
                if sp and len(sp.strip()) > 10:
                    return sp.strip()
        except Exception:
            pass
        try:
            getter = getattr(self.context, "get_config", None)
            if callable(getter):
                cfg = getter() or {}
            else:
                cfg = {}
        except Exception:
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        candidates = []
        # AstrBot 常见人设字段
        for key_path in [
            ("persona",),
            ("persona", "prompt"),
            ("persona", "content"),
            ("system_prompt",),
            ("default_system_prompt",),
            ("global", "persona"),
            ("global", "system_prompt"),
            ("dashboard", "persona"),
        ]:
            v = cfg
            ok = True
            for k in key_path:
                if isinstance(v, dict) and k in v:
                    v = v[k]
                else:
                    ok = False
                    break
            if ok and isinstance(v, str) and len(v.strip()) > 10:
                candidates.append(v.strip())
        if candidates:
            # 选最长的一个（通常是完整人设）
            candidates.sort(key=len, reverse=True)
            return candidates[0]
        # 降级：直接从 ~/.config/astrbot/config.json 读（如果 get_config 不可用）
        try:
            home = os.path.expanduser("~")
            cfg_path = os.path.join(home, ".config", "astrbot", "config.json")
            if os.path.exists(cfg_path):
                with open(cfg_path, "r", encoding="utf-8") as f:
                    disk_cfg = json.load(f)
                if isinstance(disk_cfg, dict):
                    for key in ("persona", "system_prompt", "default_system_prompt"):
                        v = disk_cfg.get(key)
                        if isinstance(v, str) and len(v.strip()) > 10:
                            return v.strip()
                    p = disk_cfg.get("persona")
                    if isinstance(p, dict):
                        for k in ("prompt", "content", "text"):
                            v = p.get(k)
                            if isinstance(v, str) and len(v.strip()) > 10:
                                return v.strip()
        except Exception:
            pass
        return ""

    async def _get_provider_id(self, configured: str, umo: str) -> str:
        if configured:
            return configured
        try:
            return await self.context.get_current_chat_provider_id(umo=umo)
        except Exception as e:
            logger.warning(f"[交互印象] 获取 provider 失败: {e}")
            return ""

    async def _decide_update(
        self, event: AstrMessageEvent, old_summary: str, conversation: str
    ) -> tuple[bool, str]:
        """调用「决定 LLM」判断是否需要更新印象。"""
        umo = getattr(event, "unified_msg_origin", "") or ""
        provider_id = await self._get_provider_id(self._decide_provider_id(), umo)
        if not provider_id:
            return False, "无 provider"

        persona = self._get_persona_prompt(event)
        base_system = "你是一个印象更新判断助手。"
        if persona:
            decide_system = (
                "【我的人设（必须严格遵守）】：\n"
                f"{persona[:2000]}\n\n"
                f"{base_system}\n"
                "请基于上述人设的第一人称视角判断是否需要更新我对这个人的印象。"
            )
        else:
            decide_system = base_system

        prompt_tpl = str(self.config.get("decide_prompt") or DEFAULT_DECIDE_PROMPT)
        try:
            user_prompt = prompt_tpl.format(
                summary=old_summary or "（无）",
                impression=old_summary or "（无）",
                conversation=conversation[:2000],
            )
        except Exception:
            user_prompt = (
                f"已有印象：\n{old_summary or '（无）'}\n\n"
                f"最近对话：\n{conversation[:2000]}\n\n"
                "请判断是否需要更新印象，只输出 JSON。"
            )

        try:
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=user_prompt,
                system_prompt=decide_system,
            )
            text = getattr(resp, "completion_text", "") or ""
            return self._parse_decide(text)
        except Exception as e:
            logger.warning(f"[交互印象] 决定 LLM 调用失败: {e}")
            return False, ""

    @staticmethod
    def _parse_decide(text: str) -> tuple[bool, str]:
        raw = (text or "").strip()
        if not raw:
            return False, ""
        candidate = raw
        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", candidate, re.DOTALL)
        if fence:
            candidate = fence.group(1)
        else:
            obj = re.search(r"\{[^{}]*\}", candidate, re.DOTALL)
            if obj:
                candidate = obj.group(0)
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                need = data.get("need_update")
                if isinstance(need, str):
                    need = need.strip().lower() in ("true", "1", "yes", "y", "是")
                reason = str(data.get("reason", "") or "")
                return bool(need), reason
        except Exception:
            pass
        low = raw.lower()
        if '"need_update"' in low and (
            '"need_update": true' in low or '"need_update":true' in low
        ):
            return True, "模型判定需要更新"
        return False, ""

    async def _generate_summary(
        self,
        event: AstrMessageEvent,
        type_: str,
        info: dict,
        old_summary: str,
        conversation: str,
    ) -> dict:
        """调用「生成印象 LLM」生成新的结构化印象（与上一轮合并）。返回 dict。"""
        umo = getattr(event, "unified_msg_origin", "") or ""
        provider_id = await self._get_provider_id(self._summary_provider_id(), umo)
        if not provider_id:
            return {}

        name_label = info.get("user_name") or info.get("user_id") or ""
        id_label = info.get("user_id") or ""

        # 获取 AstrBot 人设（必须使用，禁止默认身份如 Agnes/Sapiens AI）
        persona = self._get_persona_prompt(event)
        if not persona:
            persona = "（未配置人设，请使用 AstrBot 自带的人设系统配置我的身份，禁止在印象中编造任何默认身份）"

        # ===== 名称三字段 =====
        old_record = self._summaries.get(key, {})
        first_seen_name = old_record.get("first_seen_name", "") or name_label
        latest_name = name_label or old_record.get("latest_name", "") or first_seen_name
        preferred_name = old_record.get("user_preferred_name", "") or ""
        # 如果还没有 first_seen_name（第一次生成），用当前 name_label 作为锚点
        if not first_seen_name:
            first_seen_name = name_label or id_label

        # 构造已有印象文本（含上一轮总结，强调合并）
        if old_summary:
            existing_text = (
                f"已有印象（上一轮总结）：\n{old_summary}\n\n"
                "请在保留上述重要信息的基础上，结合最近对话增量合并更新。"
            )
        else:
            existing_text = "已有印象：（无，这是第一次生成）"

        user_prompt = (
            f"【我的人设】：\n{persona[:3000]}\n\n"
            f"【首次记录名称】：{first_seen_name}\n"
            f"【最新名称】：{latest_name}\n"
            f"【偏好名称】：{preferred_name or '（无，沿用首次/最新名称）'}\n"
            f"ID：{id_label}\n"
            f"{existing_text}\n\n"
            f"最近对话：\n{conversation[:3000]}\n\n"
            "请生成新的印象（必须严格使用上面给出的人设口吻，禁止自我介绍或编造 AI 身份，"
            "名称可自由决定在 summary 哪里提及，若决定不提起则放正文开头一行【这是关于XX的印象：】，"
            "识别到用户要求改名时在 preferred_name 字段填新名称，"
            "与上一轮总结合并，仅输出 JSON，不要任何额外内容）。"
        )

        system_prompt = str(self.config.get("summary_prompt") or self.config.get("impression_prompt") or DEFAULT_SUMMARY_PROMPT)
        # 如果人设不是占位文本，也把人设追加到 system_prompt 前面，双重保险
        if "禁止在印象中编造" not in persona:
            full_system = (
                f"【我的人设（必须严格遵守，禁止使用 Agnes/Sapiens AI 等默认身份）】\n"
                f"{persona[:3000]}\n\n"
                f"===============================\n\n"
                f"{system_prompt}"
            )
        else:
            full_system = system_prompt
        try:
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=user_prompt,
                system_prompt=full_system,
            )
            text = getattr(resp, "completion_text", "") or ""
            return self._parse_summary(text)
        except Exception as e:
            logger.warning(f"[交互印象] 生成印象 LLM 调用失败: {e}")
            return {}

    def _parse_summary(self, text: str) -> dict:
        """解析 LLM 返回的结构化印象 JSON。"""
        raw = (text or "").strip()
        if not raw:
            return {}
        # 去除 markdown 代码块
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
        # 尝试提取 JSON
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            raw = raw[start:end + 1]
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                return {}
        except Exception:
            return {"summary": raw[:self._max_summary_length()], "topics": [], "key_facts": [], "sentiment": "neutral"}

        summary = str(data.get("summary", "") or "").strip()
        if not summary:
            summary = str(data.get("impression", "") or "").strip()
        if not summary:
            return {}

        max_len = self._max_summary_length()
        if max_len > 0 and len(summary) > max_len:
            summary = summary[:max_len]

        topics = []
        raw_topics = data.get("topics", [])
        if isinstance(raw_topics, list):
            topics = [str(t)[:80] for t in raw_topics if t][:6]

        key_facts = []
        raw_facts = data.get("key_facts", [])
        if isinstance(raw_facts, list):
            key_facts = [str(f)[:200] for f in raw_facts if f][:8]

        sentiment = str(data.get("sentiment", "neutral") or "neutral").lower()
        if sentiment not in ("positive", "neutral", "negative"):
            sentiment = "neutral"

        # preferred_name：LLM 识别到用户要求改名时返回的非空字符串
        preferred_name = None
        raw_pn = data.get("preferred_name", None)
        if isinstance(raw_pn, str):
            raw_pn = raw_pn.strip()
            if raw_pn and raw_pn.lower() not in ("null", "none", "n/a", ""):
                preferred_name = raw_pn
        # 兼容：忽略非字符串

        result = {
            "summary": summary,
            "topics": topics,
            "key_facts": key_facts,
            "sentiment": sentiment,
        }
        if preferred_name:
            result["preferred_name"] = preferred_name
        return result

    def _save_summary(
        self, key: str, type_: str, info: dict, data: dict
    ):
        """保存新印象：追加到 history 列表，只保留最近 max_history_count 条。
        同时维护三个名称字段：
          - first_seen_name：第一次记录时的名称（永久不变）
          - latest_name：每次更新为当前对话里看到的名称
          - user_preferred_name：用户主动要求改的名称（优先级最高，可为空）
        """
        now = time.time()
        old = self._summaries.get(key, {})
        summary = data.get("summary", "")
        if not summary:
            return

        # 构造新的历史条目
        history_entry = {
            "summary": summary,
            "topics": data.get("topics", []),
            "key_facts": data.get("key_facts", []),
            "sentiment": data.get("sentiment", "neutral"),
            "created_at": now,
        }

        # 获取已有历史
        history = list(old.get("history", []))
        history.append(history_entry)

        # 只保留最近 max_history_count 条
        max_hist = self._max_history_count()
        if len(history) > max_hist:
            history = history[-max_hist:]

        # 最新一条的 summary 作为主 summary（用于注入）
        latest = history[-1]

        # ===== 名称三字段维护 =====
        current_uname = info.get("user_name", "") or ""
        # first_seen_name：首次记录时永久固定
        first_seen_name = old.get("first_seen_name", "")
        if not first_seen_name and current_uname:
            first_seen_name = current_uname
        # latest_name：每次都更新为当前对话里看到的名称
        latest_name = current_uname or old.get("latest_name", "") or first_seen_name
        # user_preferred_name：LLM 识别到改名请求时返回的非空字符串；命令也可手动改
        preferred_name = old.get("user_preferred_name", "") or ""
        new_preferred = data.get("preferred_name", None)
        if isinstance(new_preferred, str):
            new_preferred = new_preferred.strip()
            if new_preferred:
                preferred_name = new_preferred
        # 兼容 None：如果 LLM 明确返回 null，不改
        # 兼容旧数据：如果没有 first_seen_name 但有 user_name，用 user_name
        if not first_seen_name:
            first_seen_name = old.get("user_name", "") or current_uname

        user_id = info.get("user_id", "") or old.get("user_id", "")
        # 用于显示/注入的名称：优先 preferred > first_seen > latest
        display_name = preferred_name or first_seen_name or latest_name

        record = {
            "summary": latest["summary"],
            "topics": latest.get("topics", []),
            "key_facts": latest.get("key_facts", []),
            "sentiment": latest.get("sentiment", "neutral"),
            "type": type_,
            "user_id": user_id,
            "user_name": display_name,  # 兼容字段，指向 display_name
            "first_seen_name": first_seen_name,
            "latest_name": latest_name,
            "user_preferred_name": preferred_name,
            "group_id": info.get("group_id", "") or old.get("group_id", ""),
            "group_name": info.get("group_name", "") or old.get("group_name", ""),
            "history": history,
        }
        record["created_at"] = old.get("created_at", now)
        record["updated_at"] = now
        record["interaction_count"] = self._interaction_count.get(key, 0)
        record["update_count"] = int(old.get("update_count", 0)) + 1
        self._summaries[key] = record
        self._dirty = True

    # ------------------------------------------------------------------ Web API 注册

    def _register_web_apis(self):
        """注册插件 Web API，供 pages/stats WebUI 调用。

        为兼容 AstrBot 不同版本的路由挂载差异（Bridge 调用路径 / fetch 直连路径），
        在多套前缀下同时注册相同 handler，让前端无论使用哪种候选前缀都能命中。
        """
        bases = [
            f"/{PLUGIN_NAME}/page",                     # 插件自定义标准路径
            f"/{PLUGIN_NAME}",                          # 无 /page 后缀（Bridge 短路径）
            f"/api/plugin/{PLUGIN_NAME}/page",          # AstrBot 常见挂载路径
            f"/api/plugin/{PLUGIN_NAME}",
            f"/api/plugin/page/{PLUGIN_NAME}",          # 根据 /api/plugin/page/content/... 反推的真实路径
            f"/api/plugin/page/{PLUGIN_NAME}/page",
            f"/api/{PLUGIN_NAME}/page",
            f"/api/{PLUGIN_NAME}",
            f"/plugin/{PLUGIN_NAME}/page",
            f"/plugin/{PLUGIN_NAME}",
            f"/plugin_api/{PLUGIN_NAME}/page",
            f"/plugin_api/{PLUGIN_NAME}",
            f"/plugins/{PLUGIN_NAME}/page",
            f"/plugins/{PLUGIN_NAME}",
        ]
        reg = self.context.register_web_api
        routes = [
            ("list", self._api_list, ["GET"], "印象列表"),
            ("detail", self._api_detail, ["GET"], "印象详情"),
            ("update", self._api_update, ["POST"], "手动更新/设置印象"),
            ("delete", self._api_delete, ["POST"], "删除印象"),
            ("refresh", self._api_refresh, ["POST"], "触发刷新印象"),
            ("save", self._api_save, ["POST"], "保存印象到文件"),
            ("status", self._api_status, ["GET"], "插件状态"),
        ]
        seen = set()
        for base in bases:
            for sub, handler, methods, desc in routes:
                full = f"{base.rstrip('/')}/{sub.lstrip('/')}"
                if full in seen:
                    continue
                seen.add(full)
                try:
                    reg(full, handler, methods, desc)
                except Exception as e:
                    # 部分 AstrBot 版本会拒绝重复注册，忽略即可
                    logger.debug(f"[交互印象] 跳过 Web API 路径 {full}: {e}")

    # ------------------------------------------------------------------ Web API handlers

    async def _api_list(self):
        """返回印象列表。支持搜索、分页。"""
        q = (request.query.get("q", "") or "").strip()
        try:
            limit = int(request.query.get("limit", 200) or 200)
        except Exception:
            limit = 200
        try:
            offset = int(request.query.get("offset", 0) or 0)
        except Exception:
            offset = 0
        items = []
        for key, v in self._summaries.items():
            if q:
                target = " ".join([
                    key,
                    v.get("user_name", ""), v.get("user_id", ""),
                    v.get("group_name", ""), v.get("group_id", ""),
                    v.get("summary", ""),
                ])
                if q.lower() not in target.lower():
                    continue
            item = dict(v)
            item["key"] = key
            item["name"] = v.get("user_name") or v.get("user_id") or ""
            summary = v.get("summary", "")
            item["preview"] = (summary[:80] + ("…" if len(summary) > 80 else "")) if summary else ""
            item["history_count"] = len(v.get("history", []))
            items.append(item)
        total = len(items)
        items.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
        items = items[offset: offset + limit]
        return json_response({"total": total, "items": items})

    async def _api_detail(self):
        """返回单条印象详情（含历史列表）。query: key"""
        key = (request.query.get("key", "") or "").strip()
        if not key:
            return error_response("缺少 key", status_code=400)
        v = self._summaries.get(key)
        if not v:
            return error_response("印象不存在", status_code=404)
        item = dict(v)
        item["key"] = key
        return json_response(item)

    async def _api_update(self):
        """手动更新/设置印象。body: {key, summary, topics?, key_facts?, sentiment?}"""
        body = {}
        try:
            body = await request.json(default={}) or {}
        except Exception as e:
            logger.warning(f"[交互印象] update 读取请求体失败: {e}")
            body = {}
        if not isinstance(body, dict):
            body = {}
        key = str(body.get("key") or "").strip()
        summary = str(body.get("summary") or body.get("impression") or "").strip()
        if not key:
            return error_response("缺少 key", status_code=400)
        if not summary:
            return error_response("印象内容不能为空", status_code=400)
        old = self._summaries.get(key) or {}
        type_ = old.get("type", "private")
        info = {
            "user_id": old.get("user_id", ""),
            "user_name": old.get("user_name", ""),
            "group_id": old.get("group_id", ""),
            "group_name": old.get("group_name", ""),
        }
        data = {
            "summary": summary,
            "topics": body.get("topics") or old.get("topics", []),
            "key_facts": body.get("key_facts") or old.get("key_facts", []),
            "sentiment": body.get("sentiment") or old.get("sentiment", "neutral"),
        }
        self._save_summary(key, type_, info, data)
        self._save_now()
        logger.info(f"[交互印象] 已手动更新 {key} 的印象（{len(summary)} 字）。")
        return json_response({"ok": True, "key": key})

    async def _api_delete(self):
        """删除印象。body: {key}"""
        body = {}
        try:
            body = await request.json(default={}) or {}
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        key = str(body.get("key") or "").strip()
        if not key:
            return error_response("缺少 key", status_code=400)
        if key not in self._summaries:
            return error_response("印象不存在", status_code=404)
        del self._summaries[key]
        self._dirty = True
        self._save_now()
        logger.info(f"[交互印象] 已删除印象 {key}")
        return json_response({"ok": True, "key": key})

    async def _api_refresh(self):
        """触发刷新印象：清除计数并立即进入生成流程（异步）。"""
        body = {}
        try:
            body = await request.json(default={}) or {}
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        key = str(body.get("key") or "").strip()
        if key:
            if key not in self._summaries:
                return error_response("印象不存在", status_code=404)
            self._last_decide_ts[key] = 0
            old = self._pending_tasks.get(key)
            if old is not None and not old.done():
                old.cancel()
            return json_response({
                "ok": True,
                "key": key,
                "msg": "已触发刷新，流程正在异步执行，请稍后查看详情。",
            })
        for k in list(self._summaries.keys()):
            self._last_decide_ts[k] = 0
        return json_response({
            "ok": True,
            "msg": f"已重置全部 {len(self._summaries)} 条印象的节流，下次交互时会立即判定更新。",
        })

    async def _api_save(self):
        """立即把内存中的印象保存到文件。"""
        self._save_now()
        return json_response({"ok": True, "count": len(self._summaries)})

    async def _api_status(self):
        """返回插件状态。"""
        pending = sum(1 for t in self._pending_tasks.values() if not t.done())
        return json_response({
            "enable": bool(self.config.get("enable", True)),
            "inject_mode": self._inject_mode(),
            "summary_provider_id": self._summary_provider_id() or "(会话默认)",
            "decide_provider_id": self._decide_provider_id() or "(会话默认)",
            "count": len(self._summaries),
            "summary_trigger_count": self._summary_trigger_count(),
            "max_history_count": self._max_history_count(),
            "decide_interval": self._decide_interval(),
            "decide_after_seconds": self._decide_after_seconds(),
            "pending_tasks": pending,
            "persist": bool(self.config.get("persist", True)),
        })

    # ------------------------------------------------------------------ 管理指令

    @filter.command("summary_list", alias={"印象列表"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_list(self, event: AstrMessageEvent, *args, **kwargs):
        """列出所有印象。"""
        if not self._summaries:
            yield event.plain_result("当前没有任何印象。")
            return
        lines = ["【印象列表】"]
        for i, (key, v) in enumerate(self._summaries.items(), 1):
            name = v.get("user_name") or v.get("user_id") or ""
            summary = (v.get("summary") or "")
            upd = v.get("updated_at", 0)
            upd_str = (
                datetime.fromtimestamp(upd).strftime("%Y-%m-%d %H:%M")
                if upd else ""
            )
            hist_count = len(v.get("history", []))
            preview = summary[:50] + ("…" if len(summary) > 50 else "")
            lines.append(f"{i}. {name} ({key})")
            lines.append(f"   更新: {upd_str} | 更新次数: {v.get('update_count', 0)} | 交互: {v.get('interaction_count', 0)} | 历史: {hist_count}条")
            lines.append(f"   {preview}")
        yield event.plain_result("\n".join(lines))

    @filter.command("summary_show", alias={"查看总结", "查看印象"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_show(self, event: AstrMessageEvent, *args, **kwargs):
        """查看印象详情：/查看印象 [key关键词]，无参数则查当前用户。"""
        text = (getattr(event, "message_str", "") or "").strip()
        parts = text.split(maxsplit=1) if text else []
        target = parts[1].strip() if len(parts) >= 2 else ""

        obj = None
        key_shown = ""
        if not target:
            key, _, _ = self._get_key(event)
            obj = self._summaries.get(key)
            key_shown = key
        else:
            for k, v in self._summaries.items():
                if target in k:
                    obj = v
                    key_shown = k
                    break
        if not obj:
            yield event.plain_result(
                f"未找到印象{(f'（关键词: {target}）') if target else '（当前用户无印象）'}。"
            )
            return

        lines = ["【印象详情】"]
        lines.append(f"Key: {key_shown}")
        lines.append(f"用户名: {obj.get('user_name', '')}")
        lines.append(f"用户ID: {obj.get('user_id', '')}")
        upd = obj.get("updated_at", 0)
        lines.append(
            f"更新时间: {datetime.fromtimestamp(upd).strftime('%Y-%m-%d %H:%M') if upd else ''}"
        )
        lines.append(f"更新次数: {obj.get('update_count', 0)} | 交互次数: {obj.get('interaction_count', 0)}")
        topics = obj.get("topics", [])
        if topics:
            lines.append(f"主题: {', '.join(topics)}")
        facts = obj.get("key_facts", [])
        if facts:
            lines.append("关键事实:")
            for f in facts:
                lines.append(f"  - {f}")
        lines.append(f"情感倾向: {obj.get('sentiment', 'neutral')}")
        # 历史列表
        history = obj.get("history", [])
        if len(history) > 1:
            lines.append(f"\n历史总结（共{len(history)}条，仅展示前2条旧版）：")
            for i, h in enumerate(history[:-1][-2:], 1):
                h_time = h.get("created_at", 0)
                h_str = datetime.fromtimestamp(h_time).strftime("%Y-%m-%d %H:%M") if h_time else ""
                h_preview = h.get("summary", "")[:100]
                lines.append(f"  [{i}] {h_str}: {h_preview}…")
        lines.append("")
        lines.append("当前印象：")
        lines.append(obj.get("summary", ""))
        yield event.plain_result("\n".join(lines))

    @filter.command("summary_delete", alias={"删除总结", "删除印象"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_delete(self, event: AstrMessageEvent, *args, **kwargs):
        """删除印象：/删除印象 <key关键词>。"""
        text = (getattr(event, "message_str", "") or "").strip()
        parts = text.split(maxsplit=1) if text else []
        if len(parts) < 2 or not parts[1].strip():
            yield event.plain_result("用法: /删除印象 <key关键词>，如 user:123456 或 123456")
            return
        target = parts[1].strip()
        keys_to_del = [k for k in self._summaries if target in k]
        if not keys_to_del:
            yield event.plain_result(f"未找到包含 '{target}' 的印象。")
            return
        for k in keys_to_del:
            del self._summaries[k]
        self._dirty = True
        self._save_now()
        yield event.plain_result(
            f"已删除 {len(keys_to_del)} 条印象：\n" + "\n".join(keys_to_del)
        )

    @filter.command("summary_set", alias={"设置总结", "设置印象"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_set(self, event: AstrMessageEvent, *args, **kwargs):
        """手动设置当前用户的印象：/设置印象 <内容>。"""
        text = (getattr(event, "message_str", "") or "").strip()
        parts = text.split(maxsplit=1) if text else []
        if len(parts) < 2 or not parts[1].strip():
            yield event.plain_result("用法: /设置印象 <印象内容>")
            return
        content = parts[1].strip()
        key, type_, info = self._get_key(event)
        self._save_summary(key, type_, info, {"summary": content, "topics": [], "key_facts": [], "sentiment": "neutral"})
        self._save_now()
        yield event.plain_result(f"已为 {key} 设置印象（{len(content)} 字）。")

    @filter.command("summary_refresh", alias={"刷新总结", "刷新印象"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_refresh(self, event: AstrMessageEvent, *args, **kwargs):
        """强制触发当前用户的印象刷新（忽略触发次数和节流间隔）。"""
        key, type_, info = self._get_key(event)
        if not self._is_allowed(type_, info):
            yield event.plain_result("当前会话不在处理范围内（白/黑名单或私聊设置）。")
            return
        old = self._pending_tasks.get(key)
        if old is not None and not old.done():
            old.cancel()
        self._last_decide_ts[key] = 0
        task = asyncio.create_task(self._force_update(event, key, type_, info))
        self._pending_tasks[key] = task
        yield event.plain_result(
            f"已触发 {key} 的印象刷新，将在 {int(self._decide_after_seconds())} 秒后完成，稍后用 /查看印象 查看。"
        )

    async def _force_update(self, event: AstrMessageEvent, key: str, type_: str, info: dict):
        """强制更新（跳过决定LLM，直接生成）。"""
        try:
            wait_s = self._decide_after_seconds()
            if wait_s > 0:
                try:
                    await asyncio.sleep(wait_s)
                except asyncio.CancelledError:
                    return
            conversation = await self._get_recent_conversation(event)
            if not conversation:
                return
            old_obj = self._summaries.get(key, {})
            old_summary = old_obj.get("summary", "")
            new_data = await self._generate_summary(event, type_, info, old_summary, conversation)
            if new_data:
                self._save_summary(key, type_, info, new_data)
                logger.info(f"[交互印象] {key} 强制刷新完成 ({len(new_data.get('summary', ''))} 字)")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"[交互印象] 强制刷新异常: {e}")
        finally:
            self._pending_tasks.pop(key, None)

    @filter.command("summary_save", alias={"保存总结", "保存印象"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_save(self, event: AstrMessageEvent, *args, **kwargs):
        """手动保存所有印象到文件。"""
        self._save_now()
        yield event.plain_result(f"已保存 {len(self._summaries)} 条印象到文件。")

    @filter.command("impression_rename", alias={"改印象称呼", "改称呼", "印象改名"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_rename(self, event: AstrMessageEvent, *args, **kwargs):
        """手动修改某用户在印象里的偏好称呼。
        用法1（改自己）：/改称呼 新名称
        用法2（改他人）：/改称呼 @用户 新名称
        用法3（按ID）：/改称呼 user:12345 新名称
        留空参数则查看当前称呼。
        """
        text = (getattr(event, "message_str", "") or "").strip()
        parts = text.split(maxsplit=2) if text else []
        if not parts:
            yield event.plain_result("用法：/改称呼 [@用户|user:ID] 新名称")
            return

        # 解析参数
        target_key = None
        new_name = None
        # 优先尝试从消息里提取被@的用户ID
        at_uids = []
        try:
            md = getattr(event, "get_message_entry_by_id", None)
        except Exception:
            md = None
        # 简化：第一段若形如 user:xxx 视为目标 key
        first = parts[0] if parts else ""
        if first.startswith("user:"):
            target_key = first
            new_name = parts[1] if len(parts) > 1 else ""
        else:
            # 默认改自己
            target_key = f"user:{event.get_sender_id()}"
            new_name = first

        new_name = (new_name or "").strip()
        if not new_name:
            # 查看当前称呼
            obj = self._summaries.get(target_key, {})
            if not obj:
                yield event.plain_result(f"{target_key} 还没有任何印象记录。")
                return
            lines = [
                f"目标：{target_key}",
                f"首次记录名称：{obj.get('first_seen_name', '') or '（无）'}",
                f"最新名称：{obj.get('latest_name', '') or '（无）'}",
                f"用户偏好名称：{obj.get('user_preferred_name', '') or '（无）'}",
            ]
            yield event.plain_result("\n".join(lines))
            return

        # 限制长度
        if len(new_name) > 64:
            yield event.plain_result("新称呼过长（最多64字）。")
            return

        # 找到记录并修改 preferred_name
        obj = self._summaries.get(target_key)
        if not obj:
            yield event.plain_result(f"{target_key} 还没有任何印象记录，无法改名。")
            return
        old_preferred = obj.get("user_preferred_name", "") or ""
        obj["user_preferred_name"] = new_name
        # 同步更新 user_name 字段（兼容字段，指向 display_name）
        obj["user_name"] = new_name or obj.get("first_seen_name", "") or obj.get("latest_name", "")
        obj["updated_at"] = time.time()
        self._dirty = True
        self._save_now()
        yield event.plain_result(
            f"已将 {target_key} 的偏好称呼从「{old_preferred or '（无）'}改为「{new_name}」。\n"
            f"（首次记录名称「{obj.get('first_seen_name','')}」永久不变，最新名称「{obj.get('latest_name','')}跟随对话更新）"
        )

    @filter.command("summary_status", alias={"总结状态", "印象状态"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_status(self, event: AstrMessageEvent, *args, **kwargs):
        """查看插件状态。"""
        pending = sum(1 for t in self._pending_tasks.values() if not t.done())
        lines = [
            "【交互印象】状态",
            f"启用: {bool(self.config.get('enable', True))}",
            f"注入方式: {self._inject_mode()}",
            f"生成印象 provider: {self._summary_provider_id() or '(会话默认)'}",
            f"决定 provider: {self._decide_provider_id() or '(会话默认)'}",
            f"印象总数: {len(self._summaries)}",
            f"触发次数: {self._summary_trigger_count()}（0=每次走决定LLM）",
            f"历史保留: {self._max_history_count()} 条",
            f"决定间隔: {self._decide_interval()}s",
            f"决定等待: {self._decide_after_seconds()}s",
            f"待处理任务: {pending}",
            f"持久化: {bool(self.config.get('persist', True))}",
        ]
        yield event.plain_result("\n".join(lines))
