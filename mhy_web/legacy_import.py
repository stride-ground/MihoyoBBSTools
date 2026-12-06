"""Convert legacy YAML account configuration into the encrypted web account model."""

from __future__ import annotations

import sqlite3
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .repository import create_account, display_name_key, update_account
from .schemas import AccountCreateIn, AccountPatchIn, CredentialsIn, default_device_config
from .security import SecretBox

SUPPORTED_CONFIG_VERSION = 16


@dataclass(frozen=True)
class LegacyConfigConversion:
    payload: AccountCreateIn
    warnings: list[str]


@dataclass(frozen=True)
class LegacyImportResult:
    account_id: int
    action: str
    warnings: list[str]


def parse_legacy_config_text(text: str) -> dict[str, Any]:
    """Parse legacy YAML text without echoing parser snippets that may contain secrets."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError("YAML 解析失败；请检查文件格式") from exc
    if not isinstance(data, dict):
        raise ValueError("legacy 配置不是有效的 YAML 对象")
    return data


def load_legacy_config_file(path: str | Path) -> dict[str, Any]:
    """Load one legacy YAML file without mutating it."""
    config_path = Path(path)
    return parse_legacy_config_text(config_path.read_text(encoding="utf-8"))


def normalize_legacy_config(data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of legacy config normalized to the currently supported version."""
    if not isinstance(data, dict):
        raise ValueError("legacy 配置不是有效的 YAML 对象")
    normalized = deepcopy(data)
    version = normalized.get("version")
    if version not in {13, 14, 15, 16}:
        raise ValueError("暂不支持转换该版本的 legacy 配置")
    if version == 13:
        normalized["version"] = 14
        device = normalized.setdefault("device", {})
        if isinstance(device, dict):
            device.setdefault("fp", "")
    if normalized["version"] == 14:
        normalized["version"] = 15
        normalized.setdefault("web_activity", {"enable": False, "activities": []})
    if normalized["version"] == 15:
        normalized["version"] = 16
        games = normalized.setdefault("games", {})
        for region in ("cn", "os"):
            region_config = games.setdefault(region, {})
            if isinstance(region_config, dict):
                region_config.setdefault("planet", {"checkin": False, "black_list": []})
    return normalized


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


GAME_NAMES = ("genshin", "honkai2", "honkai3rd", "tears_of_themis", "honkai_sr", "zzz", "planet")


def _pick_keys(source: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: deepcopy(source[key]) for key in keys if key in source}


