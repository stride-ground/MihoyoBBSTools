# 安全说明

## 项目处理的敏感资产

- 米游社 Cookie / CookieToken / LToken；
- SToken、stuid、mid；
- HoYoLAB Cookie；
- 云游戏 `x-rpc-combo_token`；
- SMTP 用户名、密码或授权码；
- `MHY_SECRET_KEY` / `MHY_SECRET_KEY_RING`；
- 用户邮箱、UID、签到状态和审计日志。

这些凭据本质上等价于账号会话或邮件发送能力，必须按秘密信息处理。

## 加密存储政策

- 数据库中不得保存明文 Cookie、SToken、云游戏 Token 或 SMTP 密码。
- 秘密字段使用 `enc:v1:` + Fernet 认证加密。
- 主密钥通过 `MHY_SECRET_KEY` 或 `MHY_SECRET_KEY_RING` 环境变量提供。
- 只有签到执行、凭据校验或发送邮件前才在内存中短时解密。
- 数据库和密钥必须分开备份、分开授权；同时拥有二者等价于拥有全部账号会话。

## 禁止事项

- 不得把 `.env`、真实 Cookie、SToken、Token、SMTP 密码、数据库文件提交进仓库。
- 不得在日志、异常、邮件、API 响应、截图或 issue/PR 中输出秘密值。
- 不得把 token 拼进 Git remote URL。
- 不得默认反向代理米哈游密码登录主流程。

## legacy 执行上下文边界

社区版 Web 签到不再把解密后的配置写入短期临时 `config.yaml`：

- 父进程把单账号执行上下文作为 JSON 通过子进程 stdin 传入；
- 子进程禁止 legacy `save_config` 落盘；
- 被 legacy 刷新的凭据状态使用每次执行生成的一次性 Fernet key 加密后返回；
- 父进程解密后立即筛选字段并重新以 `enc:v1:` 入库。

legacy runtime 内部仍使用全局 `config.config`，因此签到仍必须串行；但执行期明文 YAML 落盘风险已经移除。legacy YAML 转换工具只在导入时读取源文件，秘密字段加密入库，任务配置采用允许列表复制，未知字段不进入非密文存储。

## legacy YAML 导入边界

- CLI 与 Web UI 批量导入都必须在内存中解析 YAML；服务端不得写临时明文 YAML。
- Web UI 每次最多提交 50 个文件，单个文件按 UTF-8 字节最多 256 KiB；服务端按顺序逐项转换，单项失败不阻止后续项。
- 导入 API、页面提示和审计日志只允许包含文件名、展示名、账号 ID、动作和警告等元数据，不得包含 YAML 原文或秘密值。
- YAML 解析失败必须返回通用错误，不得回显解析器携带的 YAML 片段。
- FastAPI 请求校验错误响应必须移除原始 `input` 值，避免非法请求中的 Cookie/SToken/Token 被反射回客户端。
- 覆盖同名账号必须由用户显式确认；该操作是替换语义，legacy 文件中缺失或清空的凭据字段会清除旧值。

## 部署建议

- 生产环境必须配置 `MHY_SECRET_KEY` 和强初始管理员密码。
- 使用 HTTPS 反向代理暴露 Web 服务。
- 仅向熟人社群开放，必要时增加 IP allowlist/VPN/反向代理认证。
- 定期更换管理员/用户密码和 SMTP 授权码。
- 服务器磁盘、数据库备份和密钥备份都应限制访问。

## 泄漏响应

如果怀疑 Cookie/SToken/Token 或密钥泄露：

1. 立即停止服务或禁用受影响账号。
2. 让用户在米哈游/HoYoLAB 侧重新登录或重置会话。
3. 轮换 `MHY_SECRET_KEY`；旧密文需要重新录入或执行有计划的密钥轮换迁移。
4. 更换 SMTP 授权码和后台登录密码。
5. 检查审计日志、运行记录、服务器访问日志和仓库历史。
