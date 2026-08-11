# astrbot_plugin_impression 交互印象

> 本插件由AI辅助完成，如有问题请前往 `https://qm.qq.com/q/2HuArULfbq` 反馈

一个 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 插件：为每个会话（群聊或私聊）维护一段「印象描述」，在每次 LLM 交互时注入提示词，并由**两个独立可配置的 LLM**协作完成印象更新：

- **生成印象 LLM**（`impression_provider_id`）：负责生成/更新印象描述
- **决定 LLM**（`decide_provider_id`）：负责判断本次交互是否需要更新印象

两者可分别选用不同的模型提供商（例如生成用强模型、决定用快模型），留空则自动用当前会话配置的聊天模型。

## 工作流程

1. **注入印象**：每次 `on_llm_request` 时，若该会话已有印象，则按 `inject_mode` 追加到 `system_prompt` / `message_str` / 两者。
2. **触发更新**：异步（不阻塞主请求）启动更新流程，受 `decide_interval` 节流。
3. **等待回复**：`decide_after_seconds` 秒后读取对话历史（含本次 AI 回复）。
4. **决定**：调用「决定 LLM」判断是否需要更新，输出 `{"need_update": bool, "reason": str}`。
5. **生成**：需要时调用「生成印象 LLM」生成新印象，持久化保存。

## 会话 key

- 群聊：`group:<group_id>`，印象包含群名称、群氛围、群成员特点等
- 私聊：`private:<user_id>`，印象包含用户名、用户性格、兴趣、说话风格等

## 功能特性

- 🧠 **双 LLM 协作**：生成印象与决定是否更新分别用独立可配置的模型，兼顾质量与成本
- 💉 **提示词注入**：每次交互自动把已有印象注入 LLM，保持回复一致性与个性化
- 🌐 **群聊/私聊通吃**：群聊按群区分（含群名称），私聊按用户区分
- ⏱️ **节流控制**：`decide_interval` 避免每次交互都调用决定 LLM
- ⏳ **等待回复**：`decide_after_seconds` 让决定 LLM 能读到本次 AI 回复，更准确判断
- 💾 **持久化**：印象保存到 `impression_data.json`，重启后恢复
- 🧹 **精细过滤**：群白名单 / 黑名单、私聊开关
- 🛠️ **管理指令**：列表、查看、删除、设置、刷新、保存、状态

## 环境要求

- AstrBot >= 4.5.7
- 依赖 `@filter.on_llm_request` 钩子与 `context.llm_generate` / `get_current_chat_provider_id` 接口

## 安装

将整个 `astrbot_plugin_impression` 文件夹放入 AstrBot 的插件目录（`data/plugins/`），重启 AstrBot 或在 WebUI 中重载插件即可。

## 配置项

在 AstrBot WebUI 的插件配置页可调整以下项：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `enable` | `true` | 是否启用 |
| `impression_provider_id` | `""` | 生成印象的 LLM 提供商（留空=会话默认） |
| `decide_provider_id` | `""` | 决定是否更新的 LLM 提供商（留空=会话默认） |
| `inject_mode` | `system_prompt` | 注入方式：`system_prompt` / `append_message` / `both` |
| `header_text` | 见配置 | 注入印象的头部说明 |
| `impression_prompt` | 见配置 | 生成印象 LLM 的系统提示词 |
| `decide_prompt` | 见配置 | 决定 LLM 的系统提示词（输出 JSON） |
| `decide_interval` | `0` | 同一会话两次决定的最小间隔（秒，0=每次判断） |
| `decide_after_seconds` | `5` | 决定前等待回复秒数（0=立即基于用户消息判断） |
| `max_impression_length` | `500` | 印象最大长度（超出截断） |
| `include_private` | `true` | 是否处理私聊 |
| `whitelist_groups` | `[]` | 只处理这些群 ID（留空=所有群） |
| `blacklist_groups` | `[]` | 不处理这些群 ID |
| `persist` | `true` | 是否持久化到文件 |

## 管理指令

| 指令 | 别名 | 说明 |
|---|---|---|
| `/impression_list` | `/印象列表` | 列出所有印象（预览前 50 字） |
| `/impression_show [关键词]` | `/查看印象` | 查看印象详情；无参数=当前会话 |
| `/impression_delete <关键词>` | `/删除印象` | 删除包含关键词的印象 |
| `/impression_set <内容>` | `/设置印象` | 手动设置当前会话的印象 |
| `/impression_refresh` | `/刷新印象` | 强制触发当前会话的印象刷新（忽略节流） |
| `/impression_save` | `/保存印象` | 手动保存所有印象到文件 |
| `/impression_status` | `/印象状态` | 查看插件状态 |

> 所有指令仅管理员可用。

## 数据文件

- `impression_data.json`：持久化的印象数据（`{"impressions": {...}}`）。
  每条记录结构：
  ```json
  {
    "impression": "印象文本",
    "type": "group | private",
    "group_id": "", "group_name": "",
    "user_id": "", "user_name": "",
    "created_at": 0, "updated_at": 0,
    "interaction_count": 0, "update_count": 0
  }
  ```

## 注意事项

- `on_llm_request` 钩子依赖 AstrBot 框架支持。若当前版本不支持该钩子，注入会静默失效（不影响其他功能），日志中可能出现「注入异常」警告。
- 对话历史读取优先尝试 `context.get_conversation_history` 与 `user_manager`，若都不可用则降级为仅基于用户消息判断（不影响功能，但决定 LLM 看不到 AI 回复）。建议 `decide_after_seconds` 设为 0 时配合降级模式。
- 双 LLM 都会消耗 token：决定 LLM 每次交互（受 `decide_interval` 节流）调用一次，生成 LLM 仅在决定为「需要更新」时调用。
- 跨会话共享：群聊印象按群 ID 区分，群内所有成员共享同一段印象；私聊印象按用户 ID 区分。

## 版本

- v1.0.0：初始版本，实现双 LLM 协作的印象注入与更新。
