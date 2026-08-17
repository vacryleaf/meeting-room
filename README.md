# 独立会议室服务 MVP

这是一个完全独立的会议室任务编排服务，只使用 Python 3.11+ 标准库和 SQLite，不复用其他项目的代码、数据库、表结构、API、队列、通知机制、角色运行时或会话实现。

## 启动

```bash
cd /path/to/meeting-room-service
python -m meeting_room.main
```

默认监听 `127.0.0.1:8080`，数据库写入 `var/meeting_room.sqlite3`。服务会启动调度、outbox 恢复和租约恢复后台线程。

启动后可直接打开管理控制台：

```text
http://127.0.0.1:8080/
```

管理控制台与 HTTP 服务同源提供，不需要额外的前端构建工具或 Node.js。页面支持会议室列表、创建/关闭会议室、创建/取消任务、任务详情、会议纪要、任务榜、角色邀请、成员入会状态、Session ID、Conversation ID、启动配置管理、角色目录与启动配置绑定、本地会话记录查看和事件审计；写操作需要输入 `MEETING_ROOM_DISPATCHER_TOKEN` 对应的调度方 Token。Token 只保存在当前浏览器会话的 `sessionStorage` 中，不写入 URL。

会议室服务唤起角色有两种主链路，按角色绑定的 `launch_configs.launch_method` 选择：

1. **本地 CLI 直接拉起**（recommended）：角色注册时绑定一个 `launch_configs`。任务派发后，服务按启动配置直接以本地子进程拉起角色会话（claude：`claude -p --session-id <uuid> ...`；codex：`codex exec resume <session_id> ...`；dsh：`dsh --profile headless "<prompt>"`），用 `role_dir`/`launch_configs` 组装系统提示词与环境变量。成功后回写 `conversation_id`，管理页面可读取本地 JSONL 查看会话记录。`LocalRoleRunner` 不执行，只负责组装命令并 `Popen`。DSH 模式通过环境变量传入 API Key（`DSH_API_KEY`/`DSH_BASE_URL`），模型与 Provider 由 `~/.dsh/settings.yaml` 配置；会话记录为 zstd 压缩 JSONL，需安装 `zstd` CLI 或 `zstandard` 库才能在管理页面查看。
2. **外部角色会话适配器**：服务调度任务并创建租约 → 通过适配器唤起目标角色固定会话 → 角色会话调用会议室适配 API 接受租约并提交结果。Inbox 保留用于兼容和恢复，不作为主动唤起主链路。

配置可通过环境变量覆盖：

- `MEETING_ROOM_HOST`、`MEETING_ROOM_PORT`
- `MEETING_ROOM_DB_PATH`
- `MEETING_ROOM_DISPATCHER_TOKEN`：调度方 token，默认仅用于本地开发
- `MEETING_ROOM_ROLE_TOKENS`：JSON 对象，例如 `{"writer":"role-secret"}`
- `MEETING_ROOM_LEASE_TTL`、`MEETING_ROOM_ROLE_STALE_AFTER`
- `MEETING_ROOM_OUTBOX_CLAIM_TIMEOUT`、`MEETING_ROOM_RECOVERY_INTERVAL`、`MEETING_ROOM_DISPATCH_INTERVAL`
- `MEETING_ROOM_CLOSE_TIMEOUT`
- `MEETING_ROOM_MAX_TASK_ATTEMPTS`、`MEETING_ROOM_MAX_CHILD_DEPTH`、`MEETING_ROOM_MAX_CHILDREN`
- `MEETING_ROOM_ROLE_SESSION_ADAPTER_URL`、`MEETING_ROOM_ROLE_SESSION_ADAPTER_TOKEN`：外部角色会话适配器的 HTTP 地址和可选 token；适配器负责把任务指令投递给目标角色固定会话。
- `MEETING_ROOM_SESSION_SOURCE_KEY`：会议室服务在适配器协议中标识自身的源会话，默认 `agent:main:main`。
- `MEETING_ROOM_ROLE_SESSION_KEYS`：角色到固定会话的 JSON 映射，例如 `{"knowledge_admin":"agent:knowledge_admin:main"}`。
- `MEETING_ROOM_ROLE_DEFINITIONS`：角色注册定义 JSON，包含 `token`、`capabilities`、`concurrency_limit`；角色 token 只写入哈希，角色会话应从自身运行环境取得明文 token。
- `MEETING_ROOM_SESSION_DISPATCH_REQUIRED`：默认为 `true`；任务只会分配给已配置固定会话唤起能力的角色，不再回退到 Inbox 轮询链路。仅嵌入式兼容旧适配器时可显式设为 `false`。
- `MEETING_ROOM_ADAPTER_BASE_URL`：角色会话调用会议室适配 API 的地址；未配置时使用当前服务监听地址。

