# 架构说明

## 当前形态

仓库同时包含两层：

1. **legacy 签到 runtime**：上游遗留的扁平 Python 模块，例如 `main.py`、`gamecheckin.py`、`mihoyobbs.py`、`cloudgames.py`。
2. **社区版 Web 服务**：`mhy_web/` 包，提供管理员/用户两层登录、账号管理、加密凭据、管理员专用通知配置、串行执行适配和简单 Web UI。

## 模块边界

```text
mhy_web/
  main.py          FastAPI app factory、路由、依赖组装
  settings.py      环境变量配置
  security.py      Fernet 加密、解密、脱敏
  db.py            SQLite schema 与连接
  repository.py    账号、通知设置、运行记录持久化
  auth.py          session、角色检查和 CSRF
  users.py         Web 登录用户、密码哈希和 admin/user 角色
  notifier.py      SMTP 邮件发送、通知路由、持久化邮件队列与静音窗口
  runner.py        legacy runtime 串行执行适配
  scheduler.py     每日自动签到调度、一次重试编排和邮件节拍投递
  legacy_entry.py  子进程入口，用显式上下文执行 legacy 并返回结构化结果
  legacy_import.py legacy YAML 配置到加密 SQLite 账号模型的转换与导入
  static/          无构建步骤的原生 HTML/CSS/JS 管理台
```

## 数据流

### 凭据写入

```text
UI/API plaintext input
  -> 编辑已有账号时必须显式确认 credentials_confirmed
  -> repository 立即调用 SecretBox.encrypt_secret
  -> SQLite 只保存 enc:v1:<fernet-token>
  -> API response 只返回 has_* 状态，不回显秘密值
```

编辑语义：添加账号时凭据可编辑；编辑已有账号时 UI 默认锁定凭据字段。未勾选“确认更改凭据”时前端不提交 `credentials`；即使绕过前端，PATCH API 也会拒绝未带 `credentials_confirmed: true` 的凭据修改。勾选后仍保持“留空字段不修改”的语义。

### 签到执行

```text
手动触发 API 或自动调度入队
  -> RunnerManager 单 worker 串行执行
  -> 读取账号并解密到内存
  -> 组装单个账号的显式 legacy execution context
  -> 通过子进程 stdin 传入 JSON 上下文；不写临时 config.yaml
  -> 子进程用该上下文初始化 legacy runtime，并禁止 legacy save_config 落盘
  -> 子进程把结构化结果和一次性密钥加密的账号凭据状态返回 stdout
  -> 父进程解密状态、筛选可回写字段并重新以 enc:v1: 保存
  -> 写 run_records / accounts.last_status
  -> 手动运行时按事件类型把用户简版邮件和管理员详版邮件写入持久化通知队列
```

自动调度数据流：

```text
SigninScheduler 后台线程
  -> 每日 04:30-06:00（半开区间）为启用账号规划 90 个分钟格
  -> 分钟格顺序按日期/波次/账号 ID 确定性伪随机分配，秒级微扰为 20-39 秒
  -> 到点后以 trigger_type=schedule 进入 RunnerManager 串行队列
  -> credential_expired/captcha 直接标记最终失败；failure/partial 视为可重试
  -> 可重试失败在 06:30-08:30（半开区间）分配一个重试分钟格
  -> 重试成功则取消失败后果；重试失败或明确账号问题才生成通知
  -> 通知写入 notification_events 的 queued 行，最早 08:45 后每分钟最多投递一封
```

调度器仍然只调用 RunnerManager，不绕过 legacy runtime 串行约束。手动运行产生的事件邮件同样进入 08:45 静音窗口队列；管理员显式发送的 SMTP 测试邮件仍立即发送。

### legacy 配置转换

```text
legacy config.yaml
  -> scripts/import_legacy_config.py、Web UI 批量导入或 mhy_web.legacy_import
  -> safe_load 并升级 version 13-16 的配置形状
  -> Cookie/SToken/云游戏 Token 进入 CredentialsIn
  -> 任务开关使用允许列表复制到非密文 task_config，未知字段和秘密字段不复制
  -> create/update 时统一经 SecretBox 加密入库
  -> CLI/Web 响应只输出账号 ID、展示名、动作、字段存在性和警告，不输出秘密值
```

legacy runtime 内部仍使用全局 `config.config`；当前完成的是进程边界显式上下文和明文临时 YAML 消除，不代表 legacy 内部已经并发安全。

## 审计与归属

- 登录、账号查询和账号增删改会写入 `audit_logs`；管理页默认突出增删改，查询/登录折叠展示。
- 账号记录 `created_by`；这只是归属提示和审计上下文，不是权限边界。
- 审计对象优先保存并展示账号显示名称，避免管理员只看见无意义的数据库 id。
- 展示名唯一性由服务端在手动创建、编辑和扫码授权创建时统一校验。

## 安全边界

- `MHY_SECRET_KEY` / `MHY_SECRET_KEY_RING` 是解密不可缺少数的秘密，只能存在于环境变量或部署 secret 系统。
- 数据库泄露时不应直接泄露明文会话凭据。
- 同时拥有数据库和密钥等价于拥有全部账号会话，因此二者必须分开备份和授权。
- SMTP 密码使用同一加密机制；优先推荐环境变量。
- 邮件和运行记录只保存脱敏错误摘要，不保存完整 Cookie/Token。
- FastAPI 请求校验错误会移除 Pydantic error 中的原始 `input` 值，避免非法请求把秘密内容反射回 API 响应。
- Web UI 批量 YAML 导入只在请求内存中解析文件，不写服务端明文临时文件；批量 API 按提交顺序逐项处理，单项失败不阻止后续项。

## 并发约束

legacy runtime 内部仍依赖全局 `config.config`。虽然进程边界已经改为显式上下文，在 legacy 内部彻底去全局化之前：

- 只允许一个签到 worker；
- 不允许并发执行多个账号；
- Web API 可以并发接收请求，但实际签到进入串行队列；
- 自动调度器只负责到点入队、重试编排和邮件节拍，不并行执行签到。

## 技术选择

- FastAPI：轻量 API 与服务端静态 UI。
- SQLite + 标准库 `sqlite3`：第一阶段足够小，避免过早引入 ORM 复杂度。
- 原生 HTML/CSS/JS：熟人小团队场景下避免前端构建链。
- cryptography Fernet：提供认证加密和 key ring 轮换基础。

这些选择不是永久约束；如果账号模型、查询和迁移变复杂，可以在后续决策中切换到 SQLAlchemy/SQLModel。
