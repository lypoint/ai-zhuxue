# API 参考

Base URL：本地开发 `http://localhost:8100`；Android 模拟器内 `http://10.0.2.2:8100`。
交互式文档：服务启动后访问 `/docs`（Swagger UI）与 `/redoc`。

**鉴权**：除 `/health` 与 `/auth/*` 外均需 `Authorization: Bearer <JWT>`。JWT 区分 `role`（guardian/student），角色不匹配返回 403。

**通用错误**：`{"detail": "<中文原因>"}`（FastAPI 统一格式）。

---

## 系统

### GET /health
健康检查。返回 `{"status","env","fence_mode","llm_provider"}`。无鉴权。

---

## 认证 `/auth`

### POST /auth/guardian/register — 监护人注册或登录
```json
{
  "phone": "13800001111",        // 11 位大陆手机号
  "sms_code": "123456",          // dev 固定码；生产接短信服务商
  "nickname": "爸爸"
}
```
→ `200 {"token": "<jwt>", "role": "guardian"}`
号码认证服务未配置或不可用时返回 503。
副作用：新监护人自动创建 Family + FamilySettings（审查 default-on，每日上限 200）。

### POST /auth/guardian/google — Google Play 账号登录

请求体 `{"id_token":"Google ID token"}`，须携带 `X-App-Channel: googleplay`。验证 Google 签名、发行者、OAuth Web 客户端 audience、有效期及已验证邮箱后返回现有 `TokenOut`。按 Google `sub` 创建或复用家庭，不按邮箱合并账号。凭证无效返回401，未配置或上游连接失败返回503。Google Play 渠道的短信发送、短信登录和本机号码接口返回403；其他渠道调用 Google 登录返回403。Google 家长没有手机号时，家庭信息中 `phone` 为 null。

### POST /auth/student/login — 学生端登录（凭绑定码）
```json
{"bind_code": "6E629AC5", "installation_id": "uuid-from-keychain", "nickname": "小明"}
```
→ `200 {"token","role":"student", "student_id", "student_device_id", "replaced_device_count"}`。installation_id 持久化用于找回同一孩子；重新绑定时新设备生效，旧设备全部吊销。旧 device_id 参数仅在迁移期兼容，不再作为学生业务身份。
错误：`400 bind code invalid or expired`（码不存在/已使用/超 10 分钟）。

---

## 绑定 `/bind`（guardian）

### POST /bind/code — 生成绑定码
→ `200 {"code": "A3F9C2B1", "expires_at": "..."}`
8 位大写十六进制，10 分钟有效，一次性。二维码内容即该 code。

### GET /bind/codes — 当前有效码列表
→ `200 [{"code","expires_at"}]`（未使用且未过期）。

### DELETE /bind/codes/{code} — 作废绑定码
仅限所属家庭的监护人；未使用码作废后不可再次登录，重复或跨家庭返回 404。

---

## 学生聊天 `/chat`（student）

### POST /chat — 发送消息（围栏内）
```json
{"conversation_id": 3,     // 可空：空则新建对话
 "content": "帮我讲解一元一次方程"}   // 1..4000 字符
```
→ `200 MessageOut`（**assistant 回复**）：
```json
{"id":12,"role":"assistant","content":"…","fence_action":"allow|rewrite|reject",
 "tokens_in":0,"tokens_out":0,"created_at":"…"}
```
错误码：
| 码 | 含义 |
|---|---|
| 423 | 22:00–6:00 时段禁用（未成年人模式） |
| 429 | 当日消息上限用完（家长可配置，10–1000） |
| 503 | LLM 不可用（未配 Key/上游故障）——围栏已扣留内容为 reject 时不经过此错误 |
| 404 | conversation 不存在或不属于该学生 |

**输出格式**：系统提示要求模型以 Markdown 输出（标题/列表/表格/代码块），数学公式用 LaTeX（行内 `$...$`、独立 `$$...$$`）；客户端（Flutter gpt_markdown / Web KaTeX）负责渲染。

**行为要点**：`reject` 的回复内容为固定引导话术（含求助家长/老师提示），不经过 LLM；`rewrite` 会在系统提示中注入引导语把话题带回学习。

### GET /chat/conversations?conversation_id=N — 拉取某对话全部消息
→ `200 [MessageOut...]`（学生端重进 App 后恢复上下文）。

---

## 家长端 `/parent`（guardian；审查内容只读，成绩/评估/管控使用独立写接口）

