"""统一传输层：支持 local / adb / http / ssh 四种模式与 SSE 流式事件消费。"""
from __future__ import annotations

import http.client
import json
import socket
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Iterator
from urllib.parse import urlencode, urlparse

from maameow_cli.config import TargetConfig


class TransportError(RuntimeError):
    """底层连接或隧道建立失败。"""


class ApiError(RuntimeError):
    """服务端返回非 2xx 错误。"""

    def __init__(self, status: int, message: str, payload: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}


@dataclass
class SseEvent:
    event: str
    data: dict[str, Any]
    event_id: str = ""


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_port_open(host: str, port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


class MeowTransport:
    """管理与手机端 MAA-Meow CLI 服务的连接生命周期（支持上下文管理器）。"""

    def __init__(self, target: TargetConfig):
        self.target = target
        self.scheme = "http"
        self.host = target.host
        self.port = target.port
        self.base_path = ""
        self.token = target.token
        self._adb_forwarded_local_port: int | None = None
        self._ssh_proc: subprocess.Popen[bytes] | None = None
        self._entered = False

    def __enter__(self) -> "MeowTransport":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ---------------------------------------------------------------- 生命周期

    def open(self) -> None:
        if self._entered:
            return
        mode = (self.target.transport or "local").lower()
        if mode == "http" or self.target.url:
            raw_url = self.target.url or f"http://{self.target.host}:{self.target.port}"
            parsed = urlparse(raw_url)
            if not parsed.hostname:
                raise TransportError(f"无效 URL: {raw_url}")
            self.scheme = parsed.scheme or "http"
            self.host = parsed.hostname
            self.port = parsed.port or (443 if self.scheme == "https" else 80)
            self.base_path = parsed.path.rstrip("/")
        elif mode == "local":
            from maameow_cli.config import discover_local_cli_json

            self.scheme = "http"
            self.host = self.target.host or "127.0.0.1"
            self.port = self.target.port
            if not self.token:
                discovered = discover_local_cli_json(self.target.package_name)
                if discovered:
                    if discovered.get("token"):
                        self.token = str(discovered["token"])
                    if discovered.get("port"):
                        self.port = int(discovered["port"])
            if self.target.auto_wake and not self._probe_health_quick():
                self._wake_local_android_app()
        elif mode == "adb":
            self._open_adb_tunnel()
        elif mode == "ssh":
            self._open_ssh_tunnel()
        else:
            raise TransportError(f"不支持的传输模式: {mode}（可选: local / adb / http / ssh）")
        self._entered = True

    def close(self) -> None:
        if self._adb_forwarded_local_port is not None:
            local_port = self._adb_forwarded_local_port
            self._adb_forwarded_local_port = None
            try:
                self._run_adb(["forward", "--remove", f"tcp:{local_port}"], timeout=5)
            except Exception:
                pass
        if self._ssh_proc is not None:
            proc = self._ssh_proc
            self._ssh_proc = None
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._entered = False

    # ---------------------------------------------------------------- 本地自动唤醒（Termux）

    def _wake_local_android_app(self) -> None:
        """在手机 Termux 环境下，若 MAA-Meow 未运行则自动拉起并等待 CLI 端口就绪。"""
        import os

        from maameow_cli.config import discover_local_cli_json

        if not os.path.isdir("/data/data/com.termux"):
            return
        pkg = self.target.package_name
        woke = False
        for cmd in (
            ["su", "-c", f"am start -n {pkg}/.MainActivity"],
            ["am", "start", "-n", f"{pkg}/.MainActivity"],
        ):
            try:
                res = subprocess.run(cmd, capture_output=True, timeout=10)
                if res.returncode == 0:
                    woke = True
                    break
            except Exception:
                continue
        if not woke:
            return
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if self._probe_health_quick():
                if not self.token:
                    discovered = discover_local_cli_json(pkg)
                    if discovered and discovered.get("token"):
                        self.token = str(discovered["token"])
                break
            time.sleep(0.5)

    # ---------------------------------------------------------------- ADB 隧道

    def _adb_cmd(self, extra: list[str]) -> list[str]:
        cmd = [self.target.adb_bin or "adb"]
        if self.target.adb_serial:
            cmd += ["-s", self.target.adb_serial]
        return cmd + extra

    def _run_adb(self, extra: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
        try:
            proc = subprocess.run(
                self._adb_cmd(extra),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        except FileNotFoundError as exc:
            raise TransportError(f"找不到 adb 可执行文件: {self.target.adb_bin}") from exc
        except subprocess.TimeoutExpired as exc:
            raise TransportError(f"adb 命令超时: {' '.join(extra)}") from exc

    def _discover_adb_cli_json(self) -> dict[str, Any] | None:
        pkg = self.target.package_name
        for candidate in (pkg, f"{pkg}.dev"):
            path = f"/sdcard/Android/data/{candidate}/files/Maa/cli.json"
            rc, out, _ = self._run_adb(["shell", "cat", path], timeout=10)
            if rc == 0 and out.startswith("{"):
                try:
                    obj = json.loads(out)
                    if isinstance(obj, dict):
                        return obj
                except json.JSONDecodeError:
                    continue
        return None

    def _open_adb_tunnel(self) -> None:
        remote_port = self.target.port
        discovered = self._discover_adb_cli_json()
        if discovered:
            if not self.token and discovered.get("token"):
                self.token = str(discovered["token"])
            if discovered.get("port"):
                remote_port = int(discovered["port"])

        local_port = _pick_free_port()
        rc, _, err = self._run_adb(["forward", f"tcp:{local_port}", f"tcp:{remote_port}"])
        if rc != 0:
            raise TransportError(f"adb forward 建立失败: {err}")
        self._adb_forwarded_local_port = local_port
        self.scheme = "http"
        self.host = "127.0.0.1"
        self.port = local_port

        # 若服务尚未监听且开启了 auto_wake，尝试拉起 MAA-Meow 并等待就绪
        if self.target.auto_wake and not self._probe_health_quick():
            pkg = self.target.package_name
            self._run_adb(["shell", "am", "start", "-n", f"{pkg}/.MainActivity"], timeout=10)
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                if self._probe_health_quick():
                    # 首次启动后补读一次自动生成的 token
                    if not self.token:
                        d2 = self._discover_adb_cli_json()
                        if d2 and d2.get("token"):
                            self.token = str(d2["token"])
                    break
                time.sleep(0.5)

    # ---------------------------------------------------------------- SSH 隧道

    def _open_ssh_tunnel(self) -> None:
        if not self.target.ssh_host:
            raise TransportError("ssh 模式必须提供 ssh_host（--ssh-host 或 MAAMEOW_SSH_HOST）")
        ssh_base = [self.target.ssh_bin or "ssh"]
        if self.target.ssh_port:
            ssh_base += ["-p", str(self.target.ssh_port)]

        remote_port = self.target.port
        if not self.token:
            pkg = self.target.package_name
            remote_cmd = (
                f"cat /sdcard/Android/data/{pkg}/files/Maa/cli.json 2>/dev/null || "
                f"su -c 'cat /sdcard/Android/data/{pkg}/files/Maa/cli.json' 2>/dev/null || "
                f"cat /sdcard/Android/data/{pkg}.dev/files/Maa/cli.json 2>/dev/null || "
                f"su -c 'cat /sdcard/Android/data/{pkg}.dev/files/Maa/cli.json' 2>/dev/null"
            )
            try:
                res = subprocess.run(
                    ssh_base + ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", self.target.ssh_host, remote_cmd],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=12,
                )
                if res.returncode == 0 and res.stdout.strip().startswith("{"):
                    obj = json.loads(res.stdout.strip())
                    if isinstance(obj, dict):
                        if obj.get("token"):
                            self.token = str(obj["token"])
                        if obj.get("port"):
                            remote_port = int(obj["port"])
            except Exception:
                pass

        local_port = _pick_free_port()
        cmd = ssh_base + [
            "-N",
            "-o",
            "BatchMode=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ConnectTimeout=8",
            "-L",
            f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
            self.target.ssh_host,
        ]
        try:
            self._ssh_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise TransportError(f"找不到 ssh 可执行文件: {self.target.ssh_bin}") from exc

        if not _wait_port_open("127.0.0.1", local_port, timeout=8.0):
            err = ""
            if self._ssh_proc.poll() is not None and self._ssh_proc.stderr:
                err = self._ssh_proc.stderr.read().decode("utf-8", "replace").strip()
            self.close()
            raise TransportError(f"SSH 端口转发未就绪: {err or '连接超时'}")

        self.scheme = "http"
        self.host = "127.0.0.1"
        self.port = local_port

        # 若远端 App 尚未运行或被系统冻结，尝试通过 SSH 唤醒解冻
        if self.target.auto_wake and not self._probe_health_quick():
            pkg = self.target.package_name
            wake_cmd = (
                f"su -c 'am start -n {pkg}/.MainActivity' >/dev/null 2>&1 || "
                f"am start -n {pkg}/.MainActivity >/dev/null 2>&1"
            )
            try:
                subprocess.run(
                    ssh_base + ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", self.target.ssh_host, wake_cmd],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=10,
                )
            except Exception:
                pass
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if self._probe_health_quick():
                    break
                time.sleep(0.5)

    # ---------------------------------------------------------------- HTTP / SSE 请求

    def _new_conn(self, timeout: float | None = None) -> http.client.HTTPConnection:
        t = self.target.timeout if timeout is None else timeout
        if self.scheme == "https":
            return http.client.HTTPSConnection(self.host, self.port, timeout=t)
        return http.client.HTTPConnection(self.host, self.port, timeout=t)

    def _build_target_path(self, path: str, query: dict[str, Any] | None = None) -> str:
        full = f"{self.base_path}{path}"
        if query:
            pairs = [(k, str(v)) for k, v in query.items() if v is not None and str(v) != ""]
            if pairs:
                full += "?" + urlencode(pairs)
        return full

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {"Accept": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if extra:
            h.update(extra)
        return h

    def _probe_health_quick(self) -> bool:
        try:
            conn = self._new_conn(timeout=1.5)
            try:
                conn.request("GET", f"{self.base_path}/api/v1/health")
                resp = conn.getresponse()
                resp.read()
                return resp.status == 200
            finally:
                conn.close()
        except Exception:
            return False

    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if not self._entered:
            self.open()
        raw_body = b""
        headers = self._headers()
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        conn = self._new_conn(timeout=timeout)
        try:
            conn.request(method.upper(), self._build_target_path(path, query), body=raw_body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except OSError as exc:
            raise TransportError(f"无法连接 MAA-Meow CLI 服务 ({self.scheme}://{self.host}:{self.port}): {exc}") from exc
        finally:
            conn.close()

        text = data.decode("utf-8", "replace").strip()
        parsed: dict[str, Any]
        try:
            parsed = json.loads(text) if text else {}
        except json.JSONDecodeError:
            parsed = {"ok": False, "error": text or f"HTTP {resp.status}"}

        if resp.status >= 400:
            msg = parsed.get("error") or f"HTTP {resp.status}"
            raise ApiError(resp.status, str(msg), parsed)
        return parsed

    def request_bytes(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> tuple[bytes, str]:
        if not self._entered:
            self.open()
        conn = self._new_conn(timeout=timeout)
        try:
            conn.request(method.upper(), self._build_target_path(path, query), headers=self._headers({"Accept": "*/*"}))
            resp = conn.getresponse()
            data = resp.read()
            ctype = resp.getheader("Content-Type", "application/octet-stream")
        except OSError as exc:
            raise TransportError(f"无法连接 MAA-Meow CLI 服务 ({self.scheme}://{self.host}:{self.port}): {exc}") from exc
        finally:
            conn.close()

        if resp.status >= 400:
            text = data.decode("utf-8", "replace").strip()
            try:
                parsed = json.loads(text)
                msg = parsed.get("error") or f"HTTP {resp.status}"
            except Exception:
                parsed = {"ok": False, "error": text}
                msg = text or f"HTTP {resp.status}"
            raise ApiError(resp.status, str(msg), parsed)
        return data, ctype

    def stream_sse(
        self,
        path: str,
        *,
        query: dict[str, Any] | None = None,
    ) -> Iterator[SseEvent]:
        if not self._entered:
            self.open()
        conn = self._new_conn(timeout=None)
        try:
            headers = self._headers({"Accept": "text/event-stream", "Cache-Control": "no-cache"})
            conn.request("GET", self._build_target_path(path, query), headers=headers)
            resp = conn.getresponse()
            if resp.status >= 400:
                text = resp.read().decode("utf-8", "replace").strip()
                try:
                    parsed = json.loads(text)
                except Exception:
                    parsed = {"ok": False, "error": text}
                raise ApiError(resp.status, str(parsed.get("error") or f"HTTP {resp.status}"), parsed)

            event_name = "message"
            event_id = ""
            data_lines: list[str] = []

            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        joined = "\n".join(data_lines)
                        try:
                            payload = json.loads(joined)
                        except json.JSONDecodeError:
                            payload = {"raw": joined}
                        yield SseEvent(event=event_name, data=payload, event_id=event_id)
                        event_name = "message"
                        event_id = ""
                        data_lines = []
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("id:"):
                    event_id = line[3:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
        except OSError as exc:
            raise TransportError(f"SSE 事件流中断: {exc}") from exc
        finally:
            conn.close()