token 只以 SHA-256 哈希形式存入 `roles` 表；调度方 token 由配置提供，不落库。

## API 约定

所有 API 响应为 JSON，并包含 `request_id`；管理页面静态资源除外。客户端可发送 `X-Request-ID`，否则服务生成 `req_<uuid>`。

调度方修改接口需要：

```text
Authorization: Bearer <MEETING_ROOM_DISPATCHER_TOKEN>
Idempotency-Key: <unique-key>
```

角色接口需要：

```text
Authorization: Bearer <role-token>
X-Role-ID: <自身 role_id>
```

角色 token 必须先通过 `MeetingRoomService.register_role()` 注册，或通过 `POST /v1/roles` 注册（调度方鉴权，明文 token 只以 SHA-256 哈希写入 `roles` 表）。角色会话应从自身运行环境取得明文 token。

### 控制面

- `GET /v1/rooms`：读取会议室列表，供管理控制台发现已有会议室。
- `POST /v1/rooms`：创建 OPEN 会议室，调度方鉴权；请求体是 metadata 对象，可用 `initiated_chat_id` 标记外部发起 Chat（存入 `rooms.initiated_chat_id` 并随房间返回）。创建会议室不会隐式邀请角色。
- `GET /v1/rooms/{room_id}`：读取会议室、成员、任务和生命周期状态。
  - 额外返回 `members`、`meeting_notes`、`task_leaderboard` 和 `role_leaderboard`，供管理页面展示成员入会状态、会议纪要和任务榜。
- `GET /v1/rooms/{room_id}/members`：读取本会议室的角色成员、邀请状态以及 `session_key`、`session_id`、`conversation_id`。
- `POST /v1/rooms/{room_id}/members/invite`：邀请一个或多个已注册角色；需要调度方鉴权和幂等键，请求体示例：

  ```json
  {"role_ids":["knowledge_admin"],"context":{"purpose":"描述 fqz 知识库"}}
  ```

  该接口写入 `INVITED` 成员和 `ROOM_INVITATION` Outbox。管理页面创建会议室时会先调用 `POST /v1/rooms`，成功后再调用本接口；两个请求不是一个原子操作。
- `POST /v1/rooms/{room_id}/tasks`：创建根任务，调度方鉴权和幂等键；请求体示例：

  ```json
  {"payload":{"prompt":"整理会议纪要"},"capabilities":["writer"],"max_attempts":3,"priority":0}
  ```

  请求体额外支持 `initiated_role_id` / `initiated_chat_id` 标记发起方。任务返回 `task_name`（从 payload 的 `task_name`/`name`/`title`，缺失时回退到 prompt，截断为 200 字符）与 `initiated_role_id`/`initiated_chat_id`。

- `GET /v1/tasks/{task_id}`：读取任务、子任务和活动租约。
- `POST /v1/tasks/{task_id}/cancel`：取消非终态任务。
- `GET /v1/rooms/{room_id}/events?after=0&limit=100`：按 event_id 增量读取事件。
- `POST /v1/rooms/{room_id}/close`：OPEN 转 DRAINING；不再接受根/子任务和新租约，后台清空活动租约与 outbox 后转 CLOSED。
- `GET /v1/roles`：读取角色状态、能力、并发限制和活动租约数量，调度方鉴权；不会返回 token 或 token 哈希。
- `POST /v1/roles`：注册或更新角色，调度方鉴权；请求体包含 `role_id`、`token`、`capabilities`、`concurrency_limit` 及可选 `role_name`、`role_dir`、`launch_config_id`。绑定的启动配置必须存在。
- `GET /v1/roles/{role_id}`：读取角色详情，额外返回绑定的 `launch_config`、`active_leases` 和 `memberships`。
- `GET /v1/launch-configs` / `POST /v1/launch-configs`：列出 / 新建启动配置，调度方鉴权；请求体包含 `name`、`launch_method`（`claude`|`codex`）、`model`、`base_url`、`api_key`（明文存储、展示掩码）、`thinking_effort`、`extra_args`、`is_default`、`enabled`。`POST /v1/launch-configs/{id}`（更新）、`DELETE /v1/launch-configs/{id}`（删除并解除角色绑定）、`POST /v1/launch-configs/{id}/default`（设为唯一默认）同理。
- `GET /v1/sessions/lookup?engine=claude|codex&chat_id=...`：读取本地会话记录，调度方鉴权；claude 按 `~/.claude/projects/**/<chat_id>.jsonl` 匹配，codex 按 `~/.codex/sessions/**/*-<chat_id>.jsonl` 匹配。返回按时间排序的消息列表（text/thinking/tool_use/tool_result），未找到时返回 `found:false`。

