"""
astrbot_plugin_impression
为每个会话（群聊或私聊）维护一段「印象描述」，在每次 LLM 交互时注入提示词，
并由独立的「决定 LLM」判断是否需要更新印象，需要时再由「生成印象 LLM」生成新印象。

工作流程：
  1. on_llm_request：
     a) 若该会话已有印象 → 注入到 system_prompt / message_str；
     b) 异步触发更新流程（受 decide_interval 节流）。
  2. 更新流程（异步，不阻塞主请求）：
     a) 等待 decide_after_seconds 秒，让本次 AI 回复写入对话历史；
     b) 读取最近对话历史（含本次用户消息与 AI 回复）；
     c) 调用「决定 LLM」判断是否需要更新；
     d) 需要则调用「生成印象 LLM」生成新印象并持久化。

会话 key：
  - 群聊：group:<group_id>
  - 私聊：private:<user_id>

依赖 AstrBot >= 4.5.7 的 LLM 调用接口（context.llm_generate / get_current_chat_provider_id）
与 on_llm_request 钩子。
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
DATA_FILENAME = "impression_data.json"

DEFAULT_HEADER = (
    "以下是关于当前会话对象（群聊或用户）的印象描述，"
    "请在回复时参考以保持一致性与个性化："
)

DEFAULT_IMPRESSION_PROMPT = (
    "你是一个会话印象分析助手。请根据以下信息生成一段简洁的印象描述。\n\n"
    "输入信息：\n"
    "- 会话类型（群聊/私聊）\n"
    "- 名称（群聊为群名称，私聊为用户名）\n"
    "- ID（群ID或用户ID）\n"
    "- 已有印象（如有）\n"
    "- 最近对话内容（用户消息与AI回复）\n\n"
    "生成要求：\n"
    "1. 群聊印象应包含群名称、群氛围、群成员整体特点、常见话题等\n"
    "2. 私聊印象应包含用户名、用户性格、兴趣、说话风格、与AI的关系状态\n"
    "3. 印象应基于对话事实，不要凭空捏造\n"
    "4. 简洁明了，不超过200字\n"
    '5. 用第二人称描述（如"你是一个...的群"或"你是一个...的人"）\n'
    "6. 若已有印象，应在保留有效信息的基础上增量更新\n\n"
    "请严格只输出印象文本，不要输出任何解释、JSON、代码块或其他格式。"
)

DEFAULT_DECIDE_PROMPT = (
    "你是一个印象更新判断助手。请根据已有印象和最近对话，"
    "判断是否需要更新印象描述。\n\n"
    "判断标准：\n"
    "- 对话中出现了新的人物特征、兴趣、关系变化、群氛围变化等有效信息 → 需要更新\n"
    "- 对话只是普通问候、闲聊、问答，没有新的印象信息 → 不需要更新\n"
    "- 已有印象为空且对话有实质内容 → 需要更新\n"
    "- 已有印象与对话一致，无新信息 → 不需要更新\n\n"
    "请严格只输出如下 JSON，不要输出任何其他文字或解释：\n"
    '{"need_update": true, "reason": "简要原因，不超过30字"}\n'
    "或\n"
    '{"need_update": false, "reason": "无"}'
)


class ImpressionPlugin(Star):
    """为每个会话维护印象，每次交互注入并由双 LLM 决定/生成更新。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        # key -> {impression, type, group_id, group_name, user_id, user_name,
        #         created_at, updated_at, interaction_count, update_count}
        self._impressions: dict[str, dict] = {}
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
            f"[交互印象] 已启动，加载 {len(self._impressions)} 条印象；"
            f"注入方式={self._inject_mode()}，决定等待={self._decide_after_seconds()}s。"
        )

    async def terminate(self):
        self._stopping = True
        # 取消所有 pending 更新任务
        for t in list(self._pending_tasks.values()):
            if not t.done():
                t.cancel()
        self._pending_tasks.clear()
        # 取消保存任务
        if self._save_task is not None and not self._save_task.done():
            self._save_task.cancel()
            try:
                await self._save_task
            except asyncio.CancelledError:
                pass
        # 落盘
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
                return
            with open(self._data_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            imps = data.get("impressions", {}) if isinstance(data, dict) else {}
            if isinstance(imps, dict):
                self._impressions = {
                    k: v for k, v in imps.items()
                    if isinstance(v, dict) and v.get("impression")
                }
                logger.debug(f"[交互印象] 已从文件恢复 {len(self._impressions)} 条印象。")
        except Exception as e:
            logger.warning(f"[交互印象] 加载持久化数据失败: {e}")

    def _save_now(self):
        if not bool(self.config.get("persist", True)):
            return
        try:
            data = {"impressions": self._impressions}
            tmp = self._data_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self._data_path)
            self._dirty = False
        except Exception as e:
            logger.warning(f"[交互印象] 保存失败: {e}")

    # ------------------------------------------------------------------ 配置读取

    def _impression_provider_id(self) -> str:
        return (str(self.config.get("impression_provider_id") or "")).strip()

    def _decide_provider_id(self) -> str:
        return (str(self.config.get("decide_provider_id") or "")).strip()

    def _inject_mode(self) -> str:
        m = (str(self.config.get("inject_mode") or "system_prompt")).strip()
        return m if m in ("system_prompt", "append_message", "both") else "system_prompt"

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

    def _max_impression_length(self) -> int:
        try:
            v = int(self.config.get("max_impression_length", 500) or 500)
        except Exception:
            v = 500
        return max(50, v)

    def _whitelist_groups(self) -> list[str]:
        return [str(x) for x in (self.config.get("whitelist_groups") or [])]

    def _blacklist_groups(self) -> list[str]:
        return [str(x) for x in (self.config.get("blacklist_groups") or [])]

    # ------------------------------------------------------------------ 会话 key

    def _get_key(self, event: AstrMessageEvent) -> tuple[str, str, dict]:
        """返回 (key, type, info)。type 为 'group' 或 'private'。"""
        try:
            is_private = event.is_private_chat()
        except Exception:
            is_private = False
        if is_private:
            try:
                uid = str(event.get_sender_id() or "")
            except Exception:
                uid = ""
            try:
                uname = str(event.get_sender_name() or "")
            except Exception:
                uname = ""
            return f"private:{uid}", "private", {
                "user_id": uid,
                "user_name": uname,
            }
        try:
            gid = str(event.get_group_id() or "")
        except Exception:
            gid = ""
        gname = self._get_group_name(event)
        return f"group:{gid}", "group", {
            "group_id": gid,
            "group_name": gname,
        }

    def _get_group_name(self, event: AstrMessageEvent) -> str:
        """尝试从事件获取群名称。失败返回空字符串。"""
        # 方式1：事件直接提供
        for method_name in ("get_group_name",):
            try:
                m = getattr(event, method_name, None)
                if callable(m):
                    r = m()
                    if r and not asyncio.iscoroutine(r):
                        return str(r)
            except Exception:
                pass
        # 方式2：raw_message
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
        """LLM 请求前：注入已有印象 + 异步触发更新判断。"""
        try:
            if not bool(self.config.get("enable", True)):
                return
            key, type_, info = self._get_key(event)
            if not self._is_allowed(type_, info):
                return
            # 1. 注入印象
            self._inject_impression(event, key)
            # 2. 计数
            self._interaction_count[key] = self._interaction_count.get(key, 0) + 1
            if key in self._impressions:
                self._impressions[key]["interaction_count"] = self._interaction_count[key]
            # 3. 异步触发更新
            self._schedule_update(event, key, type_, info)
        except Exception as e:
            logger.warning(f"[交互印象] on_llm_request 异常: {e}")

    def _inject_impression(self, event: AstrMessageEvent, key: str):
        imp_obj = self._impressions.get(key)
        if not imp_obj or not imp_obj.get("impression"):
            return
        text = imp_obj["impression"]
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
        """节流并异步触发印象更新流程。"""
        now = time.time()
        interval = self._decide_interval()
        last = self._last_decide_ts.get(key, 0)
        if interval > 0 and now - last < interval:
            return
        # 取消该会话已有的待执行任务
        old = self._pending_tasks.get(key)
        if old is not None and not old.done():
            old.cancel()
        self._last_decide_ts[key] = now
        task = asyncio.create_task(self._update_impression(event, key, type_, info))
        self._pending_tasks[key] = task

    async def _update_impression(
        self, event: AstrMessageEvent, key: str, type_: str, info: dict
    ):
        """异步：等待回复 → 读取对话 → 决定 → 生成。"""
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

            old_obj = self._impressions.get(key, {})
            old_impression = old_obj.get("impression", "")

            # 调用「决定 LLM」
            need_update, reason = await self._decide_update(event, old_impression, conversation)
            if not need_update:
                logger.debug(f"[交互印象] {key} 无需更新: {reason}")
                return

            # 调用「生成印象 LLM」
            new_impression = await self._generate_impression(
                event, type_, info, old_impression, conversation
            )
            if new_impression:
                self._save_impression(key, type_, info, new_impression)
                logger.info(
                    f"[交互印象] {key} 印象已更新 ({len(new_impression)} 字)，原因: {reason}"
                )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"[交互印象] 更新流程异常: {e}")
        finally:
            self._pending_tasks.pop(key, None)

    # ------------------------------------------------------------------ 对话历史

    async def _get_recent_conversation(self, event: AstrMessageEvent) -> str:
        """获取最近对话历史文本。优先使用 AstrBot conversation API，失败则降级为用户消息。"""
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
        self, event: AstrMessageEvent, old_impression: str, conversation: str
    ) -> tuple[bool, str]:
        """调用「决定 LLM」判断是否需要更新印象。"""
        umo = getattr(event, "unified_msg_origin", "") or ""
        provider_id = await self._get_provider_id(self._decide_provider_id(), umo)
        if not provider_id:
            return False, "无 provider"

        prompt_tpl = str(self.config.get("decide_prompt") or DEFAULT_DECIDE_PROMPT)
        try:
            user_prompt = prompt_tpl.format(
                impression=old_impression or "（无）",
                conversation=conversation[:2000],
            )
        except Exception:
            user_prompt = (
                f"已有印象：\n{old_impression or '（无）'}\n\n"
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

    async def _generate_impression(
        self,
        event: AstrMessageEvent,
        type_: str,
        info: dict,
        old_impression: str,
        conversation: str,
    ) -> str:
        """调用「生成印象 LLM」生成新的印象描述。"""
        umo = getattr(event, "unified_msg_origin", "") or ""
        provider_id = await self._get_provider_id(self._impression_provider_id(), umo)
        if not provider_id:
            return ""

        if type_ == "group":
            type_label = "群聊"
            name_label = info.get("group_name") or info.get("group_id", "")
            id_label = info.get("group_id", "")
        else:
            type_label = "私聊"
            name_label = info.get("user_name") or info.get("user_id", "")
            id_label = info.get("user_id", "")

        user_prompt = (
            f"会话类型：{type_label}\n"
            f"名称：{name_label}\n"
            f"ID：{id_label}\n"
            f"已有印象：\n{old_impression or '（无）'}\n\n"
            f"最近对话：\n{conversation[:3000]}\n\n"
            "请生成新的印象描述（仅输出印象文本，不要任何额外内容）。"
        )

        system_prompt = str(self.config.get("impression_prompt") or DEFAULT_IMPRESSION_PROMPT)
        try:
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=user_prompt,
                system_prompt=system_prompt,
            )
            text = getattr(resp, "completion_text", "") or ""
            text = text.strip()
            # 去除可能的 markdown 代码块包裹
            text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
            text = text.strip()
            # 截断
            max_len = self._max_impression_length()
            if max_len > 0 and len(text) > max_len:
                text = text[:max_len]
            return text
        except Exception as e:
            logger.warning(f"[交互印象] 生成印象 LLM 调用失败: {e}")
            return ""

    def _save_impression(
        self, key: str, type_: str, info: dict, impression: str
    ):
        now = time.time()
        old = self._impressions.get(key, {})
        # 保留已有名称（新的为空时回填）
        if type_ == "group":
            group_name = info.get("group_name", "") or old.get("group_name", "")
            group_id = info.get("group_id", "") or old.get("group_id", "")
            record = {
                "impression": impression,
                "type": type_,
                "group_id": group_id,
                "group_name": group_name,
                "user_id": "",
                "user_name": "",
            }
        else:
            user_name = info.get("user_name", "") or old.get("user_name", "")
            user_id = info.get("user_id", "") or old.get("user_id", "")
            record = {
                "impression": impression,
                "type": type_,
                "group_id": "",
                "group_name": "",
                "user_id": user_id,
                "user_name": user_name,
            }
        record["created_at"] = old.get("created_at", now)
        record["updated_at"] = now
        record["interaction_count"] = self._interaction_count.get(key, 0)
        record["update_count"] = int(old.get("update_count", 0)) + 1
        self._impressions[key] = record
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
        for key, v in self._impressions.items():
            if q:
                target = " ".join([
                    key,
                    v.get("group_name", ""), v.get("group_id", ""),
                    v.get("user_name", ""), v.get("user_id", ""),
                    v.get("impression", ""),
                ])
                if q.lower() not in target.lower():
                    continue
            item = dict(v)
            item["key"] = key
            name = (
                v.get("group_name") or v.get("group_id") or ""
                if v.get("type") == "group"
                else v.get("user_name") or v.get("user_id") or ""
            )
            item["name"] = name
            imp = v.get("impression", "")
            item["preview"] = (imp[:80] + ("…" if len(imp) > 80 else "")) if imp else ""
            items.append(item)
        total = len(items)
        items.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
        items = items[offset: offset + limit]
        return json_response({"total": total, "items": items})

    async def _api_detail(self):
        """返回单条印象详情。query: key"""
        key = (request.query.get("key", "") or "").strip()
        if not key:
            return error_response("缺少 key", status_code=400)
        v = self._impressions.get(key)
        if not v:
            return error_response("印象不存在", status_code=404)
        item = dict(v)
        item["key"] = key
        return json_response(item)

    async def _api_update(self):
        """手动更新/设置印象。body: {key, impression}"""
        body = {}
        try:
            body = await request.json(default={}) or {}
        except Exception as e:
            logger.warning(f"[交互印象] update 读取请求体失败: {e}")
            body = {}
        if not isinstance(body, dict):
            body = {}
        key = str(body.get("key") or "").strip()
        impression = str(body.get("impression") or "").strip()
        if not key:
            return error_response("缺少 key", status_code=400)
        if not impression:
            return error_response("印象内容不能为空", status_code=400)
        # 若有既有记录，复用类型与 id；否则根据 key 前缀推断
        old = self._impressions.get(key) or {}
        type_ = old.get("type")
        info = {}
        if not type_:
            if key.startswith("group:"):
                type_ = "group"
                info["group_id"] = key[len("group:"):]
                info["group_name"] = ""
            else:
                type_ = "private"
                uid = key[len("private:"):] if key.startswith("private:") else key
                info["user_id"] = uid
                info["user_name"] = ""
        else:
            if type_ == "group":
                info["group_id"] = old.get("group_id", "")
                info["group_name"] = old.get("group_name", "")
            else:
                info["user_id"] = old.get("user_id", "")
                info["user_name"] = old.get("user_name", "")
        self._save_impression(key, type_, info, impression)
        self._save_now()
        logger.info(f"[交互印象] 已手动更新 {key} 的印象（{len(impression)} 字）。")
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
        if key not in self._impressions:
            return error_response("印象不存在", status_code=404)
        del self._impressions[key]
        self._dirty = True
        self._save_now()
        logger.info(f"[交互印象] 已删除印象 {key}")
        return json_response({"ok": True, "key": key})

    async def _api_refresh(self):
        """触发刷新印象：清除节流并立即进入「决定→生成」流程（异步）。
        body: {key}，无 key 则刷新全部。"""
        body = {}
        try:
            body = await request.json(default={}) or {}
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        key = str(body.get("key") or "").strip()
        if key:
            if key not in self._impressions:
                return error_response("印象不存在", status_code=404)
            self._last_decide_ts[key] = 0
            old = self._pending_tasks.get(key)
            if old is not None and not old.done():
                old.cancel()
            # 异步触发决定→生成（无法立即给出结果）
            return json_response({
                "ok": True,
                "key": key,
                "msg": "已触发刷新，流程正在异步执行，请稍后查看详情。",
            })
        # 刷新全部：重置节流时间戳
        for k in list(self._impressions.keys()):
            self._last_decide_ts[k] = 0
        return json_response({
            "ok": True,
            "msg": f"已重置全部 {len(self._impressions)} 条印象的节流，下次交互时会立即判定更新。",
        })

    async def _api_save(self):
        """立即把内存中的印象保存到文件。"""
        self._save_now()
        return json_response({"ok": True, "count": len(self._impressions)})

    async def _api_status(self):
        """返回插件状态。"""
        from collections import Counter
        type_counter = Counter(v.get("type", "") for v in self._impressions.values())
        pending = sum(1 for t in self._pending_tasks.values() if not t.done())
        return json_response({
            "enable": bool(self.config.get("enable", True)),
            "inject_mode": self._inject_mode(),
            "impression_provider_id": self._impression_provider_id() or "(会话默认)",
            "decide_provider_id": self._decide_provider_id() or "(会话默认)",
            "count": len(self._impressions),
            "by_type": dict(type_counter),
            "decide_interval": self._decide_interval(),
            "decide_after_seconds": self._decide_after_seconds(),
            "pending_tasks": pending,
            "persist": bool(self.config.get("persist", True)),
        })

    # ------------------------------------------------------------------ 管理指令

    @filter.command("impression_list", alias={"印象列表"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_list(self, event: AstrMessageEvent, *args, **kwargs):
        """列出所有印象。"""
        if not self._impressions:
            yield event.plain_result("当前没有任何印象。")
            return
        lines = ["【印象列表】"]
        for i, (key, v) in enumerate(self._impressions.items(), 1):
            t = v.get("type", "")
            if t == "group":
                name = v.get("group_name") or v.get("group_id") or ""
            else:
                name = v.get("user_name") or v.get("user_id") or ""
            imp = (v.get("impression") or "")
            upd = v.get("updated_at", 0)
            upd_str = (
                datetime.fromtimestamp(upd).strftime("%Y-%m-%d %H:%M")
                if upd else ""
            )
            preview = imp[:50] + ("…" if len(imp) > 50 else "")
            lines.append(f"{i}. [{t}] {name} ({key})")
            lines.append(f"   更新: {upd_str} | 更新次数: {v.get('update_count', 0)} | 交互: {v.get('interaction_count', 0)}")
            lines.append(f"   {preview}")
        yield event.plain_result("\n".join(lines))

    @filter.command("impression_show", alias={"查看印象"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_show(self, event: AstrMessageEvent, *args, **kwargs):
        """查看印象详情：/查看印象 [key关键词]，无参数则查当前会话。"""
        text = (getattr(event, "message_str", "") or "").strip()
        parts = text.split(maxsplit=1) if text else []
        target = parts[1].strip() if len(parts) >= 2 else ""

        imp = None
        key_shown = ""
        if not target:
            key, _, _ = self._get_key(event)
            imp = self._impressions.get(key)
            key_shown = key
        else:
            for k, v in self._impressions.items():
                if target in k:
                    imp = v
                    key_shown = k
                    break
        if not imp:
            yield event.plain_result(
                f"未找到印象{(f'（关键词: {target}）') if target else '（当前会话无印象）'}。"
            )
            return

        lines = ["【印象详情】"]
        lines.append(f"Key: {key_shown}")
        lines.append(f"类型: {imp.get('type', '')}")
        if imp.get("type") == "group":
            lines.append(f"群名称: {imp.get('group_name', '')}")
            lines.append(f"群ID: {imp.get('group_id', '')}")
        else:
            lines.append(f"用户名: {imp.get('user_name', '')}")
            lines.append(f"用户ID: {imp.get('user_id', '')}")
        upd = imp.get("updated_at", 0)
        lines.append(
            f"更新时间: {datetime.fromtimestamp(upd).strftime('%Y-%m-%d %H:%M') if upd else ''}"
        )
        lines.append(f"更新次数: {imp.get('update_count', 0)} | 交互次数: {imp.get('interaction_count', 0)}")
        lines.append("")
        lines.append("印象内容：")
        lines.append(imp.get("impression", ""))
        yield event.plain_result("\n".join(lines))

    @filter.command("impression_delete", alias={"删除印象"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_delete(self, event: AstrMessageEvent, *args, **kwargs):
        """删除印象：/删除印象 <key关键词>。"""
        text = (getattr(event, "message_str", "") or "").strip()
        parts = text.split(maxsplit=1) if text else []
        if len(parts) < 2 or not parts[1].strip():
            yield event.plain_result("用法: /删除印象 <key关键词>，如 group:123456 或 123456")
            return
        target = parts[1].strip()
        keys_to_del = [k for k in self._impressions if target in k]
        if not keys_to_del:
            yield event.plain_result(f"未找到包含 '{target}' 的印象。")
            return
        for k in keys_to_del:
            del self._impressions[k]
        self._dirty = True
        self._save_now()
        yield event.plain_result(
            f"已删除 {len(keys_to_del)} 条印象：\n" + "\n".join(keys_to_del)
        )

    @filter.command("impression_set", alias={"设置印象"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_set(self, event: AstrMessageEvent, *args, **kwargs):
        """手动设置当前会话的印象：/设置印象 <内容>。"""
        text = (getattr(event, "message_str", "") or "").strip()
        parts = text.split(maxsplit=1) if text else []
        if len(parts) < 2 or not parts[1].strip():
            yield event.plain_result("用法: /设置印象 <印象内容>")
            return
        content = parts[1].strip()
        key, type_, info = self._get_key(event)
        self._save_impression(key, type_, info, content)
        self._save_now()
        yield event.plain_result(f"已为 {key} 设置印象（{len(content)} 字）。")

    @filter.command("impression_refresh", alias={"刷新印象"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_refresh(self, event: AstrMessageEvent, *args, **kwargs):
        """强制触发当前会话的印象刷新（忽略节流间隔）。"""
        key, type_, info = self._get_key(event)
        if not self._is_allowed(type_, info):
            yield event.plain_result("当前会话不在处理范围内（白/黑名单或私聊设置）。")
            return
        old = self._pending_tasks.get(key)
        if old is not None and not old.done():
            old.cancel()
        self._last_decide_ts[key] = 0
        task = asyncio.create_task(self._update_impression(event, key, type_, info))
        self._pending_tasks[key] = task
        yield event.plain_result(
            f"已触发 {key} 的印象刷新，将在 {int(self._decide_after_seconds())} 秒后完成，稍后用 /查看印象 查看。"
        )

    @filter.command("impression_save", alias={"保存印象"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_save(self, event: AstrMessageEvent, *args, **kwargs):
        """手动保存所有印象到文件。"""
        self._save_now()
        yield event.plain_result(f"已保存 {len(self._impressions)} 条印象到文件。")

    @filter.command("impression_status", alias={"印象状态"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_status(self, event: AstrMessageEvent, *args, **kwargs):
        """查看插件状态。"""
        from collections import Counter
        type_counter = Counter(v.get("type", "") for v in self._impressions.values())
        pending = sum(1 for t in self._pending_tasks.values() if not t.done())
        lines = [
            "【交互印象】状态",
            f"启用: {bool(self.config.get('enable', True))}",
            f"注入方式: {self._inject_mode()}",
            f"生成印象 provider: {self._impression_provider_id() or '(会话默认)'}",
            f"决定 provider: {self._decide_provider_id() or '(会话默认)'}",
            f"印象总数: {len(self._impressions)}",
            f"  群聊: {type_counter.get('group', 0)}",
            f"  私聊: {type_counter.get('private', 0)}",
            f"决定间隔: {self._decide_interval()}s",
            f"决定等待: {self._decide_after_seconds()}s",
            f"待处理任务: {pending}",
            f"持久化: {bool(self.config.get('persist', True))}",
        ]
        yield event.plain_result("\n".join(lines))
