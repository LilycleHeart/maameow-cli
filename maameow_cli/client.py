"""MAA-Meow CLI 强类型高层 API Client。"""
from __future__ import annotations

import time
from typing import Any, Callable, Iterator
from urllib.parse import quote

from maameow_cli.config import TargetConfig
from maameow_cli.transport import MeowTransport, SseEvent


class MeowClient:
    """封装 /api/v1/* 全部接口与 --wait 等待流。"""

    def __init__(self, target: TargetConfig):
        self.target = target
        self.transport = MeowTransport(target)

    def __enter__(self) -> "MeowClient":
        self.transport.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.transport.close()

    # ---------------------------------------------------------------- 基础与诊断

    def health(self) -> dict[str, Any]:
        return self.transport.request_json("GET", "/api/v1/health")

    def doctor(self) -> dict[str, Any]:
        return self.transport.request_json("GET", "/api/v1/doctor")

    def status(self) -> dict[str, Any]:
        return self.transport.request_json("GET", "/api/v1/status")

    def capabilities(self) -> dict[str, Any]:
        return self.transport.request_json("GET", "/api/v1/capabilities")

    # ---------------------------------------------------------------- 执行与停止

    def run_profile(
        self,
        profile: str | None = None,
        *,
        force: bool = False,
        auto_ack: bool = True,
        from_node_id: str | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"force": force, "autoAck": auto_ack}
        if profile:
            payload["profile"] = profile
        if from_node_id:
            payload["fromNodeId"] = from_node_id
        if label:
            payload["label"] = label
        return self.transport.request_json("POST", "/api/v1/run", body=payload, timeout=60.0)

    def run_tasks(
        self,
        tasks: list[dict[str, Any]],
        *,
        client_type: str | None = None,
        force: bool = False,
        auto_ack: bool = True,
        allow_default_consumables: bool = False,
        duration_limit_minutes: int | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "tasks": tasks,
            "force": force,
            "autoAck": auto_ack,
            "allowDefaultConsumables": allow_default_consumables,
        }
        if client_type:
            payload["clientType"] = client_type
        if duration_limit_minutes is not None:
            payload["runDurationLimitMinutes"] = duration_limit_minutes
        if label:
            payload["label"] = label
        return self.transport.request_json("POST", "/api/v1/run", body=payload, timeout=60.0)

    def run_raw(
        self,
        task_type: str,
        params: dict[str, Any] | str,
        *,
        client_type: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": task_type,
            "params": params,
            "force": force,
        }
        if client_type:
            payload["clientType"] = client_type
        return self.transport.request_json("POST", "/api/v1/raw", body=payload, timeout=60.0)

    def stop(self, *, close_game: bool = False) -> dict[str, Any]:
        return self.transport.request_json("POST", "/api/v1/stop", body={"closeGame": close_game})

    # ---------------------------------------------------------------- Profile 管理

    def list_profiles(self) -> dict[str, Any]:
        return self.transport.request_json("GET", "/api/v1/profiles")

    def get_profile(self, id_or_name: str) -> dict[str, Any]:
        return self.transport.request_json("GET", f"/api/v1/profiles/{quote(id_or_name, safe='')}")

    def create_profile(self, name: str | None = None) -> dict[str, Any]:
        body = {"name": name} if name else {}
        return self.transport.request_json("POST", "/api/v1/profiles", body=body)

    def switch_profile(self, id_or_name: str) -> dict[str, Any]:
        return self.transport.request_json(
            "POST", f"/api/v1/profiles/{quote(id_or_name, safe='')}/switch", body={}
        )

    def update_profile(
        self,
        id_or_name: str,
        *,
        name: str | None = None,
        run_duration_limit_minutes: int | None = None,
        clear_duration_limit: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if clear_duration_limit:
            body["runDurationLimitMinutes"] = None
        elif run_duration_limit_minutes is not None:
            body["runDurationLimitMinutes"] = run_duration_limit_minutes
        return self.transport.request_json(
            "PATCH", f"/api/v1/profiles/{quote(id_or_name, safe='')}", body=body
        )

    def delete_profile(self, id_or_name: str) -> dict[str, Any]:
        return self.transport.request_json("DELETE", f"/api/v1/profiles/{quote(id_or_name, safe='')}")

    # ---------------------------------------------------------------- 抄作业 Copilot

    def search_copilot(
        self,
        *,
        keyword: str = "",
        level: str = "",
        operator: str = "",
        page: int = 1,
        limit: int = 15,
        order_by: str = "",
    ) -> dict[str, Any]:
        return self.transport.request_json(
            "GET",
            "/api/v1/copilot/search",
            query={
                "keyword": keyword,
                "level": level,
                "operator": operator,
                "page": page,
                "limit": limit,
                "orderBy": order_by,
            },
        )

    def inspect_copilot(self, *, code: str = "", raw_json: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {}
        if code:
            body["code"] = code
        if raw_json:
            body["json"] = raw_json
        return self.transport.request_json("POST", "/api/v1/copilot/inspect", body=body)

    def run_copilot(
        self,
        *,
        code: str = "",
        raw_json: str = "",
        file_name: str = "",
        task_type: str = "",
        client_type: str | None = None,
        formation: bool | None = None,
        add_trust: bool | None = None,
        ignore_requirements: bool | None = None,
        use_sanity_potion: bool | None = None,
        loop_times: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"force": force}
        if code:
            body["code"] = code
        if raw_json:
            body["json"] = raw_json
        if file_name:
            body["fileName"] = file_name
        if task_type:
            body["taskType"] = task_type
        if client_type:
            body["clientType"] = client_type
        if formation is not None:
            body["formation"] = formation
        if add_trust is not None:
            body["addTrust"] = add_trust
        if ignore_requirements is not None:
            body["ignoreRequirements"] = ignore_requirements
        if use_sanity_potion is not None:
            body["useSanityPotion"] = use_sanity_potion
        if loop_times is not None:
            body["loopTimes"] = loop_times
        return self.transport.request_json("POST", "/api/v1/copilot/run", body=body, timeout=60.0)

    # ---------------------------------------------------------------- 数据、日志、截图、事件流

    def get_operbox(self, profile_id: str | None = None) -> dict[str, Any]:
        return self.transport.request_json("GET", "/api/v1/data/operbox", query={"profileId": profile_id})

    def get_depot(self, profile_id: str | None = None) -> dict[str, Any]:
        return self.transport.request_json("GET", "/api/v1/data/depot", query={"profileId": profile_id})

    def get_logs(self, *, tail: int = 100, since_id: int | None = None) -> dict[str, Any]:
        return self.transport.request_json(
            "GET", "/api/v1/logs", query={"tail": tail, "sinceId": since_id}
        )

    def stream_events(self, *, since_log_id: int | None = None) -> Iterator[SseEvent]:
        return self.transport.stream_sse("/api/v1/events", query={"sinceLogId": since_log_id})

    def screenshot(self) -> bytes:
        data, _ = self.transport.request_bytes("GET", "/api/v1/screenshot")
        return data

    # ---------------------------------------------------------------- 定时、资源、游戏与设置

    def list_schedules(self) -> dict[str, Any]:
        return self.transport.request_json("GET", "/api/v1/schedules")

    def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> dict[str, Any]:
        return self.transport.request_json(
            "POST",
            f"/api/v1/schedules/{quote(schedule_id, safe='')}/enabled",
            body={"enabled": enabled},
        )

    def resource_status(self) -> dict[str, Any]:
        return self.transport.request_json("GET", "/api/v1/resource/status")

    def check_resource_update(self) -> dict[str, Any]:
        return self.transport.request_json("POST", "/api/v1/resource/check", body={}, timeout=60.0)

    def download_resource_update(self, source: str | None = None) -> dict[str, Any]:
        body = {"source": source} if source else {}
        return self.transport.request_json("POST", "/api/v1/resource/update", body=body, timeout=180.0)

    def launch_game(self, client_type: str | None = None) -> dict[str, Any]:
        body = {"clientType": client_type} if client_type else {}
        return self.transport.request_json("POST", "/api/v1/game/launch", body=body, timeout=60.0)

    def close_game(self, client_type: str | None = None) -> dict[str, Any]:
        body = {"clientType": client_type} if client_type else {}
        return self.transport.request_json("POST", "/api/v1/game/close", body=body, timeout=30.0)

    def get_settings(self) -> dict[str, Any]:
        return self.transport.request_json("GET", "/api/v1/settings")

    def update_settings(
        self,
        *,
        run_mode: str | None = None,
        mute_on_game_launch: bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if run_mode is not None:
            body["runMode"] = run_mode
        if mute_on_game_launch is not None:
            body["muteOnGameLaunch"] = mute_on_game_launch
        return self.transport.request_json("PATCH", "/api/v1/settings", body=body)

    # ---------------------------------------------------------------- 等待任务结束

    def wait_until_idle(
        self,
        *,
        since_log_id: int | None = None,
        timeout: float = 3600.0,
        on_event: Callable[[SseEvent], None] | None = None,
    ) -> dict[str, Any]:
        """订阅 SSE 实时事件流，等待任务执行回到 IDLE 或 ERROR。"""
        deadline = time.monotonic() + timeout
        saw_running = False
        final_state = "IDLE"
        logs_seen = 0

        for ev in self.stream_events(since_log_id=since_log_id):
            if on_event is not None:
                on_event(ev)
            if ev.event == "log":
                logs_seen += 1
            elif ev.event in ("snapshot", "state"):
                state = str(ev.data.get("state") or "IDLE")
                running = bool(ev.data.get("running", state not in ("IDLE", "ERROR")))
                final_state = state
                if running:
                    saw_running = True
                elif saw_running or ev.event == "state":
                    break
                elif ev.event == "snapshot" and not running:
                    # 极短任务在订阅前就已结束
                    break
            if time.monotonic() >= deadline:
                return {
                    "ok": False,
                    "timedOut": True,
                    "finalState": final_state,
                    "logsSeen": logs_seen,
                }

        return {
            "ok": final_state == "IDLE",
            "timedOut": False,
            "finalState": final_state,
            "logsSeen": logs_seen,
        }