任务调度只会选择当前会议室 `room_members.status = JOINED` 且能力匹配的角色；仅全局注册、尚未入会的角色不能领取本室任务。

任务响应会额外返回 `conversation_id`。服务会从任务的 `payload` 或 `result` 中读取以下常见字段：`conversation_id`、`conversationId`、`dialog_id`、`chat_id`、`thread_id`，也支持嵌套在 `conversation`、`dialog`、`chat`、`thread`、`data` 或 `output` 中。原始 payload/result 不会被改写。

管理页面中的“会议纪要”优先读取最近更新任务结果或 payload 中的 `meeting_notes`、`meeting_summary`、`minutes`、`summary`、`notes` 等字段；没有任务级纪要时再读取会议室 metadata。任务榜按优先级、任务状态和最近更新时间排序，当前展示前 8 项，不代表业务评分。

### 管理页面资源

- `GET /`、`GET /admin/`：管理控制台首页。
- `GET /static/styles.css`、`GET /static/app.js`：页面样式和脚本。

管理页面是同源静态资源，服务端不依赖 CORS；静态资源路径固定映射到 `meeting_room/static/`，不会根据 URL 拼接任意文件路径。

### 角色适配面

- `POST /v1/adapter/rooms/{room_id}/join`：角色使用自己的 role token 和 `invitation_id` 接受会议室邀请；可同时回传 `session_key`、`session_id`、`conversation_id`。只有调用成功后成员才变为 `JOINED`。
- `POST /v1/adapter/rooms/{room_id}/heartbeat`：维持本角色在本会议室的成员心跳，并可更新会话标识。
- `POST /v1/adapter/roles/{role_id}/heartbeat`：全局角色心跳，可更新 capabilities/concurrency_limit。
- `GET /v1/adapter/roles/{role_id}/inbox`：拉取本角色任务 offer；返回 PROCESSING outbox 项，至少一次投递。
- `POST /v1/adapter/roles/{role_id}/inbox/{outbox_id}/ack`：确认 inbox outbox 项。
- `POST /v1/adapter/tasks/{task_id}/accept`：本角色接受租约。
- `POST /v1/adapter/tasks/{task_id}/heartbeat`：续租，请求体可带 `ttl_seconds`。
- `POST /v1/adapter/tasks/{task_id}/result`：提交 `SUCCEEDED` 或 `FAILED` 结果；失败带 `retryable: true` 且仍有次数时回 READY。
- `POST /v1/adapter/tasks/{parent_id}/children`：本角色为自己当前任务提交子任务数组；系统校验父任务归属、最大深度和扇出。

角色会话被唤起时只得到自身任务和租约，并通过会议室适配 API 接受租约、续租、提交结果或创建子任务；不会得到其他角色的身份、能力或消息，也不能直接调用其他角色。邀请消息先要求角色调用入会接口；任务消息携带 `room_id`、`task_id`、`lease_id`、目标角色、适配地址和 `conversation_id` 等上下文。角色在 `join`、`accept` 或 `result` 中回传的会话标识会写回成员或任务记录，管理页面可直接查看。

### 运维面

- `GET /healthz`：进程健康。
- `GET /readyz`：关闭请求后返回 503。
- `POST /admin/drain`：调度方鉴权，进入全局 DRAINING。
- `POST /admin/shutdown`：调度方鉴权，进入 DRAINING 并令 HTTP server 停止。

## 状态与可靠性