### GET /parent/family — 家庭总览
```json
{"guardian": {"id","phone","nickname"},
 "students": [{"id","nickname","grade_band"}],
 "settings": {"daily_message_cap": 200, "review_enabled": true}}
```
家庭根对象另返回 `timezone`（确认的 IANA 时区，历史家庭可为 null）及 `legacy_timezone_offset_hours`（当前 `TZ_OFFSET_HOURS`）。`GET /chat/availability` 同样返回这两个字段；原生端在时区尚未确认时用此偏移显示日期，避免误用设备时区。`PUT /parent/timezone` 保存 IANA 时区，每 24 小时最多变更一次，失败不改变原设置。

### PUT /parent/guardian/nickname — 修改当前监护人名字
`{"nickname": "小明妈妈"}`（去除首尾空白后为 1–50 字符）→ `200 {"ok": true, "nickname": "小明妈妈"}`。
仅修改登录监护人；家庭总览返回新名字，再次登录时保留。非法名字 → 422。

### GET /parent/students/{student_id}/conversations — 该学生全部对话
→ `200 [ConversationOut...]`（按 id 倒序，含老师姓名/头像快照和 `student_deleted` 标记）。
支持 `status=all|active|deleted` 筛选；学生不属于本家庭 → 404。

### GET /parent/conversations/{id}/messages — 逐条消息
→ `200 [MessageOut...]`（含每条的 `fence_action` 以及会话老师快照 `teacher_id`、`teacher_name`、`teacher_avatar_url`）。

### POST /parent/conversations/{id}/feedback — 提交围栏误判
`{"message_id": 12, "event_id": 18, "note": "可选说明"}` → `{ "ok": true, "feedback_id": 3, "status": "open" }`。仅限本家庭；反馈进入 CMS 失效样本队列，重复开放反馈幂等返回。

### GET /parent/conversations/{id}/fence-events — 围栏判定流水
→ `200 [FenceEventOut...]`：
```json
{"id":1,"stage":"classifier|whitelist|second_pass|policy",
 "decision":"allow|rewrite|reject","category":"study|entertainment|sensitive|other",
 "confidence":0.7,"intent":"study|harm|safety_education",
 "safety_education":false,"created_at":"…"}
```

### GET /parent/students/{student_id}/export — 审查数据全量导出（条例 34 复制权）
→ `200` JSON：`{student, exported_at, conversations:[{id,title,messages,fence_events}]}`。只读，跨家庭 404。

### DELETE /parent/students/{student_id} — 学生注销（个保法删除权）
- 默认：**匿名注销**——学生停用（旧 token 立即失效）、昵称/设备号脱敏，对话内容保留（删除范围与审查留存的边界待法务意见问题 1）；
- `?purge=true`：连同对话、消息、围栏流水硬删除。
→ `200 {"ok": true, "mode": "anonymized"|"purged"}`

### GET /parent/students/{student_id}/usage — 用量统计
→ `200 {total:{tokens_in,tokens_out}, today:{…}}`。家长接口不返回平台成本金额；成本统计仅供 CMS 运营使用。

### POST /chat/heartbeat — 活跃心跳（student，P1 时长管控数据源）
`{"seconds": 60}`（1–120，学生端聊天页前台每 60s 上报，进入后台时上报剩余秒数）→ `{"ok": true, "day", "total_seconds"}`。
防刷：单次 ≤120 秒；当日累计最多 480 分钟，超出部分截断。服务端按时长上限（FamilySettings.daily_minutes_cap，0=不限）在 `/chat` 返回 429 文案「今天的学习时间用完了」。

### POST /chat/heartbeat/reports — 可重试的原生活跃心跳

学生鉴权。请求包含 `seconds`（整数1–120）、`report_id`（固定UUID，可使用32位hex）和带时区的UTC `ended_at`。每次重试保持三字段不变。服务端按捕获时刻计算家庭学习日，跨午夜拆分；7天内可以补传，未来超过2分钟的时间拒绝。返回 `ok, report_id, duplicate, day, total_seconds, credited`，其中 `credited` 为各日期实际增加的秒数。

同编号同内容重试返回原回执并设置 `duplicate=true`；改内容或跨设备重用编号返回409，超过补传期限且没有已保存回执返回410，字段/时间错误422，失效设备401。每个学习日最多存储480分钟。旧版 `/chat/heartbeat` 继续接受仅seconds的请求，沿用接收当天口径，不具备幂等补传能力。新客户端只使用独立的reports路径；旧服务404时保留报告，禁止回退旧接口重试。

