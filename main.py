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
    "你是一名「AI印象助理」，需要以我（AI自己）的第一人称视角，"
    "生成一段「我对这个人的印象」文本，用于在我每次回复这个人时注入到提示词。\n\n"
    "输入信息：\n"
    "- 这个人的名称（可能来自群昵称或私聊用户名）\n"
    "- 这个人的ID\n"
    "- 我之前对这个人的印象（如有，含上一轮总结）\n"
    "- 最近对话内容（用户消息与我（AI）的回复）\n\n"
    "生成要求（必须严格遵守，否则输出视为无效）：\n"
    "1. summary 必须是「我（AI）」的第一人称自述口吻。使用「我记得」「我认为」「你给我的感觉是」「我和你谈到」等日记/自述式表达。\n"
    "2. 必须直接称呼对方为「你」。\n"
    "3. 严格禁止使用第三人称代词：禁止出现「他/她/该用户/用户本人/这个用户/机器人本身/模型/AI本身」等旁观者口吻；出现即视为不合格。\n"
    "4. 印象必须包含这个人的性格、兴趣、说话风格、和我（AI）的关系状态，以及我观察到的群聊表现（如果来自群聊）。\n"
    "5. 印象必须基于真实对话事实，不要凭空捏造不存在的经历或情绪。\n"
    "6. 若已有印象（含上一轮总结），要在保留重要信息的基础上增量合并更新；历史事实不能因为新对话而抹除。\n"
    "7. 不要使用「今天/昨天/前天」等相对时间词，改用具体日期（如 2026-08-11）。\n"
    "8. topics 是印象的主题标签（2-6 个短语）\n"
    "9. key_facts 是我要长期记住的关键事实列表（每项一句话，最多 8 条）\n"
    "10. sentiment 表示整体情感倾向：positive / neutral / negative\n"
    "11. 整体字数控制在 500-800 字左右。\n\n"
    "请严格只输出如下 JSON，不要输出任何解释、Markdown 或其他格式：\n"
    "{\n"
    '  "summary": "第一人称自述印象正文（我/我记得/你…）",\n'
    '  "topics": ["主题1", "主题2"],\n'
    '  "key_facts": ["关键事实1", "关键事实2"],\n'
    '  "sentiment": "positive|neutral|negative"\n'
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
        """注入最新一条印象到 LLM 请求。"""
        obj = self._summaries.get(key)
        if not obj or not obj.get("summary"):
            return
        text = obj["summary"]
        header = str(self.config.get("header_text") or DEFAULT_HEADER)
        block = f"{header}\n{text}"
        mode = self._inject_mode()
        if mode in ("system_prompt", "both"):
            self._append_attr(event, "system_prompt", block)
        if mode in ("append_message", "both"):
            self._append_attr(event, "message_str", block)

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
                system_prompt="你是一个印象更新判断助手。",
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

        # 构造已有印象文本（含上一轮总结，强调合并）
        if old_summary:
            existing_text = (
                f"已有印象（上一轮总结）：\n{old_summary}\n\n"
                "请在保留上述重要信息的基础上，结合最近对话增量合并更新。"
            )
        else:
            existing_text = "已有印象：（无，这是第一次生成）"

        user_prompt = (
            f"名称：{name_label}\n"
            f"ID：{id_label}\n"
            f"{existing_text}\n\n"
            f"最近对话：\n{conversation[:3000]}\n\n"
            "请生成新的印象（与上一轮总结合并，仅输出 JSON，不要任何额外内容）。"
        )

        system_prompt = str(self.config.get("summary_prompt") or self.config.get("impression_prompt") or DEFAULT_SUMMARY_PROMPT)
        try:
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=user_prompt,
                system_prompt=system_prompt,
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

        return {
            "summary": summary,
            "topics": topics,
            "key_facts": key_facts,
            "sentiment": sentiment,
        }

    def _save_summary(
        self, key: str, type_: str, info: dict, data: dict
    ):
        """保存新印象：追加到 history 列表，只保留最近 max_history_count 条。"""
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

        user_name = info.get("user_name", "") or old.get("user_name", "")
        user_id = info.get("user_id", "") or old.get("user_id", "")
        record = {
            "summary": latest["summary"],
            "topics": latest.get("topics", []),
            "key_facts": latest.get("key_facts", []),
            "sentiment": latest.get("sentiment", "neutral"),
            "type": type_,
            "user_id": user_id,
            "user_name": user_name,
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
        """注册插件 Web API，供 pages/stats WebUI 调用。"""
        base = f"/{PLUGIN_NAME}"
        reg = self.context.register_web_api
        reg(f"{base}/list", self._api_list, ["GET"], "印象列表")
        reg(f"{base}/detail", self._api_detail, ["GET"], "印象详情")
        reg(f"{base}/update", self._api_update, ["POST"], "手动更新/设置印象")
        reg(f"{base}/delete", self._api_delete, ["POST"], "删除印象")
        reg(f"{base}/refresh", self._api_refresh, ["POST"], "触发刷新印象")
        reg(f"{base}/save", self._api_save, ["POST"], "保存印象到文件")
        reg(f"{base}/status", self._api_status, ["GET"], "插件状态")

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
