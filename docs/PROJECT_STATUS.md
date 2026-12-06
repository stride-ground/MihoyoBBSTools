# 项目状态

## 当前阶段

- 阶段：阶段 1 MVP、阶段 2 扫码登录核心闭环、阶段 3 邮件通知/行为审计/账号归属提示均已合入主干；阶段 4 自动调度、阶段 5 显式执行上下文/legacy 配置转换，以及阶段 5 补充的 Web UI 批量 YAML 导入已通过 PR #17 合入远端 `master`；真实每日调度窗口仍需观察。
- 当前工作分支：`docs/stage4-5-status`，用于记录阶段 4/5 远端合入状态；本地 `master` 已与 `origin/master` 同步到 PR #17 merge commit `ad5e7f5`。
- 主干分支：`master`。
- 本文件只记录仓库/人工控制状态和带时间戳的历史验证观察；CI、远端分支保护、open PR 等外部可变事实需要现场查询。

## 已批准范围

- 按 [RESEARCH](RESEARCH.md) 开始项目。
- 第一阶段优先 Web 管理台、手动凭据、加密存储、账号展示名、任务勾选、邮件通知基础。
- Git 身份使用 `desktop <yjpcrseukw@outlook.com>`。
- 本项目允许保留 AI 署名。
- Git push/pull 使用 `github-yjp` SSH alias。
- 用户已批准阶段 4 自动调度：第一波 04:30-06:00，按分钟格错开并加微扰；网络/临时失败 06:30-08:30 重试一次；明确账号问题不重试；邮件最早 08:45 后每分钟最多一封。
- 用户已批准阶段 5 上下文重构和 legacy 配置转换工具，并已授权统一冒烟测试。
- 用户已批准在 Web UI 增加 YAML 转换按钮，支持批量导入并由服务端逐个处理；用户还授权使用桌面测试目录中的真实 YAML 做隔离转换冒烟，并授权 push/CI/远端 merge 后同步本地。

## 已完成（master）

- 安装并链接 `ai-project-discovery`、`agents-md-authoring`、`author-drift-guard`、`ai-signature-guard` 到多个 agent 技能目录。
- fork 已通过 SSH clone，本地仓库身份已配置。
- 新增 `mhy_web/` FastAPI MVP：
  - 管理员/用户两层登录 session；
  - CSRF 写保护；
  - 账号 CRUD；
  - 凭据加密落库；
  - 任务勾选配置；
  - 独立 `/admin` 管理员页中的 SMTP/管理员通知设置；
  - SMTP 测试邮件接口；
  - 串行 legacy 签到执行适配；
  - 原生 HTML/CSS/JS 管理界面。
- 新增 pytest 覆盖加密、API、凭据映射、通知路由、QR 登录、V2 exchange、SQLite 并发回归和 legacy 凭据回写保护。
- 新增治理与安全文档骨架。
- 本分支新增自动调度：
  - `SigninScheduler` 随 FastAPI lifespan 启动，持久化 `schedule_jobs`；
  - 第一波 04:30-06:00（半开区间）90 个分钟格，按日期/账号确定性伪随机分配，秒级微扰 20-39 秒；
  - `credential_expired`/`captcha` 不重试，`failure`/`partial` 在 06:30-08:30（半开区间）安排一次重试；
  - 重试成功不产生第一波失败邮件，重试失败或明确账号问题才生成通知；
  - `notification_events` 扩展为持久化邮件队列，08:45 后每分钟最多一封；
  - 管理员 `/admin` 页面和 `/api/admin/scheduler` 可查看调度状态。
- 本分支新增显式执行上下文与 legacy 配置转换：
  - Web 签到子进程通过 stdin 接收单账号 JSON execution context，不再写临时明文 `config.yaml`；
  - legacy runtime 在子进程内禁止 `save_config` 落盘，账号凭据刷新状态用一次性 Fernet key 加密返回后再加密入库；
  - `StokenError`/`CookieError` 破坏性占位符不会覆盖 Web 凭据，失效云游戏 Token 可回写删除；
  - `scripts/import_legacy_config.py` 支持 version 13-16 legacy YAML、dry-run、创建账号和显式 `--update-existing` 替换；
  - 转换后的秘密字段加密入库，非密文任务配置采用允许列表，未知自定义字段不迁移。
