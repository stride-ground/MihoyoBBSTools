# 测试计划

## 测试原则

- 安全关键行为必须有自动化测试：加密落库、API 不回显秘密、SMTP 密码加密、CSRF、通知路由。
- 不使用真实米哈游账号做默认测试；真实扫码/签到验证只能作为人工 smoke test。
- 失败通知测试通过 monkeypatch 替换 SMTP 发送，不连接真实邮件服务器。

## 当前自动化测试覆盖

1. `tests/test_security.py`
   - Fernet 加密信封；
   - 错误 key 解密失败；
   - key ring 解密旧 key；
   - 输出脱敏。
2. `tests/test_web_api.py`
   - 未登录不可访问账号 API；
   - CSRF 缺失不可写；
   - 账号凭据加密落库；
   - API 不回显秘密；
   - SMTP 密码加密落库；
   - 凭据 shape validation。
3. `tests/test_runner_config.py` / `tests/test_legacy_context.py`
   - Web 账号凭据能正确映射到 legacy execution context；
   - runner 通过 stdin 传显式上下文，不设置 legacy YAML 路径；
   - 子进程不需要也不创建配置文件；
   - 刷新的凭据状态经一次性密钥加密返回后再加密入库。
4. `tests/test_notifications.py`
   - 用户失败邮件路由；
   - 管理员同步通知开关；
   - 邮件内容不含秘密。
5. `tests/test_qr_login.py`
   - QR 创建/确认状态解析；
   - SToken V2 exchange 补齐 LToken/CookieToken；
   - 确认后自动建号且不 echo secret；
   - App-BBS 通道使用 BBS 产品身份但仍走 app endpoint。
6. 并发/事务回归
   - 手动触发签到不会因为请求连接与 runner 连接嵌套初始化 SQLite 而死锁；
   - legacy `clear_stoken()` 产生的空 stuid/mid 不会回写覆盖 Web 凭据。
7. 编辑防误改
   - 编辑 UI 包含“确认更改凭据”和扫码通道消歧说明；
   - 前端脚本包含编辑前确认弹窗；
   - PATCH 携带 `credentials` 但未显式确认时返回 400，已有密文不变；
   - 显式确认后凭据修改仍加密保存且不回显秘密。
8. 添加方式与任务层级
   - 扫码授权与手动凭据在添加账号中平级展示；
   - 扫码确认可使用会话中保存的展示名自动建号；
   - 国服/国际服游戏、云游戏和网页活动的层级说明在 UI 中存在。
9. 阶段 3 通知与审计
   - failure/captcha/credential_expired/success 邮件路由、限流和 rate_limited 持久化；
   - 用户邮件简版不包含模块名、内部错误或事件类型英文，管理员邮件保留脱敏内部上下文；
   - 管理员每日摘要生成和每日限流；
   - 审计 API 管理员可见、普通用户 403；
   - 手动创建和扫码自动创建账号都写 account.create 审计；
   - 审计 target_label 使用账号展示名；
   - 展示名重复时手动创建、编辑和扫码创建均返回 409。
10. 阶段 4 自动调度与邮件静音窗口
   - 分钟格分配唯一、确定且非账号顺序；
   - 第一波 04:30-06:00 本地窗口内持久化规划且不重复规划；
   - 到点任务以 `schedule`/`retry` trigger 进入串行 runner；
   - 网络/未知 failure 与 partial 自动安排一次 06:30-08:30 重试；
   - credential_expired 与 captcha 不重试并直接排队最终通知；
   - 重试成功不发送第一波失败通知，重试失败才排队用户通知；
   - 签到事件邮件最早 08:45 后投递，最多每分钟一封；
   - 管理员每日摘要只在邮件窗口后排队一次；
   - 调度状态 API 仅管理员可见。
11. 阶段 5 显式执行上下文与 legacy 配置转换
   - 显式 runtime config 不读取 YAML，并保持 legacy 的 Cookie 尾部空格清理语义；
   - `StokenError`/`CookieError` 破坏性占位符不覆盖 Web 凭据；
   - legacy 判定失效的云游戏 Token 可以回写删除；
   - version 13-16 legacy 配置可转换；
   - Cookie/SToken/云游戏 Token 加密入库，非密文 task_config 不包含秘密字段或未知自定义字段；
   - 同名导入默认拒绝，显式 update 后缺失凭据不会保留陈旧秘密；
   - CLI dry-run 不写数据库、不需要密钥，真实导入输出不打印秘密。
12. Web UI legacy YAML 批量导入
   - 签到管理页包含 YAML 转换导入入口、批量文件选择、覆盖确认和逐项结果区域；
   - 批量 API 需要登录和 CSRF，限制每批 50 个文件、单个文件 256 KiB UTF-8；
   - 服务端按提交顺序逐项处理，前项创建会影响后项同名判断，单项失败不阻止后续项；
   - created/updated/failed 逐项返回，默认拒绝同名覆盖，显式 update 后替换凭据；
   - API 响应和审计日志不包含 YAML 原文、Cookie、SToken 或 Token；
   - YAML 解析错误不回显原文片段，FastAPI 422 校验错误不反射原始 input。

## 需要人工/真实环境验证的场景

- 米游社 App 扫码登录闭环：2026-12-05 已用真实 App 验证，App-BBS 通道成功。
- SToken 换 LToken/CookieToken 的真实接口行为：2026-12-05 已验证成功。
- 真实账号签到：2026-12-05 已验证完整手动签到 `success`；验证码触发和凭据刷新回写仍未覆盖。
- 真实 SMTP 服务发送邮件。
- HTTPS 反向代理部署后的 session cookie 行为。

## 验收证据

本地验证结果写入 [PROJECT_STATUS](PROJECT_STATUS.md)，并注明命令、时间和限制。CI 结果以 GitHub Actions 页面为准，不把“当前 CI 状态”写成仓库内静态事实。