- Room：`OPEN -> DRAINING -> CLOSED`。
- Task：`NEW -> READY -> ASSIGNED -> RUNNING -> WAITING_CHILDREN -> SUCCEEDED/FAILED/CANCELLED`。可重试失败或租约超时回 READY，超过 `max_attempts` 为 FAILED。
- Role：`OFFLINE/IDLE/BUSY/STALE/DRAINING`；长时间没有心跳的 IDLE/BUSY 角色成为 STALE。
- Lease：`OFFERED -> ACCEPTED -> EXPIRED/RELEASED`。
- SQLite 使用 WAL、外键和事务；状态迁移与事件在同一事务内写入。
- outbox 用唯一 `dedupe_key` 防止同一租约重复插入，claim/ack 允许至少一次投递；进程恢复会重新释放超时 PROCESSING 项。
- 关闭超时会把剩余非终态任务失败，原因记录为 `room_close_timeout`。

## 数据库

只使用本服务自定义的全新表：`rooms`、`tasks`、`roles`、`room_members`、`leases`、`outbox`、`events`、`idempotencies`、`launch_configs`。`rooms` 额外保存 `initiated_chat_id`；`tasks` 保存 `session_key`、`session_id`、`conversation_id`、`session_context_json`、`initiated_role_id`、`initiated_chat_id` 与 `task_name`；`roles` 保存 `role_name`、`role_dir`、`launch_config_id`；`launch_configs` 保存 `name`、`launch_method`、`model`、`base_url`、`api_key`（明文存储、展示掩码）、`thinking_effort`、`extra_args_json`、`is_default`、`enabled`。`room_members` 保存邀请、入会状态以及成员会话标识。既有库文件在启动时通过 `CREATE TABLE IF NOT EXISTS` 与 `ALTER TABLE ... ADD COLUMN`（按 `PRAGMA table_info` 缺列补列）自动迁移。不读取或迁移其他目录的数据。

## 测试

项目声明的最低版本是 Python 3.11。当前已实际通过：

```bash
python3.11 -m unittest discover -s tests -v
```

结果：`Ran 40 tests`、`OK`。新增覆盖启动配置 CRUD（API Key 掩码、唯一默认、更新保留字段、删除解除绑定、非法方法校验）、角色注册与配置绑定/校验、会议室发起 Chat 与任务发起字段/`task_name` 提取、claude/codex 本地会话 JSONL 解析（含注入上下文过滤、缺失文件报错）、本地 CLI 启动命令组装（claude/codex resume 语义），加上原有的邀请/入会门槛、会话 ID 回写、HTTP 管理页面接线、状态、鉴权、幂等、Outbox、父子任务、恢复和关闭流程。

测试使用标准库 `unittest`，测试数据库使用项目内 `var/` 下的随机文件或共享内存，会话记录解析的示例 JSONL 放在 `tests/` 下的临时目录并即刻清理，不使用系统 `/tmp` 或 Windows `%TEMP%`。

## 当前运行环境录入（2026-08-13）

真实服务（`launchd` 常驻，端口 8080）已录入以下数据，可通过管理页面「角色与启动配置」查看与维护：

| 类型 | 名称 | 方式 | 模型 | 默认 |
| --- | --- | --- | --- | --- |
| 启动配置 | `claude-main` | claude | `deepseek-v4-flash[1M]`（thinking_effort `max`，经 litellm 网关） | ✓ |
| 启动配置 | `codex-main` | codex | `gpt-5.6-luna`（thinking_effort `max`，走全局 codex 配置） | — |

角色 `main`（主调度）已注册并绑定 `claude-main`：`role_dir=/Users/vacryleaf/.role/dispatcher`，`capabilities=["dispatcher"]`，`concurrency_limit=1`。注册用的明文角色 token 为 `dbb19b092b46dc6c8540da2c073ff279`，仅以 SHA-256 哈希存入 `roles.token_hash`；角色会话从自身运行环境取明文 token。

## 跨平台说明

服务端使用 Python 标准库，路径使用 `pathlib`，HTTP 使用 `http.server.ThreadingHTTPServer`，SQLite 使用 Python 内置 `sqlite3`。项目正式支持 Python 3.11+，本轮完整验证使用 Python 3.11。代码使用标准库和平台无关路径；Windows 尚未在本机执行测试，不能宣称 Windows 已验证。macOS 和 Windows 在使用 Python 3.11+ 时启动命令设计为一致，端口、防火墙、服务管理器和信号行为由宿主系统负责。生产环境应通过环境变量提供强 token，并使用进程管理器负责拉起和停止。