def _sanitize_games(games: dict[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for region, scalar_keys in {
        "cn": ("enable", "useragent", "retries"),
        "os": ("enable", "lang"),
    }.items():
        source = games.get(region) or {}
        if not isinstance(source, dict):
            continue
        region_config = _pick_keys(source, scalar_keys)
        for game in GAME_NAMES:
            game_config = source.get(game)
            if isinstance(game_config, dict):
                region_config[game] = _pick_keys(game_config, ("checkin", "black_list"))
        sanitized[region] = region_config
    return sanitized


def _sanitize_cloud_games(cloud_games: dict[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for region, scalar_keys, game_names in (
        ("cn", ("enable",), ("genshin", "zzz")),
        ("os", ("enable", "lang"), ("genshin",)),
    ):
        source = cloud_games.get(region) or {}
        if not isinstance(source, dict):
            continue
        region_config = _pick_keys(source, scalar_keys)
        for game in game_names:
            game_config = source.get(game)
            if isinstance(game_config, dict):
                region_config[game] = _pick_keys(game_config, ("enable",))
        sanitized[region] = region_config
    return sanitized


def convert_legacy_config(data: dict[str, Any], display_name: str) -> LegacyConfigConversion:
    """Convert one legacy config mapping to an AccountCreateIn payload.

    Secret values are returned only in the credentials field. They are removed
    from task_config because task_config_json is not a secret-storage field.
    """
    normalized = normalize_legacy_config(data)
    account = normalized.get("account") or {}
    games = deepcopy(normalized.get("games") or {})
    cloud_games = deepcopy(normalized.get("cloud_games") or {})

    os_games = games.get("os") or {}
    os_cookie = _as_str(os_games.get("cookie")).rstrip(" ")
    if isinstance(os_games, dict):
        os_games.pop("cookie", None)

    cn_cloud = cloud_games.get("cn") or {}
    os_cloud = cloud_games.get("os") or {}
    cn_genshin = cn_cloud.get("genshin") or {}
    cn_zzz = cn_cloud.get("zzz") or {}
    os_genshin = os_cloud.get("genshin") or {}
    cloud_values = {
        "cn_genshin": _as_str(cn_genshin.get("token")),
        "cn_zzz": _as_str(cn_zzz.get("token")),
        "os_genshin": _as_str(os_genshin.get("token")),
    }
    for section in (cn_genshin, cn_zzz, os_genshin):
        if isinstance(section, dict):
            section.pop("token", None)

    stuid = _as_str(account.get("stuid"))
    credentials = CredentialsIn(
        cn_cookie=_as_str(account.get("cookie")).rstrip(" "),
        stoken=_as_str(account.get("stoken")),
        os_cookie=os_cookie,
        uid=stuid,
        stuid=stuid,
        mid=_as_str(account.get("mid")),
        cloud_genshin_cn_token=cloud_values["cn_genshin"],
        cloud_zzz_cn_token=cloud_values["cn_zzz"],
        cloud_genshin_os_token=cloud_values["os_genshin"],
    )

    device = default_device_config()
    device.update(_pick_keys(normalized.get("device") or {}, ("name", "model", "id", "fp")))
    task_config = {
        "mihoyobbs": _pick_keys(normalized.get("mihoyobbs") or {}, ("enable", "checkin", "checkin_list", "read", "like", "cancel_like", "share")),
        "games": _sanitize_games(games),
        "cloud_games": _sanitize_cloud_games(cloud_games),
        "web_activity": _pick_keys(normalized.get("web_activity") or {}, ("enable", "activities")),
    }
    payload = AccountCreateIn(
        display_name=display_name.strip(),
        enabled=bool(normalized.get("enable", True)),
        credentials=credentials,
        device=device,
        task_config=task_config,
    )

    warnings: list[str] = []
    if not credentials.cn_cookie:
        warnings.append("legacy 配置缺少国服 Cookie")
    if not credentials.stoken or not credentials.stuid or not credentials.mid:
        warnings.append("legacy 配置缺少完整 SToken/stuid/mid")
    if normalized.get("push"):
        warnings.append("legacy push 配置未迁移；社区版通知在 Web 通知设置中配置")
    if normalized.get("competition", {}).get("enable"):
        warnings.append("legacy competition 配置未迁移；上游该功能已移除")
    return LegacyConfigConversion(payload=payload, warnings=warnings)


def _find_account_by_display_name(conn: sqlite3.Connection, display_name: str) -> int | None:
    wanted = display_name_key(display_name)
    for row in conn.execute("SELECT id, display_name FROM accounts").fetchall():
        if display_name_key(row["display_name"]) == wanted:
            return int(row["id"])
    return None


def import_legacy_account(
    conn: sqlite3.Connection,
    box: SecretBox,
    conversion: LegacyConfigConversion,
    *,
    update_existing: bool = False,
    created_by: str = "legacy-import",
) -> LegacyImportResult:
    """Create or explicitly update one web account from a converted legacy config."""
    payload = conversion.payload
    existing_id = _find_account_by_display_name(conn, payload.display_name)
    if existing_id is not None:
        if not update_existing:
            raise ValueError("同名账号已存在；如确认覆盖凭据、设备和任务配置，请显式允许更新既有账号")
        update_account(
            conn,
            box,
            existing_id,
            AccountPatchIn(
                enabled=payload.enabled,
                credentials=payload.credentials,
                credentials_confirmed=True,
                device=payload.device,
                task_config=payload.task_config,
            ),
        )
        return LegacyImportResult(account_id=existing_id, action="updated", warnings=list(conversion.warnings))

    account_id = create_account(conn, box, payload, created_by=created_by)
    return LegacyImportResult(account_id=account_id, action="created", warnings=list(conversion.warnings))
