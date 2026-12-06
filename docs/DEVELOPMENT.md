# 开发环境与命令

## 环境要求

- Python `>=3.11`（以 `pyproject.toml` 为准）。
- 推荐使用 `uv` 管理虚拟环境和锁文件。
- 不要把真实 Cookie、SToken、Token、SMTP 密码或 `.env` 提交进仓库。

## 初始化

```bash
uv sync --dev
cp .env.example .env
```

生成加密密钥并写入 `.env`：

```bash
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

`.env` 至少应包含：

```bash
MHY_SECRET_KEY=<生成的 Fernet key>
MHY_ADMIN_USERNAME=admin
MHY_ADMIN_PASSWORD=<初始管理员强密码>
MHY_ENV=development
MHY_DATABASE_PATH=./data/mhy.db
```

自动调度默认使用 `Asia/Shanghai`；如服务器服务其他时区，可设置：

```bash
MHY_SCHEDULE_TIMEZONE=Asia/Shanghai
```

## 启动 Web 服务

```bash
uv run uvicorn --factory mhy_web.main:create_app --host 127.0.0.1 --port 8000 --reload
```

访问：<http://127.0.0.1:8000/>。首次启动会在没有任何管理员时用环境变量创建 bootstrap 管理员；登录后可在 <http://127.0.0.1:8000/admin> 创建普通用户或额外管理员。

生产环境不要使用 `--reload`，并必须通过 HTTPS 反向代理暴露服务。

## 测试与静态检查

```bash
uv run pytest
uv run python -m compileall -q mhy_web scripts main.py
node --check mhy_web/static/app.js
```

当前仓库没有统一的 lint 配置；上游 legacy 代码风格保持最小侵入，新增 `mhy_web/` 代码优先保证类型清晰、无秘密泄漏和测试覆盖。

## legacy CLI 兼容与配置转换

上游 CLI 仍然可以按原 README 使用，但那是兼容路径，不是社区版目标形态。社区版 Web 执行通过 `RunnerManager` 把单账号显式上下文传入 `mhy_web.legacy_entry` 子进程，不再生成短期临时 YAML。

把旧 `config.yaml` 导入社区版加密 SQLite：

```bash
# 只检查转换结果，不写数据库；输出只包含字段有无，不包含秘密值
uv run python scripts/import_legacy_config.py config/config.yaml --name "我的账号" --dry-run

# 实际导入；需要 MHY_SECRET_KEY 或 MHY_SECRET_KEY_RING
uv run python scripts/import_legacy_config.py config/config.yaml --name "我的账号" --database ./data/mhy.db

# 明确允许覆盖同名账号的凭据、设备和任务配置
uv run python scripts/import_legacy_config.py config/config.yaml --name "我的账号" --database ./data/mhy.db --update-existing
```

同名账号默认拒绝覆盖。任务配置只按已知允许列表迁移；`push`、已移除的 competition 和未知自定义字段不会进入社区版非密文配置。

也可以在签到管理页使用“YAML 转换导入”：一次选择一个或多个 `.yaml` / `.yml` 文件，提交前可逐个编辑展示名；服务端按顺序逐项转换入库。每批最多 50 个文件，单个文件最大 256 KiB。默认不覆盖同名账号；勾选“覆盖同名账号”后会在浏览器中再次确认破坏性替换语义。该功能只导入配置，不会自动触发签到。

## 浏览器 smoke test

涉及 UI 时：

1. 启动 Web 服务。
2. 打开 `http://127.0.0.1:8000/`。
3. 使用 `.env` 中的共享账号登录。
4. 创建一个使用假凭据的测试账号。
5. 确认列表展示凭据状态，但页面和网络响应不出现输入的 Cookie/SToken/Token 明文。
6. 在“YAML 转换导入”中选择使用假凭据生成的 `.yaml` 文件，确认可编辑展示名、逐项返回结果，且页面/响应/审计不出现 YAML 原文或秘密值。

## 数据库

默认 SQLite 文件是 `data/mhy.db`，已在 `.gitignore` 中排除。删除数据库不会删除已提交代码，但会导致加密凭据记录丢失；如果没有备份密钥，密文也无法恢复。