- 本分支新增 Web UI legacy YAML 批量导入：
  - 签到管理页提供“YAML 转换导入”卡片，可一次选择多个 `.yaml` / `.yml` 文件；
  - 提交前可逐个编辑展示名，服务端按顺序逐项转换入库，单项失败不阻止后续项；
  - 默认拒绝覆盖同名账号，显式勾选并确认后才允许破坏性替换；
  - YAML 只在请求内存中解析，不写服务端临时明文文件；API/审计不输出 YAML 原文或秘密；
  - FastAPI 422 校验错误现在会移除原始 input，避免非法请求反射秘密值。

## 验证快照（本地历史观察，不代表 CI 当前状态）

时间：2026-12-06 11:52（Asia/Shanghai），本机 Windows 工作区；冒烟服务使用临时隔离 SQLite 数据库和临时密钥，未直接写真实 `data/mhy.db`。

- `uv run pytest`：77 passed。
- `uv run python -m compileall -q mhy_web scripts main.py`：通过。
- `node --check mhy_web/static/app.js`：通过。
- `uv run python scripts/check_secrets.py`：通过。
- `git diff --check`：通过。
- Web UI 批量导入 smoke：管理员登录后可见“YAML 转换导入”；注入 2 个有效 YAML 和 1 个损坏 YAML 后，服务端按顺序处理，2 个创建成功、损坏项只返回通用 YAML 解析失败且后续项继续；同名重复项默认拒绝，显式勾选覆盖并确认后按替换语义更新；失败项保留且展示名仍可编辑。
- 上述浏览器/API/审计/隔离 SQLite 检查：账号凭据字段均为 `enc:v1:`；页面、`/api/accounts`、审计 API/数据库和服务端日志未发现受跟踪的测试秘密明文；未在临时目录或仓库 `config/` 下生成明文 YAML。
- `/admin` 调度状态 smoke：调度器显示运行中、时区 `Asia/Shanghai`；因观察时间不在每日签到窗口内，当日没有调度任务和通知队列条目，该结果不能替代真实每日窗口观察。
- 真实 legacy YAML 转换 smoke：使用用户提供的 4 个 version 13 配置文件在隔离服务中批量转换，4 个账号全部创建成功；均按文件内容正确标记缺少完整 SToken/stuid/mid；响应、账号 API、审计、`task_config_json`、SQLite 原始字节和服务端日志均未发现这 4 个受跟踪真实秘密明文。
- 真实手动签到 smoke：从上述隔离转换结果中选择 1 个真实账号手动运行，最终状态 `success`，耗时约 24.3 秒；运行记录未发现明文秘密或 Fernet 密文，`account_state_enc` 仅保留脱敏占位符；未发生凭据明文变化，因此本次没有验证到真实的凭据刷新回写。
- 冒烟中发现隐藏 file input 在浏览器辅助功能树里额外暴露系统 “Choose Files” 按钮；已为该 input 增加 `aria-hidden="true"` / `tabindex="-1"` 并复验重复入口消失。原生操作系统文件选择器仍未经人工手动操作验证；本次多文件内容是通过浏览器 DOM/API 注入或以 JSON 请求提交。

时间：2026-12-05，本机 Windows 工作区。

- `uv run pytest`：77 passed。
- `uv run python -m compileall -q mhy_web scripts main.py`：通过。
- `node --check mhy_web/static/app.js`：通过。
- `uv run python scripts/check_secrets.py`：通过。
- 阶段 5/批量导入验证：显式上下文子进程自动化测试证明 stdin 上下文可执行且不需要/不创建配置文件；legacy 转换 CLI dry-run 可运行且不写数据库；批量导入 API 自动化覆盖顺序逐项处理、单失败续跑、同名覆盖保护、审计/响应无秘密和 422 input 脱敏。按用户要求，统一浏览器/真实签到冒烟测试暂缓，等待授权。
- 阶段 4 浏览器 smoke：管理员登录后 `/admin` 可见“自动调度状态”，调度器显示运行中、时区 `Asia/Shanghai`、待发邮件计数和今日任务表；测试用临时数据库已删除。
- 浏览器 smoke test：登录页可渲染；管理员登录后能看到“管理员设置”入口，`/` 签到页不显示 SMTP/管理员通知；创建普通用户后，普通用户会被带回签到页且看不到管理员入口。早期 smoke test 用假凭据创建账号成功，列表只显示凭据状态，不显示秘密明文。
- 真实扫码 smoke test：第一次 HYPContainer 通道 confirmed 且能换票，但 BBS 社区签到稳定 `-100`；第二次 App-BBS 通道 confirmed 后，BBS 签到单接口 `retcode=0`，账号 2 完整手动签到运行记录为 `success`。第一次通道创建的重复 smoke 账号已按用户批准从本地开发库删除。
- UI/API 防误改验证：编辑账号需确认；编辑模式凭据默认锁定；PATCH 未带 `credentials_confirmed` 的凭据修改返回 400，显式确认后才允许加密更新。UI 文案 `App（推荐，含 SToken）` 明确对应 `flow=app_bbs`，不是旧 HYPContainer `flow=app`。浏览器 smoke 中还发现静态 JS 缓存会导致旧 UI 继续运行，已为 JS/CSS 增加版本参数。扫码授权已并入添加账号卡片并支持展示名；任务勾选已按国服/国际服/云游戏父子层级和独立网页活动展示。
- 秘密落库检查：真实扫码后的 Cookie/SToken 均以 `enc:v1:` 保存；数据库原始字节和运行记录输出中未发现被跟踪的秘密明文。
- 阶段 3 本地验证：failure/captcha/credential_expired/success/digest 的邮件路由、限流和文案分层由自动化测试覆盖；真实 SMTP 已发送过测试邮件、failure 事件和每日摘要。用户邮件现在只包含账号、用户可理解结果和建议操作；管理员邮件才包含模块和脱敏内部上下文。
- 浏览器 smoke：管理员审计页可见增删改记录，当前账号对象显示为展示名；查询/登录默认折叠；非本人或创建者未知账号编辑需要二次确认，取消不会进入编辑，确认后允许编辑。