`GET /chat/heartbeat/protocol` 返回 `version=2, replay_days=7`。`POST /chat/heartbeat/diagnostics` 接收最多20条固定词汇诊断，字段与日志排查见[心跳诊断](telemetry.md#学习时长心跳诊断2026-11-30)。心跳HTTP结果返回 `X-Request-ID`；客户端使用相同报告编号作为 `X-Trace-ID` 便于关联。限流、鉴权失败也记录HTTP结果，不记录原始请求正文、Authorization或查询参数。

### GET /chat/sessions — 学生端会话列表（student，Codex 风格抽屉数据源）
→ `200 [{conversation_id, title, message_count, pinned, last_time}]`（置顶优先，其余按最近更新倒序，最多 100 条）。

### PUT /chat/sessions/{id}/pin — 置顶/取消置顶（student）
`{"pinned": true|false}` → `200 {"ok": true, "pinned"}`。仅限本人会话。

### PATCH /chat/sessions/{id} — 重命名会话（student）
`{"title": "新标题"}`（1–100 字符）→ `200 {"ok": true, "title"}`。仅限本人会话，跨家庭/他人 404。

### DELETE /chat/sessions/{id} — 删除会话（student）
学生侧软删除：学生端隐藏，家长审查、搜索、导出仍可见并标记 `student_deleted=true`，删除不回滚次数、时长和成本。跨家庭/他人 404；家庭注销/法务删除才触发正式数据删除。

### GET /chat/latest — 学生端恢复最近对话（student）
→ `200 {conversation_id: int|null, messages: [MessageOut...]}`

### PUT /parent/settings — 更新管控设置（P1：含自定义休息时段）
```json
{"daily_message_cap": 100, "review_enabled": true,
 "quiet_enabled": true, "quiet_start": 22, "quiet_end": 6,
 "notify_fence": true}
```
→ `200 {"ok": true}`。`quiet_*` 为**家长自定义禁用时段**（覆盖全局 22–6；`quiet_enabled=false` 整体关闭）。学生端触发时 423 文案带实际时段。`daily_minutes_cap`（0–480）为每日真实使用时长上限（心跳累计，0=不限）。`notify_fence=false` 关闭围栏改写类通知（**security 安全告警不可关闭**）。

家庭级接口仅管理次数、时长、休息时段和通知；不接受 `fence_level` / `forbidden_words`，旧客户端须升级后在具体孩子下管理围栏，避免误改其他孩子。

### GET /parent/students/{id}/fence-settings、PUT /parent/students/{id}/fence-settings

读写指定孩子的 `{"fence_level":"strict","forbidden_words":[]}`，仅所属家庭的家长可操作，跨家庭返回 404。PUT 支持部分更新，省略时保留原值。`GET /parent/family` 和 `GET /parent/students` 的每个孩子条目中返回 `fence_settings`；家庭 `settings` 不再返回围栏字段。

`POST /parent/students` 创建孩子时可同时传入 `fence_level` 和 `forbidden_words`，与孩子、专属绑定码在同一事务中保存。新孩子默认 `strict`、空违禁词；家长端添加流程会在生成孩子及绑定码之前引导确认这两项设置，取消不会创建孩子。每个孩子卡片的“围栏设置”入口可独立修改，重新绑定设备不会重置设置。历史家庭违禁词通过迁移一次性复制到现有有效孩子，后续不再读取家庭违禁词。旧库的家庭字段仅保留用于回滚，不参与聊天判定。

自定义 `forbidden_words` 始终优先于该孩子的档位，命中即固定拒答并引导学习。

- `strict`（严格）：学习内容放行；其他内容引导学习；敏感内容固定拒答并引导。
- `relaxed`（宽松）：允许普通闲聊、娱乐；判为危害儿童身心健康的敏感内容引导学习。正常情绪倾诉、心理知识和求助允许回答。
- `off`（不设围栏）：未命中自定义违禁词时，跳过聊天输入分类和输出内容拦截，生成提示也不再限定学习话题。上游模型仍可能自行拒答。

以上档位适用于普通和流式聊天，包括重试；次数、时长、休息时段、订阅权限独立生效。宽松档的语义识别依赖现有分类模型；规则降级仅识别已有关键词和正则，不能保证识别所有心理危害表达。

### PUT /parent/students/{id}/nickname — 修改孩子昵称（家长）
`{"nickname": "新昵称"}` → `200 {"ok": true}`。绑定后改名，跨家庭 404。

### GET /chat/my-stats — 学生自己的学习统计（student）
→ `200 {"today": {questions, blocked, minutes}, "week": {questions, blocked, minutes, active_days}, "favorites": n}`
口径与家长端摘要一致（只统计学生消息、真实时长优先），学生可在端内感知自己的使用情况。

### GET /parent/students/{id}/search — 审查内容搜索（家长）
`?q=`（≥2 字符，否则 422）→ 标题或消息全文匹配，倒序 ≤50 条：
`[{conversation_id, title, message_id, role, snippet, fence_action, created_at}]`。跨家庭 404。

### 生成侧内容安全复核（服务端行为，非端点）
assistant 生成完成后全文再过一次分类器（stage=`output_check`）：sensitive → 落库替换为拒绝话术 + security 告警。所有输出在展示及提交存储前先全文复核；审核不可用时拒绝。`live=true` 和 `STREAM_RECHECK_FIRST=false` 保留兼容但不能绕过审核。

`POST /chat/stream` 始终先缓冲全文、审核后再发送 `delta`，包括 `live=true`。家长话题围栏 off/relaxed 只放宽话题范围，不能关闭平台安全标准。

### GET /parent/students/{id}/summary — 学习摘要（P1，家长首页）
→ `200 {"today": {questions, blocked, guided, study, minutes}, "week": {…, active_days}}`
全部指标只统计学生消息；`minutes` 优先取端侧心跳累计的**真实使用时长**，无心跳数据时回退为消息跨度估算。

---

## Web 端

### GET /web — Web 学习助手（仅聊天，无鉴权，HTML）
单页实现：绑定码激活（复用 `/auth/student/login`）→ 聊天（复用 `POST /chat`）→ 重进恢复（复用 `/chat/latest`）。**范围冻结**：审查/管理功能不进 web 端。

## 限流

`/auth/*` 每 IP 每分钟 20 次、`/chat*` 每 IP 每分钟 300 次且每学生每分钟 30 次、`/admin/login` 每 IP 每分钟 10 次、其余 `/admin/*` 每 IP 每分钟 120 次。数据库固定分钟计数在多进程间共享，超限 429，`ENV=test` 时豁免。反向代理部署须正确配置可信代理地址，使应用获得真实客户端 IP。

## 数据模型约定

- 时间均为 UTC ISO8601（SQLite 落库为 naive UTC）。
- `fence_action` 为 null 表示该消息未经过围栏（当前仅 assistant 首条引导/系统消息）。
- 家长审查接口不提供改写历史消息的能力；学生会话删除为软删除，家庭注销/法务流程才触发正式数据删除（见 compliance-design.md）。


---

## CMS `/admin`（RBAC 管理员）

鉴权（2026-09-19 RBAC 改造）：
1. **库内管理员**：`POST /admin/login {username, password}` → `{token, role, name}`（session_token 存库比对）；角色 `super`（全部权限）/ `admin`（普通管理员）/ `support`（客服最小权限）；迁移期 `ops` 按 `admin` 兼容。

管理后台前端已拆分为独立服务（`../cms`，默认端口 8101）：单页托管于 `GET /`，仅支持账号密码登录；登录后使用限时会话凭证调用 `/admin` API。admin 和 support 角色按权限隐藏操作入口。页面后端地址由 `CMS_API_BASE` 环境变量注入，未配置时同源兜底。敏感操作留痕 `GET /admin/logs`（super 可查看全部，admin/support 仅查看本人记录）。

### GET /admin/overview — 核心运营面板
```json
{"scale": {"families","guardians","students","conversations","messages"},
 "activity": {"messages_today","messages_yesterday"},
 "fence": {"by_decision": {...}, "by_category": {...}},
 "cost": {"total_cny","today_cny"},
 "llm_group": {"name","provider","chat_model","fence_model"}}
```
成本口径：优先上游真实 cost（openrouter accounting 落库 UsageLog.cost），缺省按已核实厂商现价估算。

### GET /admin/families?page=&size= — 家族列表
监护人手机号脱敏（139****0000）；含学生列表与消息量。

### POST /admin/families/{id}/bind-code — 客服协助绑定
客服、管理员和超级管理员可生成一次性新孩子码或重新绑定码；仅返回码、有效期和目标孩子，不返回聊天内容。

### DELETE /admin/families/{id}/bind-code/{code} — 作废绑定码
admin/super/support 均可作废该家庭尚未使用的绑定码，并写入操作日志。

### GET /admin/fence-events?decision=&page= — 围栏流水审计

### GET/PATCH /admin/fence-feedback — 误判反馈与失效样本
`GET` 返回待复核反馈；客服角色的消息内容脱敏。`PATCH /admin/fence-feedback/{id}` 使用 `status=open|reviewed|dismissed`，仅 super/admin 可修改并写入日志。

### GET/POST /admin/fence-configs — 独立围栏配置
`POST`（super）：`{name, base_url, api_key, model_id}`；名称唯一，Key 加密存储且列表只返回 `has_key`。被 LLM 分组引用时不可删除。

### POST /admin/teacher-avatar — 上传老师头像
super/admin 发送原始 PNG、JPEG 或 WebP 文件（≤2 MB）；返回可供 App 与 Web 直接显示的 HTTPS URL。

### GET /admin/llm-groups — 分组列表（含当前生效分组）
### POST /admin/llm-groups — 创建分组 `{name, base_url, api_key, model_id, fence_config_id, teacher_name, teacher_avatar_url, post_trial_daily_free_count, tag?}`（super）
### PUT /admin/llm-groups/{id}/activate — 激活（全局唯一生效；**新对话立即生效，无需重启**）（super）

### 会员赠送/扣除（2026-09-19，super/admin）
- `POST /admin/families/{id}/grant {days: 1–3650, note?}` — 赠送会员天数（自当前到期日起顺延，试用中则自今起）；
- `POST /admin/families/{id}/revoke {days: 1–3650, note?}` — 扣除会员天数（到期时间提前 N 天，最早扣到当前时间即立即到期）；
- `GET /admin/logs?page=&size=` — 操作日志（admin/action/detail，倒序；赠送/扣除/分组变更全留痕）。
admin 可执行赠送/扣除并由 CMS 二次确认；support 不能直接生效，价格、账号和分组创建/激活/删除仍仅 super。

### 家庭标签路由（2026-09-19）

分组可绑定**标签**（`tag`，唯一），家庭可持有一个标签。聊天/围栏调用的模型按家庭路由，优先级：

1. **家庭标签**：`families.tag` 对应 `llm_groups.tag` 相同的分组（跨 provider/model 差异化，如 beta 家庭走 glm、正式家庭走 deepseek）；
2. **全局激活**分组（is_active）；
3. **环境变量**。

端点：
- `POST /admin/llm-groups` 增加 `tag` 字段（唯一，重复绑定 400）；
- `GET /admin/llm-groups` 返回 `tag` 与 `tagged_families` 数；
- `PUT /admin/families/{id}/tag` `{tag: "beta"|null}` 打/清标签（标签须已绑定分组，否则 400）；
- `GET /admin/families/{id}/routing` 查看该家庭实际路由结果（`routed_by: tag:xxx|active|env`）。
### DELETE /admin/llm-groups/{id} — 删除（激活中的删除后回退环境变量配置）

### GET /admin/users — CMS 账号列表
仅 super；返回账号名、角色和备注，不返回密码哈希。

### GET /admin/assessment-audits — 评估审计索引
仅 super/admin；返回评估类型、评估 ID、操作者、动作和时间，不返回评估正文或孩子消息。

**运行时优先级**：`llm_groups.is_active` 分组 > 环境变量（`LLM_PROVIDER` 等）。分组内 api_key 为空时沿用环境变量 Key。


---

## 订阅 `/parent/subscription`（P0 商业闭环）

国内注册按 CMS 配置开免费试用（默认 30 天），Google 登录创建的家庭（App／国际 Web）固定注册试用 3 天，已有到期时间不因切换渠道重新发放；到期后 `post_trial_daily_free_count` 是每位老师**每天回复每个学生**的次数上限（≤0 不免费）。只统计已生成并保存的老师回复；未收到回复的提问和围栏拒绝话术不占次数。同家庭的学生各有额度。未开放免费次数的老师返回 **402**，该学生在该老师的次数耗尽返回 **429**。

### GET /parent/subscription — 订阅状态
```json
{"plan":"free_trial|monthly","active":true,"expires_at":"…","days_left":29,
 "price_cny":66.0,"provider":"mock","paid_amount":0.0,
 "next_billing_at":null,"billing_period_ends_at":null,"trial_extension_seconds":0,
 "base_monthly_price_cents":6600,"additional_seat_price_cents":3300}
```

### POST /parent/subscription/pay — 续费（骨架期 mock）

仅开发/测试环境支持模拟支付。生产环境在真实支付通道接入前返回 `503`，不生成订单、不变更订阅；`POST /parent/subscription/seats` 购买孩子名额同样返回 `503`。真实支付接入后应由经过验签的支付回调确认订单并发放权益。
按当前名额档位购买一个自然月；有效付费订阅重复购买同档位返回 `409`，不累加时长。试用期内可开通，立即付款生效，剩余试用时长只保留一次：新月周期结束时间加上支付时剩余试用时长，按实际秒数计算，不向下取整为天；原有更晚的付费权益继续保留。正式微信购买走 `/parent/payments/orders`，核验支付后生效。

Apple 自动续订仍按权威首次购买时间一次性保留剩余注册试用权益，不推迟平台扣款。Google Play 符合资格的订阅提供原生 30 天免费试用，不补赠注册试用余额，历史已授予的 Google 赠送时长保留。海外 Web 使用 Waffo 原生免费试用，同样不补赠注册试用余额；接口、回调与 USD 商品规则见 [Waffo 订阅](waffo-billing.md)。

订阅状态的 `expires_at` 为权益到期；`billing_period_ends_at` 为平台原周期结束；`next_billing_at` 为平台确认的下次扣款日（非自动扣款或未知时为 `null`）；`trial_extension_seconds` 为该来源保留的试用时长。客户端须分别展示权益到期和下次扣款，说明赠送时长不推迟平台扣款，取消自动续订后仍可使用。未知扣款日不得用权益到期日代替。

### GET /parent/billing/catalog — 统一月度档位定价

参数 `channel=wechat|appstore|googleplay`，`seat_count` 为目标名额（1-1000）。各渠道返回相同的 `currency=CNY`、`billing_period=month`、`pricing_version` 和 `items`，每项含 `product_code`、`seat_count`、`amount_cents`、`amount`。默认价格为 ¥66 + (名额数 - 1) × ¥33/月；10 名额固定 ¥300/月，100 名额固定 ¥3000/月，优先于默认公式，不随 CMS 基础价变化。目录返回所选档位以及 10、100 两个套餐，去重后按名额排序。该接口提供统一目标月价，商店 product ID 及实际售价需在商店控制台配置、由 SDK 查询。

`kind=seat_add` 可传 `target_seat_count`（1-1000，必须大于当前总名额），表示购买升级后的总名额，而非增加的数量；此时 `count` 只能为默认值 1。重试必须保留同一目标档位，`prepare` 自动恢复已保存的目标。

新订单价格快照标记 `monthly_tier_v1`；订单响应新增 `billing_rule`、`target_seat_count`、`product_code`、`billing_period`、`currency`。订阅状态新增 `can_purchase_subscription`、`has_pending_payment`、`product_code`、`billing_period`、`currency`。

2026-10-26 起新订单额外保存并返回 `preserve_remaining_trial=true`，用于兑现上述剩余试用规则；没有该标记的历史待支付订单按原规则履约。

## 通知 `/parent/notifications`（P0 安全闭环）

| type | 触发 | 说明 |
|------|------|------|
| `security` | 敏感内容拦截（sensitive） | **安全告警**，标红展示；建议家长关注沟通 |
| `fence` | 非学习拦截/引导改写 | 改写类同类型同日去重（防骚扰） |
| `quota` | 每日消息上限触顶 | 同日去重 |
| `system` | 注册欢迎等 | — |

- `GET /parent/notifications?unread_only=&page=&size=` → `{unread, total, items:[{id,type,title,body,conversation_id,is_read,created_at}]}`
- `POST /parent/notifications/read-all` → 全部已读
- 推送通道（App 离线推送/微信服务号）为外部依赖，当前为 App 内通知中心 + 未读角标。


---

## 学段与收藏（P2：分龄差异化 + 学习沉淀）

### PUT /parent/students/{id}/grade-band — 设置孩子学段（家长）
`{"grade_band": "8-12|12-16|16-18"}` → 影响分龄内容、系统提示讲解风格与围栏分龄预期。非法值 422。

### 学生端收藏（student）
- `POST /chat/favorites` `{message_id}` — 收藏（快照内容，幂等，仅限本人会话消息）；
- `GET /chat/favorites` — 我的收藏（倒序，≤200）；
- `DELETE /chat/favorites/{id}` — 取消收藏；
- 家长可见：`GET /parent/students/{id}/favorites`（了解孩子兴趣点，只读）。


---

## 家庭扩展、成绩与评估 API

完整业务规则见 [feature-spec-family-growth-and-learning.md](feature-spec-family-growth-and-learning.md)。以下端点已纳入当前 API。

### 家庭与设备

- `GET /parent/students`：孩子列表、名额占用、当前设备摘要。
- `POST /parent/students`：创建孩子；无可用名额时返回 `409 seat_required`。
- `POST /parent/students/{id}/rebind-code`：生成指定孩子的重新绑定二维码，旧码失效。
- `POST /bind/code`：`purpose=new_student|rebind`、可选 `target_student_id`；一次性、10 分钟有效。
- `POST /auth/student/login`：使用持久化 `installation_id`；新设备绑定会吊销同一孩子的旧设备。

### 老师角色

- `GET /chat/teachers`：返回当前家庭可选老师的 `teacher_id`、`name`、`avatar_url`、`sort_order`、`access`；`access` 为 `available|subscription_required|daily_free_exhausted`，不返回 provider、模型或 Key。
- `POST /chat`、`POST /chat/stream`：新会话可传 `teacher_id`；已有会话固定原老师。
- `GET /chat/sessions`：返回 `teacher_id`、`teacher_name`、`teacher_avatar_url` 快照。
- `PATCH /admin/llm-groups/{id}/teacher-profile`：super/admin 按权限修改老师姓名、头像、启用状态、排序和 `post_trial_daily_free_count`；修改只影响新会话，写入 AdminLog。
- 家长会话列表、消息详情、导出和评估证据返回同一老师快照，保证历史同步。

### 订阅与 CMS

- `GET /parent/subscription`：返回 `seat_count`、`used_seats`、基础价、增量价、免费期和 `free_teacher_count`；各老师的免费次数由 LLM 分组决定。
- `POST /parent/subscription/seats`：仅开发/测试环境：全额购买升级后档位的月订阅并立即增加孩子名额，必须携带幂等键；例如 1 名额升级至 2 名额收费 ¥99，不按天补差，也不抵扣已付费用。新周期按一个自然月计算，保留既有更晚到期时间但不相加。正式微信购买使用 `kind=seat_add` 的支付订单。
- `GET/POST /admin/pricing-config`：super 读取/修改基础价、增量价、国内注册试用天数（Google 注册固定 3 天）；旧的到期免费次数字段保留兼容，实际额度在 LLM 分组中配置。
- `POST /admin/users`、`PATCH /admin/users/{id}`：super 创建和调整 `super/admin/support` 账号。

### 成绩与趋势

- `GET/POST/PATCH/DELETE /chat/grades[/{grade_id}]`：学生只可访问本人；删除为逻辑删除，`GET /chat/grades?include_deleted=true` 可查看并恢复。
- `GET/POST/PATCH/DELETE /parent/students/{id}/grades[/{grade_id}]`：家长只可访问本家庭孩子；编辑、删除和恢复均产生新版本。
- `GET /chat/grades/{grade_id}/history`、`GET /parent/students/{id}/grades/{grade_id}/history`：返回版本、操作者、时间和修改原因。
- `GET /chat/grade-trend?subject=&from=&to=`、`GET /parent/students/{id}/grade-trend?subject=&from=&to=`：按百分比返回趋势点、差值、平均值和方向。

### 评估

- `POST/GET /chat/academic-assessments`、`POST/GET /parent/students/{id}/academic-assessments`：生成或读取带证据、输入时间范围、数据版本、模型版本和免责声明的学业评估；生成按家庭、评估类型计每日限额。
- `POST/GET /parent/students/{id}/wellbeing-assessments`：家长专属的“身心状态关注提示”；不输出诊断结论。
- `POST /parent/wellbeing-assessments/{id}/ack`：记录家长已关注/无需跟进。查看、生成、导出均写审计日志。

## 日期与评估口径（2026-10-03）

- 业务日期使用 `TZ_OFFSET_HOURS`（默认 8），与服务器系统时区无关。评估 `from/to` 为本地日期，包含起止日；数据库检索换算为 UTC 的左闭右开区间。默认结束日期为本地今天。
- 今日用量、摘要与心跳按同一本地日界，周统计从本地周一开始。评估每种类型按家庭每天最多生成 10 次，本地午夜重置，命中缓存不占生成次数。
- 新生成学业与身心评估标记 `model=rules-v2`，缓存版本包含规则修订和时区；历史快照保留原版本。成绩按考试日期落在所选范围内才参与学业判断。
- 身心提示先区分一般教育/翻译/文学讨论、否定表达和个人求助；混合内容保留个人风险线索，仅命中的消息作为证据。规则仍可能误判，须结合沟通核实，不是医疗诊断。


## 商店订阅接口

家长端按渠道调用 `/parent/billing/catalog`（wechat/appstore/googleplay）；商店商品由 STORE_PRODUCTS_JSON 明确注册，业务月价与微信一致。

- `GET /parent/billing/account`：稳定家庭账号 token。
- `POST /parent/billing/purchase`：channel、product_code，返回商品 ID、账号 token；Google 升级包含原订阅 token；目录和购买准备均返回 `trial_eligible`，仅表示家庭尚无 Google 订阅历史，还须满足 Google 返回的优惠资格。试用购买须显式传所选优惠的 `offerToken`，资格失效不得静默按正价扣款。
- `POST /parent/billing/verify`：channel、reference（Apple 交易号 / Google purchase token），权威验单后返回家庭订阅状态。
- `POST /payments/appstore/notify`：验签的 Apple V2 通知。
- `POST /payments/googleplay/notify`：经 Google OIDC 认证的 Pub/Sub RTDN。

新订阅必须先登录家庭并绑定购买；恢复交易不能迁给其他家庭。商店到期时间、退款与宽限期由商店决定；订阅状态增加 auto_renew 字段。客户端 SDK 回调不能发放权益。服务端来源与交易记录独立存储，不与国内累计收款混算。配置、即时升级与错误恢复详见 [渠道订阅接入](../../credentials/store-subscriptions.md)。

## 聊天语种

`POST /chat` 与 `POST /chat/stream` 请求体支持 `locale=zh-Hans|zh-Hant|en|ja|ko|de|es`；默认 `zh-Hans` 兼容旧客户端，地区标签如 `zh-CN`、`zh-TW`、`en-US` 会归一。未支持的语种返回 `422`。服务端按该语种设置老师回复的系统指令，输入拒绝及输出安全复核替代话术也使用同一语种。历史内容与教学引用保持原文，切换语种影响后续请求。

客户端同时发送 `Accept-Language`，目前老师回复以请求体 `locale` 为准。界面文案、通知和错误显示的本地化由客户端离线词典负责，响应中的内部状态枚举保持不变。详见 [多语言说明](localization.md)。

---

## 对外运维汇报 `/ops`（只读机器鉴权）

面向定时汇报 Agent 的只读聚合接口，使用独立环境变量 `OPS_REPORT_TOKEN` 鉴权（`Authorization: Bearer <token>`）；未配置时返回 `404`。可叠加 `OPS_ALLOWED_IPS`（逗号分隔 IP/CIDR）限制来源，并接入 `/ops/` 每 IP 每分钟 30 次限流。响应头固定 `Cache-Control: no-store`。

**隐私边界**：仅返回脱敏聚合统计、分布、耗时分位数、健康状态和告警列表；绝不返回聊天正文、手机号、邮箱、昵称、设备 ID、日志原文或 API Key。

### GET /ops/check — 每小时高频巡检
查询参数：`hours`（`1..24`，默认 `1`）。
返回：`meta`、`status`（`ok|warning|critical`）、`alerts`、`service_health`（API/DB/后台任务）、`host`（宿主机快照或进程降级）、`http_traffic`（标准化路由模板聚合）、`key_metrics`（正式口径增长/活跃/消息失败率/支付健康/图片队列/安全与待办）、`excluded_accounts`（单独列出审核、停用、测试支付家庭）。

### GET /ops/report — 全量日报
查询参数：`date`（可选 `YYYY-MM-DD`，按 `TZ_OFFSET_HOURS` 换算自然日）、`hours`（未传 `date` 时生效，`1..168`，默认 `24`）、`include_performance`（默认 `true`）、`include_funnels`（默认 `true`）、`funnel_days`（`1..31`，默认 `7`）。
返回：包含 `/ops/check` 全部健康/宿主机/HTTP/告警字段，并扩展 `scale_totals`、`growth_and_activity`（含上一同等周期环比）、`subscriptions_and_billing`（按渠道和币种分列）、`llm_and_cost`（全 SQL 聚合）、`safety_and_governance`、`image_pipeline`、`performance_summary`（可选）、`funnels_summary`（可选）及完整 `excluded_accounts`。
