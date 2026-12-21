"""CLI 配置加载、持久化与 Termux 本地自动发现。"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DEFAULT_PACKAGE = "com.aliothmoon.maameow"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 39002
DEFAULT_TIMEOUT = 30.0


def default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "maameow-cli" / "config.json"
    return Path.home() / ".config" / "maameow-cli" / "config.json"


def device_cli_json_paths(package_name: str = DEFAULT_PACKAGE) -> list[Path]:
    """手机本地（Termux）常见 cli.json 路径候选列表。"""
    return [
        Path(f"/sdcard/Android/data/{package_name}/files/Maa/cli.json"),
        Path(f"/storage/emulated/0/Android/data/{package_name}/files/Maa/cli.json"),
        Path(f"/sdcard/Android/data/{package_name}.dev/files/Maa/cli.json"),
        Path(f"/storage/emulated/0/Android/data/{package_name}.dev/files/Maa/cli.json"),
    ]


@dataclass
class TargetConfig:
    transport: str = "local"  # local | adb | http | ssh
    url: str = ""
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    token: str = ""
    package_name: str = DEFAULT_PACKAGE
    adb_serial: str = ""
    adb_bin: str = "adb"
    ssh_host: str = ""
    ssh_port: int = 0
    ssh_bin: str = "ssh"
    auto_wake: bool = True
    timeout: float = DEFAULT_TIMEOUT

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TargetConfig":
        valid = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in (data or {}).items() if k in valid}
        return cls(**filtered)


def load_config_file(path: Path | None = None) -> dict[str, Any]:
    cfg_path = path or default_config_path()
    if not cfg_path.is_file():
        return {"default_target": "default", "targets": {}}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("default_target", "default")
            data.setdefault("targets", {})
            return data
    except Exception:
        pass
    return {"default_target": "default", "targets": {}}


def save_config_file(data: dict[str, Any], path: Path | None = None) -> Path:
    cfg_path = path or default_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def discover_local_cli_json(package_name: str = DEFAULT_PACKAGE) -> dict[str, Any] | None:
    """在手机 Termux 环境下直接尝试读取 MaaMeow 外置目录下的 cli.json。

    Android 11+ 的 Scoped Storage 下若直读受限，自动回退一次 su 读取（若设备有 Root）。
    """
    import subprocess

    paths = device_cli_json_paths(package_name)
    for p in paths:
        try:
            if p.is_file():
                obj = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(obj, dict):
                    return obj
        except Exception:
            continue

    # Android 11+ Termux 读取 /sdcard/Android/data/<pkg> 受限时尝试 su 回退
    if os.path.isdir("/data/data/com.termux"):
        for p in paths:
            try:
                proc = subprocess.run(
                    ["su", "-c", f"cat '{p}'"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                )
                out = (proc.stdout or "").strip()
                if proc.returncode == 0 and out.startswith("{"):
                    obj = json.loads(out)
                    if isinstance(obj, dict):
                        return obj
            except Exception:
                continue
    return None


def resolve_target(
    *,
    target_name: str | None = None,
    transport: str | None = None,
    url: str | None = None,
    host: str | None = None,
    port: int | None = None,
    token: str | None = None,
    package_name: str | None = None,
    adb_serial: str | None = None,
    adb_bin: str | None = None,
    ssh_host: str | None = None,
    ssh_port: int | None = None,
    auto_wake: bool | None = None,
    timeout: float | None = None,
    config_path: Path | None = None,
) -> TargetConfig:
    """按 命令行 > 环境变量 > 配置文件 > 本地 cli.json 自动发现 解析目标连接。"""
    store = load_config_file(config_path)
    chosen_name = target_name or os.environ.get("MAAMEOW_TARGET") or store.get("default_target") or "default"
    targets = store.get("targets") or {}
    cfg = TargetConfig.from_dict(targets.get(chosen_name) or {})

    # 环境变量覆盖
    env_map = {
        "transport": os.environ.get("MAAMEOW_TRANSPORT"),
        "url": os.environ.get("MAAMEOW_URL"),
        "host": os.environ.get("MAAMEOW_HOST"),
        "token": os.environ.get("MAAMEOW_TOKEN"),
        "package_name": os.environ.get("MAAMEOW_PKG"),
        "adb_serial": os.environ.get("MAAMEOW_ADB_SERIAL"),
        "adb_bin": os.environ.get("MAAMEOW_ADB"),
        "ssh_host": os.environ.get("MAAMEOW_SSH_HOST"),
        "ssh_bin": os.environ.get("MAAMEOW_SSH"),
    }
    for k, v in env_map.items():
        if v:
            setattr(cfg, k, v)
    if os.environ.get("MAAMEOW_PORT"):
        cfg.port = int(os.environ["MAAMEOW_PORT"])
    if os.environ.get("MAAMEOW_SSH_PORT"):
        cfg.ssh_port = int(os.environ["MAAMEOW_SSH_PORT"])
    if os.environ.get("MAAMEOW_TIMEOUT"):
        cfg.timeout = float(os.environ["MAAMEOW_TIMEOUT"])

    # CLI 显式参数覆盖
    if transport:
        cfg.transport = transport
    if url:
        cfg.url = url
        if not transport:
            cfg.transport = "http"
    if host:
        cfg.host = host
    if port is not None:
        cfg.port = port
    if token:
        cfg.token = token
    if package_name:
        cfg.package_name = package_name
    if adb_serial:
        cfg.adb_serial = adb_serial
        if not transport and not url:
            cfg.transport = "adb"
    if adb_bin:
        cfg.adb_bin = adb_bin
    if ssh_host:
        cfg.ssh_host = ssh_host
        if not transport and not url:
            cfg.transport = "ssh"
    if ssh_port is not None:
        cfg.ssh_port = ssh_port
    if auto_wake is not None:
        cfg.auto_wake = auto_wake
    if timeout is not None:
        cfg.timeout = timeout

    # local 模式下自动从本机 cli.json 发现 port / token
    if cfg.transport == "local" and not cfg.url:
        discovered = discover_local_cli_json(cfg.package_name)
        if discovered:
            if not cfg.token and discovered.get("token"):
                cfg.token = str(discovered["token"])
            if port is None and not os.environ.get("MAAMEOW_PORT") and discovered.get("port"):
                cfg.port = int(discovered["port"])

    return cfg