远端历史观察（2026-12-06 13:10 Asia/Shanghai，可能随后变化，复检需现场查询）：

- PR #17 已合入远端 `master`，merge commit 为 `ad5e7f5`；PR head 为 `5affc8c`。
- PR #17 合并前 checks 现场观察：`test` 两个触发实例、`Analyze (python)` 和 `CodeQL` 均为 success；mergeable state 为 clean。
- `master` 分支保护 API 现场查询结果：strict required check `test`、enforce admins、禁止 force push、禁止删除分支、要求 PR 但审批人数为 0。
- 远端 merge 后本地已 fetch 并将 `master` 同步到 `origin/master`/`ad5e7f5`；先前误建的本地 merge/status 两个提交已按用户确认用备份分支 `backup/local-master-before-pr17-sync` 保留后纠正。
- master push 后 workflow 现场观察：`test` 与 `Analyze (python)` success；`buildx` failure，错误为 DockerHub 登录缺少 username/password。该 workflow 在 PR #17 合并前的多次 master push 已连续失败，属于既有 DockerHub secrets/发布配置问题，不是本次代码回归证据。

远端历史观察（2026-12-05，可能随后变化，复检需现场查询）：

- PR #1 已合入 `master`；GitHub checks：`test` 两个触发实例均通过，CodeQL/Analyze 通过。
- `master` 分支保护 API 现场查询结果：strict required check `test`、enforce admins、禁止 force push、禁止删除分支、要求 PR 但审批人数为 0。

## 未完成/风险

- legacy runtime 内部仍使用全局 `config.config`，签到串行约束不能解除；本阶段只完成进程边界显式上下文和明文临时 YAML 消除。
- 04:30-06:00 半开窗口最多 90 个账号分钟格；超出容量会显式标记 `slot_exhausted`，不满足更大账号规模。
- 自动调度、新执行上下文和 Web UI 批量导入已完成本地统一冒烟；但真实每日自动调度窗口、真实凭据刷新回写、真实邮件事件投递和原生操作系统文件选择器仍未验证。4 个真实 legacy YAML 均缺少完整 SToken/stuid/mid，真实手动签到只覆盖了其中 1 个账号的国服游戏签到。
- master push 触发的 `buildx` Docker 发布 workflow 仍因 DockerHub secrets/账号配置缺失而失败；这是既有发布配置问题，需要单独决定是配置 secrets、改 workflow 还是停用 DockerHub 发布。
- `docs/GOVERNANCE_COVERAGE.json` 仍是未完成的机器审核骨架，不应解释为治理覆盖已完成。

## 下一步

1. 观察至少一个真实每日调度窗口、一次真实凭据刷新回写和一次真实事件邮件投递。
2. 用户当次明确授权后再决定是否删除 `feature/execution-context`、`feature/auto-scheduler`、`docs/stage4-5-status` 及对应远端分支。
3. 单独评估 buildx/DockerHub 发布配置；不要把既有 secrets 缺失误判成本次业务代码失败。
4. 后续再评估 legacy 内部彻底去全局化、原生文件选择器人工验证和云游戏 Token 辅助；二者都不应默认批准。
