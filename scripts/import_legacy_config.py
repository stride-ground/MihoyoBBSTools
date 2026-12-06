#!/usr/bin/env python3
"""Import one legacy config.yaml into the encrypted community SQLite store."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

from mhy_web.db import connect, init_db
from mhy_web.legacy_import import convert_legacy_config, import_legacy_account, load_legacy_config_file
from mhy_web.security import SecretBox

load_dotenv()


def _split_key_ring(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def secret_box_from_environment() -> SecretBox:
    keys: list[str] = []
    primary = (os.getenv("MHY_SECRET_KEY") or "").strip()
    if primary:
        keys.append(primary)
    for key in _split_key_ring(os.getenv("MHY_SECRET_KEY_RING")):
        if key not in keys:
            keys.append(key)
    if not keys:
        raise RuntimeError("未配置 MHY_SECRET_KEY 或 MHY_SECRET_KEY_RING，无法加密导入凭据")
    return SecretBox.from_keys(keys)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="把 legacy config.yaml 转换并导入社区版加密 SQLite 配置")
    parser.add_argument("config", type=Path, help="legacy config.yaml 路径")
    parser.add_argument("--name", required=True, help="新账号展示名；同名账号默认拒绝覆盖")
    parser.add_argument("--database", type=Path, default=Path(os.getenv("MHY_DATABASE_PATH", "./data/mhy.db")), help="社区版 SQLite 数据库路径")
    parser.add_argument("--update-existing", action="store_true", help="显式允许覆盖同名账号的凭据、设备和任务配置")
    parser.add_argument("--dry-run", action="store_true", help="只解析和检查，不写入数据库")
    parser.add_argument("--created-by", default="legacy-import", help="创建者审计标记，默认 legacy-import")
    return parser


def _credential_presence(conversion) -> list[str]:
    credentials = conversion.payload.credentials
    fields = [
        ("国服Cookie", credentials.cn_cookie),
        ("SToken", credentials.stoken),
        ("国际服Cookie", credentials.os_cookie),
        ("云原神国服Token", credentials.cloud_genshin_cn_token),
        ("云绝区零Token", credentials.cloud_zzz_cn_token),
        ("云原神国际服Token", credentials.cloud_genshin_os_token),
    ]
    return [f"{name}:{'有' if value else '无'}" for name, value in fields]


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        data = load_legacy_config_file(args.config)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"错误: legacy 配置读取失败（{exc.__class__.__name__}）", file=sys.stderr)
        return 2

    try:
        conversion = convert_legacy_config(data, args.name)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    payload = conversion.payload
    if args.dry_run:
        print("干跑完成：未写入数据库")
        print(f"展示名: {payload.display_name}")
        print(f"启用: {'是' if payload.enabled else '否'}")
        print("凭据字段: " + "；".join(_credential_presence(conversion)))
    else:
        try:
            box = secret_box_from_environment()
        except Exception as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2
        conn = connect(args.database)
        try:
            init_db(conn)
            try:
                result = import_legacy_account(
                    conn,
                    box,
                    conversion,
                    update_existing=args.update_existing,
                    created_by=args.created_by,
                )
            except ValueError as exc:
                print(f"错误: {exc}", file=sys.stderr)
                return 2
            conn.commit()
        finally:
            conn.close()
        verb = "创建" if result.action == "created" else "更新"
        print(f"已{verb}账号 #{result.account_id}：{payload.display_name}")

    for warning in conversion.warnings:
        print(f"警告: {warning}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
