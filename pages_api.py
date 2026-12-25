"""AstrBot Plugin Page 独立管理 API，按运行时能力降级。"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from packaging.version import InvalidVersion, Version

from .core.adapters.astrbot import AdapterUnavailableError
from .core.backup_runner import (
    delete_backup,
    list_backups,
    validate_dir as validate_backup_dir,
)
from .core.backup_scheduler import (
    BackupScheduleError,
    validate_local_time,
    validate_timezone,
)
from .core.adapters.registry import (
    DEFAULT_CACHE_TTL_SECONDS,
    DEFAULT_RAW_TIMEOUT_SECONDS,
    RegistryError,
    normalize_optional_setting,
)
from .core.adapters.storage import redact
from .core.concurrency import (
    DEFAULT_CHECK_CONCURRENCY,
    bounded_gather,
    normalize_concurrency,
)
from .core.link_health import aggregate_link_health
from .core.mirrors import (
    BENCHMARK_PROBE_URL,
    BUILTIN_MIRRORS,
    DEFAULT_BENCHMARK_TIMEOUT_SECONDS,
    apply_mirror,
    available_mirrors,
    normalize_benchmark_timeout,
    normalize_mirror,
    parse_mirror_candidates,
    resolve_mirror,
)
from .core.model_router import normalize_routes
from .core.models import UpdateRule
from .core.scheduler import RuleConflictError, RuleValidationError
from .core.trusted import (
    DIAGNOSTIC_SERIES_ID,
    TRUSTED_BY_ID,
    TRUSTED_SERIES,
    is_trusted_diagnostic_repository,
    trusted_plugin_identities,
)
from .core.webui_auth import WebUIAuth, WebUIAuthError
from .series_diagnostics import diagnostic_operation

try:
    from astrbot.api.web import json_response, request
except ImportError:  # AstrBot < 4.26
    try:
        from quart import has_request_context, jsonify, request
    except ImportError:  # 测试或更旧运行时
        has_request_context = None
        jsonify = request = None

    def json_response(payload: dict[str, Any], status: int = 200):
        if jsonify is None or (
            has_request_context is not None and not has_request_context()
        ):
            return (payload, status) if status != 200 else payload
        response = jsonify(payload)
        return (response, status) if status != 200 else response


PLUGIN_ID = "astrbot_plugin_update_manager"
INSTALLED_COMMITS_FILE = "installed-commits.json"
SENSITIVE_KEYS = frozenset({"github_token"})
READ_ONLY_KEYS = frozenset({"data_dir", "plugin_root"})
_COMMIT_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
DIAGNOSTIC_CONTRACT_NAME = "series.diagnostics"
DIAGNOSTIC_CONTRACT_MAJOR = "1"
DIAGNOSTIC_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
DIAGNOSTIC_PROVIDER_REASONS = {
    "DIAGNOSTIC_DISABLED": "disabled",
    "DIAGNOSTIC_UNAVAILABLE": "unavailable",
}
DIAGNOSTIC_READ_TIMEOUT_SECONDS = 1.0
DIAGNOSTIC_DISCOVERY_CACHE_SECONDS = 10.0
_DIAGNOSTIC_STREAM_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DIAGNOSTIC_PLUGIN_NAME = re.compile(r"^[^\s<>]{1,16}$")
_DIAGNOSTIC_SENSITIVE_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:token|api[_-]?key|secret|password|authorization|cookie|"
    r"jwt|private[_-]?key|ssh[_-]?key|provider[_-]?key|bridge[_-]?key)(?:$|[_-])",
    re.IGNORECASE,
)
_DIAGNOSTIC_SECRET_VALUE = re.compile(
    r"(?i)(token|api[_-]?key|secret|password|authorization|cookie|jwt|"
    r"private[_-]?key|ssh[_-]?key|provider[_-]?key|bridge[_-]?key)"
    r"(?:\s*[:=]\s*|\s+)"
    r"(?:bearer\s+)?([^,\s]+)"
)
RULE_WRITABLE_KEYS = frozenset(
    {
        "enabled",
        "plugin_ids",
        "local_time",
        "timezone",
        "jitter_minutes",
        "policy",
        "prerelease",
        "minimum_release_age_hours",
        "on_failure",
        "misfire_grace_minutes",
    }
)
CAPABILITY_META = {
    "plugin_manager": (
        "插件管理器",
        "Plugin manager",
        "AstrBot 插件管理器实例",
        "AstrBot plugin manager instance",
    ),
    "list_plugins": (
        "插件列表",
        "Plugin catalog",
        "读取当前插件列表",
        "Read the current plugin list",
    ),
    "install_sources": (
        "安装来源",
        "Install sources",
        "识别插件安装来源",
        "Resolve plugin install sources",
    ),
    "install_plugin": (
        "安装插件",
        "Install plugin",
        "通过管理器安装插件",
        "Install plugins through the manager",
    ),
    "update_plugin": (
        "更新插件",
        "Update plugin",
        "通过管理器更新插件",
        "Update plugins through the manager",
    ),
    "turn_on_plugin": (
        "启用插件",
        "Enable plugin",
        "启用并热加载插件",
        "Enable and hot-load plugins",
    ),
    "turn_off_plugin": (
        "停用插件",
        "Disable plugin",
        "停用已加载插件",
        "Disable loaded plugins",
    ),
    "reload_plugin": (
        "重载插件",
        "Reload plugin",
        "重载插件运行时",
        "Reload plugin runtime",
    ),
    "cron": (
        "定时任务",
        "Cron scheduler",
        "注册每日规则任务",
        "Register the daily rule job",
    ),
}


@dataclass(frozen=True, slots=True)
class DiagnosticProvider:
    plugin_id: str
    key: str
    display_name: str
    self_declared: bool = False


def _normalize_module_contract(value: Any) -> dict[str, Any] | None:
    """Validate series.module@1.0; return a bounded plain-data summary."""
    if not isinstance(value, dict) or value.get("name") != "series.module@1.0":
        return None
    version = value.get("version")
    if not isinstance(version, str) or version.split(".", 1)[0] != "1":
        return None
    plugin_id = value.get("plugin_id")
    display_name = value.get("display_name")
    role = value.get("role")
    if not all(isinstance(item, str) and item.strip() for item in (plugin_id, display_name, role)):
        return None
    standalone = value.get("standalone")
    standalone = standalone if isinstance(standalone, dict) else {}
    pages = standalone.get("pages")
    return {
        "name": "series.module@1.0",
        "version": version,
        "plugin_id": plugin_id.strip(),
        "display_name": display_name.strip(),
        "role": role.strip(),
        "standalone": {
            "available": bool(standalone.get("available")),
            "entry": str(standalone.get("entry") or ""),
            "pages": [str(item) for item in pages if isinstance(item, str)]
            if isinstance(pages, (list, tuple))
            else [],
        },
        "capabilities": [
            str(item)
            for item in value.get("capabilities", [])
            if isinstance(item, str)
        ]
        if isinstance(value.get("capabilities"), (list, tuple))
        else [],
        "panels": [str(item) for item in value.get("panels", []) if isinstance(item, str)]
        if isinstance(value.get("panels"), (list, tuple))
        else [],
    }


class PagesAPIMixin:
    """为支持 Plugin Pages 的 AstrBot 注册最小管理面 API。"""

    def _register_pages_web_api(self) -> bool:
        register = getattr(self.context, "register_web_api", None)
        if not callable(register):
            return False
        routes = (
            ("overview", self._pages_overview, ["GET"], "更新管理器总览"),
            ("config", self._pages_get_config, ["GET"], "读取更新管理器配置"),
            ("config", self._pages_save_config, ["POST"], "保存更新管理器配置"),
            ("model-routing", self._pages_model_routing, ["GET"], "读取统一模型路由"),
            ("model-options", self._pages_model_options, ["GET"], "读取可用模型服务商与模型列表"),
            (
                "model-routing/test",
                self._pages_model_test,
                ["POST"],
                "测试各职责模型连通性（官方 provider 自检）",
            ),
            (
                "model-routing/test/start",
                self._pages_model_test_start,
                ["POST"],
                "启动模型自检作业（逐项状态可轮询）",
            ),
            (
                "model-routing/test/status",
                self._pages_model_test_status,
                ["GET"],
                "读取模型自检作业的逐项进度",
            ),
            ("backup/status", self._pages_backup_status, ["GET"], "读取自动备份状态"),
            ("backup/run", self._pages_backup_run, ["POST"], "立即执行一次 AstrBot 官方备份"),
            ("backup/list", self._pages_backup_list, ["GET"], "列出目标目录里的备份文件"),
            ("backup/delete", self._pages_backup_delete, ["POST"], "删除指定备份文件"),
            ("mirrors", self._pages_mirrors, ["GET"], "查看 GitHub 加速站候选"),
            (
                "mirrors/benchmark",
                self._pages_benchmark_mirrors,
                ["POST"],
                "并发测速 GitHub 加速站",
            ),
            ("rule", self._pages_get_rule, ["GET"], "读取每日自动更新规则"),
            ("rule", self._pages_save_rule, ["POST"], "保存每日自动更新规则"),
            ("catalog", self._pages_catalog, ["GET"], "查看插件目录"),
            (
                "catalog/check-updates",
                self._pages_check_catalog,
                ["POST"],
                "检查目录插件最新版本",
            ),
            ("catalog/update", self._pages_catalog_update, ["POST"], "更新目录插件"),
            ("catalog/enable", self._pages_catalog_enable, ["POST"], "启用目录插件"),
            ("catalog/disable", self._pages_catalog_disable, ["POST"], "停用目录插件"),
            (
                "diagnostics/logs",
                self._pages_diagnostic_logs,
                ["POST"],
                "读取系列插件内部诊断日志",
            ),
            (
                "diagnostics/clear",
                self._pages_clear_diagnostic_logs,
                ["POST"],
                "清空系列插件内部诊断日志",
            ),
            (
                "recommendations",
                self._pages_recommendations,
                ["GET"],
                "查看可信系列推荐",
            ),
            (
                "recommendations/check-latest",
                self._pages_check_recommendations,
                ["POST"],
                "强制检查可信系列最新版本",
            ),
            (
                "recommendations/apply-all",
                self._pages_apply_all_recommendations,
                ["POST"],
                "安装或更新全部可信系列插件",
            ),
            ("install", self._pages_install, ["POST"], "安装可信系列插件"),
            ("update", self._pages_update, ["POST"], "更新可信系列插件"),
            ("enable", self._pages_enable, ["POST"], "启用可信系列插件"),
            ("disable", self._pages_disable, ["POST"], "停用可信系列插件"),
            ("webui/admins", self._pages_webui_admins, ["GET"], "查看控制中心管理员"),
            (
                "webui/admins/create",
                self._pages_webui_admin_create,
                ["POST"],
                "创建控制中心管理员",
            ),
            (
                "webui/admins/update",
                self._pages_webui_admin_update,
                ["POST"],
                "更新控制中心管理员",
            ),
            ("webui/url", self._pages_webui_url, ["GET"], "读取独立控制中心地址"),
            (
                "webui/start",
                self._pages_webui_start,
                ["POST"],
                "从管理页启动独立控制中心",
            ),
        )
        try:
            for name, handler, methods, description in routes:
                tracked = self._diagnostic_page_handler(name, methods, handler)
                register(f"/{PLUGIN_ID}/{name}", tracked, methods, description)
        except Exception:
            return False
        return True

    @staticmethod
    def _page_response_status(response: Any) -> int:
        raw_status = None
        if (
            isinstance(response, tuple)
            and len(response) >= 2
            and isinstance(response[1], int)
        ):
            raw_status = response[1]
        if raw_status is None:
            raw_status = getattr(response, "status_code", None)
        if raw_status is None:
            raw_status = getattr(response, "status", None)
        try:
            return int(raw_status) if raw_status is not None else 200
        except (TypeError, ValueError):
            return 200

    def _diagnostic_page_handler(self, route: str, methods: list[str], handler):
        # This endpoint polls every two seconds. Tracking it would create a
        # self-sustaining diagnostics loop that evicts useful events.
        if route == "diagnostics/logs":
            return handler
        method = str(methods[0] if methods else "GET").upper()
        operation = re.sub(r"[^a-z0-9]+", "_", route.lower()).strip("_")

        async def tracked_handler():
            details = {
                "route": route,
                "method": method,
            }
            tracker = diagnostic_operation(
                "page",
                operation or "root",
                f"页面 {method} {route}",
                level="DEBUG" if method == "GET" else "INFO",
                details=details,
                emit_start=method != "GET",
            )
            try:
                response = handler()
                if inspect.isawaitable(response):
                    response = await response
            except Exception as exc:
                tracker.fail(
                    exc,
                    reason="PAGE_HANDLER_EXCEPTION",
                    details=details,
                )
                raise
            status = self._page_response_status(response)
            outcome = (
                "success" if status < 400 else "rejected" if status < 500 else "error"
            )
            tracker.finish(
                outcome=outcome,
                level=(
                    "DEBUG"
                    if method == "GET" and status < 400
                    else "INFO"
                    if status < 400
                    else "WARNING"
                    if status < 500
                    else "ERROR"
                ),
                details={**details, "status": status},
            )
            return response

        return tracked_handler

    @staticmethod
    def _is_model_routing_field(key: str, field: dict[str, Any]) -> bool:
        # AstrBot only accepts its built-in schema types. Keep the richer
        # model-routing editor as a plugin-side convention on an object field.
        return key == "model_routing" and field.get("type") == "object"

    @staticmethod
    def _schema() -> dict[str, dict[str, Any]]:
        path = Path(__file__).with_name("_conf_schema.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    def _public_config(self) -> dict[str, Any]:
        public: dict[str, Any] = {}
        for key, field in self._schema().items():
            if key in SENSITIVE_KEYS:
                public[key] = {"configured": bool(self._get(key, ""))}
            elif PagesAPIMixin._is_model_routing_field(key, field):
                public[key] = normalize_routes(self._get(key, {}))
            else:
                public[key] = self._get(key, field.get("default"))
        return public

    @staticmethod
    def _capability_payload(report) -> list[dict[str, Any]]:
        values = {
            "plugin_manager": report.plugin_manager,
            "list_plugins": report.list_plugins,
            "install_sources": report.install_sources,
            "install_plugin": report.install_plugin,
            "update_plugin": report.update_plugin,
            "turn_on_plugin": report.turn_on_plugin,
            "turn_off_plugin": report.turn_off_plugin,
            "reload_plugin": report.reload_plugin,
            "cron": report.cron_add_basic_job,
        }
        return [
            {
                "code": code,
                "available": bool(values[code]),
                "label": {"zh-CN": meta[0], "en-US": meta[1]},
                "comment": {"zh-CN": meta[2], "en-US": meta[3]},
            }
            for code, meta in CAPABILITY_META.items()
        ]

    async def _pages_overview(self):
        report = self.adapter.probe_capabilities()
        rule = self.scheduler.load()
        return json_response(
            {
                "success": True,
                "plugin": {
                    "id": PLUGIN_ID,
                    "version": getattr(
                        __import__(self.__module__, fromlist=["__version__"]),
                        "__version__",
                        "",
                    ),
                    "enabled": self.enabled,
                    "auto_update_enabled": self.auto_update_enabled,
                    "busy": self.coordinator.busy,
                },
                "runtime": {
                    "plugin_pages": callable(
                        getattr(self.context, "register_web_api", None)
                    ),
                    "astrbot_version": str(
                        getattr(self.context, "version", None)
                        or getattr(self.context, "astrbot_version", "")
                    ),
                    "capabilities": self._capability_payload(report),
                },
                "rule": {
                    "enabled": rule.enabled,
                    "revision": rule.revision,
                    "plugins": list(rule.plugin_ids),
                    "next_run": self.scheduler.next_run(rule),
                },
            }
        )

    async def _pages_get_config(self):
        schema = self._schema()
        for key in SENSITIVE_KEYS:
            if key in schema:
                schema[key] = {**schema[key], "write_only": True}
        return json_response(
            {"success": True, "config": self._public_config(), "schema": schema}
        )

    async def _pages_model_routing(self):
        resolver = getattr(self, "model_routes_snapshot", None)
        if not callable(resolver):
            return json_response(
                {"success": False, "error": "MODEL_ROUTER_UNAVAILABLE"}, status=503
            )
        return json_response({"success": True, **resolver()})

    async def _pages_model_options(self):
        resolver = getattr(self, "_webui_model_options", None)
        if not callable(resolver):
            return json_response(
                {"success": False, "error": "MODEL_ROUTER_UNAVAILABLE"}, status=503
            )
        return json_response(await resolver())

    async def _pages_backup_status(self):
        status = getattr(self, "backup_status_payload", None)
        if not callable(status):
            return json_response(
                {"success": False, "error": "BACKUP_UNAVAILABLE"}, status=503
            )
        return json_response(await status())

    async def _pages_backup_run(self):
        runner = getattr(self, "run_backup", None)
        if not callable(runner):
            return json_response(
                {"success": False, "error": "BACKUP_UNAVAILABLE"}, status=503
            )
        # 业务失败也用 200 返回（payload 自带 success/error），
        # 这样 Page 侧能拿到具体错误码（如 OFFICIAL_BACKUP_UNAVAILABLE），而不是被吞成笼统失败。
        return json_response(await runner(trigger="manual"))

    async def _pages_backup_list(self):
        getter = getattr(self, "_backup_dir_config", None)
        target = getter() if callable(getter) else ""
        return json_response(list_backups(target))

    async def _pages_backup_delete(self):
        data = await self._request_json()
        if not isinstance(data, dict) or not str(data.get("filename") or "").strip():
            return json_response(
                {"success": False, "error": "INVALID_JSON_PAYLOAD"}, status=400
            )
        guard = getattr(self, "_delete_backup_file", None)
        if callable(guard):
            return json_response(guard(str(data.get("filename") or "")))
        getter = getattr(self, "_backup_dir_config", None)
        target = getter() if callable(getter) else ""
        return json_response(delete_backup(target, str(data.get("filename") or "")))

    async def _pages_model_test(self):
        probe = getattr(self, "probe_model_routes", None)
        if not callable(probe):
            return json_response(
                {"success": False, "error": "MODEL_ROUTER_UNAVAILABLE"}, status=503
            )
        data = await self._request_json()
        kinds = data.get("kinds") if isinstance(data, dict) else None
        payload = await probe(kinds)
        return json_response(payload)

    async def _pages_model_test_start(self):
        starter = getattr(self, "start_model_probe", None)
        if not callable(starter):
            return json_response(
                {"success": False, "error": "MODEL_ROUTER_UNAVAILABLE"}, status=503
            )
        data = await self._request_json()
        kinds = data.get("kinds") if isinstance(data, dict) else None
        return json_response(starter(kinds))

    async def _pages_model_test_status(self):
        getter = getattr(self, "model_probe_status", None)
        if not callable(getter):
            return json_response(
                {"success": False, "error": "MODEL_ROUTER_UNAVAILABLE"}, status=503
            )
        return json_response(getter())

    @staticmethod
    def _diagnostic_text(value: Any, limit: int | None = None) -> str:
        text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
        text = _DIAGNOSTIC_SECRET_VALUE.sub(r"\1=<已隐藏>", text)
        return (
            text
            if limit is None or len(text) <= limit
            else text[: max(1, limit - 1)] + "…"
        )

    @classmethod
    def _diagnostic_details(cls, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            return {}

        def preserve(raw: Any, *, key: str = "") -> Any:
            if _DIAGNOSTIC_SENSITIVE_KEY.search(key):
                if isinstance(raw, (bool, int, float)) or raw is None:
                    return raw
                return "<已隐藏凭据>"
            if isinstance(raw, dict):
                return {
                    str(child_key)[:256]: preserve(child, key=str(child_key))
                    for child_key, child in raw.items()
                }
            if isinstance(raw, (list, tuple, set, frozenset)):
                return [preserve(item) for item in raw]
            if isinstance(raw, str):
                return cls._diagnostic_text(raw)
            if isinstance(raw, (bool, int, float)) or raw is None:
                return raw
            return cls._diagnostic_text(raw)

        return {
            str(key)[:256]: preserve(raw, key=str(key)) for key, raw in value.items()
        }

    @classmethod
    def _normalize_diagnostic_event(
        cls, value: Any, *, plugin_id: str, plugin_name: str
    ) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        try:
            sequence = max(0, int(value.get("seq", 0)))
        except (TypeError, ValueError):
            return None
        level = str(value.get("level") or "INFO").upper()
        if level == "WARN":
            level = "WARNING"
        if level not in DIAGNOSTIC_LEVELS:
            level = "INFO"
        return {
            "seq": sequence,
            "timestamp": cls._diagnostic_text(value.get("timestamp")),
            "plugin_id": plugin_id,
            "plugin_name": plugin_name,
            "level": level,
            "code": cls._diagnostic_text(value.get("code")),
            "summary": cls._diagnostic_text(value.get("summary")),
            "details": cls._diagnostic_details(value.get("details")),
        }

    @staticmethod
    def _legacy_diagnostic_providers() -> tuple[DiagnosticProvider, ...]:
        return tuple(
            DiagnosticProvider(
                plugin_id=item.plugin_id,
                key=item.key,
                display_name=item.display_name,
            )
            for item in TRUSTED_SERIES
        )

    @staticmethod
    def _self_declared_diagnostic_name(contract: Any, *, plugin_id: str) -> str | None:
        if not isinstance(contract, dict):
            return None
        version = str(contract.get("version") or "")
        plugin_name = str(contract.get("plugin_name") or "").strip()
        capabilities = contract.get("capabilities")
        if not isinstance(capabilities, (list, tuple, set, frozenset)):
            return None
        normalized_capabilities = {
            str(capability)
            for capability in capabilities
            if isinstance(capability, str)
        }
        if (
            contract.get("name") != DIAGNOSTIC_CONTRACT_NAME
            or version.split(".", 1)[0] != DIAGNOSTIC_CONTRACT_MAJOR
            or contract.get("series_id") != DIAGNOSTIC_SERIES_ID
            or contract.get("plugin_id") != plugin_id
            or not _DIAGNOSTIC_PLUGIN_NAME.fullmatch(plugin_name)
            or not {"read_events", "clear_events"}.issubset(normalized_capabilities)
            or contract.get("storage") != "memory_only"
            or contract.get("astrbot_log_propagation") is not False
        ):
            return None
        return plugin_name

    async def _discover_diagnostic_provider(
        self, snapshot: Any
    ) -> DiagnosticProvider | None:
        plugin_id = str(
            getattr(snapshot, "name", "")
            or getattr(snapshot, "root_dir_name", "")
            or ""
        ).strip()
        repository = str(getattr(snapshot, "repo", "") or "").strip()
        if not bool(getattr(snapshot, "loaded", False)) or not (
            is_trusted_diagnostic_repository(plugin_id, repository)
        ):
            return None
        try:
            instance = await self._diagnostic_instance(plugin_id)
            declaration = (
                getattr(instance, "diagnostic_log_contract", None)
                if instance is not None
                else None
            )
            reader = (
                getattr(instance, "diagnostic_events", None)
                if instance is not None
                else None
            )
            clearer = (
                getattr(instance, "diagnostic_clear", None)
                if instance is not None
                else None
            )
            if not all(callable(value) for value in (declaration, reader, clearer)):
                return None
            contract = await self._diagnostic_call(declaration)
        except Exception:
            return None
        plugin_name = self._self_declared_diagnostic_name(contract, plugin_id=plugin_id)
        if plugin_name is None:
            return None
        display_name = self._diagnostic_text(
            getattr(snapshot, "display_name", "") or plugin_id,
        )
        return DiagnosticProvider(
            plugin_id=plugin_id,
            key=plugin_name,
            display_name=display_name or plugin_id,
            self_declared=True,
        )

    async def _diagnostic_providers(self) -> tuple[DiagnosticProvider, ...]:
        now = time.monotonic()
        cached = getattr(self, "_diagnostic_provider_cache", None)
        if (
            isinstance(cached, tuple)
            and len(cached) == 2
            and isinstance(cached[0], float)
            and now - cached[0] < DIAGNOSTIC_DISCOVERY_CACHE_SECONDS
        ):
            return cached[1]

        legacy = self._legacy_diagnostic_providers()
        known_ids = {
            identity
            for trusted in TRUSTED_SERIES
            for identity in trusted_plugin_identities(trusted)
        }
        try:
            snapshots = await self.adapter.snapshot_plugins()
        except Exception:
            providers = legacy
        else:
            candidates = [
                snapshot
                for snapshot in snapshots
                if str(
                    getattr(snapshot, "name", "")
                    or getattr(snapshot, "root_dir_name", "")
                    or ""
                ).strip()
                not in known_ids
            ][:64]
            discovered = await asyncio.gather(
                *(self._discover_diagnostic_provider(item) for item in candidates)
            )
            dynamic = sorted(
                (item for item in discovered if item is not None),
                key=lambda item: (item.key, item.plugin_id),
            )
            providers = legacy + tuple(dynamic)
        self._diagnostic_provider_cache = (now, providers)
        return providers

    async def _diagnostic_instance(self, plugin_id: str) -> Any | None:
        if plugin_id == PLUGIN_ID:
            return self
        getter = getattr(self.adapter, "get_plugin_instance", None)
        if not callable(getter):
            return None
        trusted = TRUSTED_BY_ID.get(plugin_id)
        identities = (
            trusted_plugin_identities(trusted) if trusted is not None else (plugin_id,)
        )
        last_error: Exception | None = None
        for identity in identities:
            try:
                value = getter(identity)
                instance = await value if inspect.isawaitable(value) else value
            except Exception as exc:
                last_error = exc
                continue
            if instance is not None:
                return instance
        if last_error is not None:
            raise last_error
        return None

    @staticmethod
    async def _diagnostic_call(callback: Any, /, *args: Any, **kwargs: Any) -> Any:
        if inspect.iscoroutinefunction(callback):
            pending = callback(*args, **kwargs)
        else:
            pending = asyncio.to_thread(callback, *args, **kwargs)
        value = await asyncio.wait_for(pending, timeout=DIAGNOSTIC_READ_TIMEOUT_SECONDS)
        if inspect.isawaitable(value):
            value = await asyncio.wait_for(
                value, timeout=DIAGNOSTIC_READ_TIMEOUT_SECONDS
            )
        return value

    async def _read_plugin_link_state(self, item: Any) -> dict[str, Any] | None:
        """读取成员声明的 series.diagnostics@1.1 当前状态（纯读，不产生事件）。"""
        try:
            instance = await self._diagnostic_instance(item.plugin_id)
        except Exception:
            return None
        if instance is None:
            return None
        reader = getattr(instance, "diagnostic_state", None)
        if not callable(reader):
            return None
        try:
            payload = await self._diagnostic_call(reader)
        except Exception:
            return None
        if not isinstance(payload, Mapping) or not isinstance(
            payload.get("links"), Mapping
        ):
            return None
        return {
            "plugin_id": item.plugin_id,
            "plugin_name": getattr(item, "display_name", None) or item.key,
            "payload": payload,
        }

    async def _read_plugin_diagnostics(
        self,
        item: Any,
        *,
        after_seq: int,
        limit: int,
        expected_stream_id: str = "",
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        member = {
            "plugin_id": item.plugin_id,
            "plugin_name": item.key,
            "display_name": item.display_name,
            "status": "missing",
            "next_seq": after_seq,
            "dropped_before": 0,
            "gap": False,
            "reset": False,
            "stream_id": "",
        }
        try:
            instance = await self._diagnostic_instance(item.plugin_id)
        except Exception as exc:
            member.update(status="lookup_failed", reason=type(exc).__name__)
            return member, []
        if instance is None:
            return member, []
        declaration = getattr(instance, "diagnostic_log_contract", None)
        reader = getattr(instance, "diagnostic_events", None)
        if not callable(declaration) or not callable(reader):
            member.update(status="unsupported", reason="CONTRACT_NOT_DECLARED")
            return member, []
        try:
            contract = await self._diagnostic_call(declaration)
            version = (
                str(contract.get("version") or "") if isinstance(contract, dict) else ""
            )
            if (
                not isinstance(contract, dict)
                or contract.get("name") != DIAGNOSTIC_CONTRACT_NAME
                or version.split(".", 1)[0] != DIAGNOSTIC_CONTRACT_MAJOR
                or (
                    bool(getattr(item, "self_declared", False))
                    and self._self_declared_diagnostic_name(
                        contract, plugin_id=item.plugin_id
                    )
                    != item.key
                )
            ):
                member.update(status="incompatible", reason="CONTRACT_INCOMPATIBLE")
                return member, []
            payload = await self._diagnostic_call(
                reader, after_seq=after_seq, limit=limit
            )
        except TimeoutError:
            member.update(status="timeout", reason="DIAGNOSTIC_READ_TIMEOUT")
            return member, []
        except Exception as exc:
            member.update(status="read_failed", reason=type(exc).__name__)
            return member, []
        if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            member.update(status="invalid", reason="INVALID_PAYLOAD")
            return member, []
        raw_stream_id = payload.get("stream_id", "")
        if raw_stream_id in (None, ""):
            stream_id = ""
        elif not isinstance(raw_stream_id, str) or not _DIAGNOSTIC_STREAM_ID.fullmatch(
            raw_stream_id
        ):
            member.update(status="invalid", reason="INVALID_STREAM_ID")
            return member, []
        else:
            stream_id = raw_stream_id
        try:
            next_seq = max(0, int(payload.get("next_seq", after_seq)))
            dropped_before = max(0, int(payload.get("dropped_before", 0)))
        except (TypeError, ValueError):
            member.update(status="invalid", reason="INVALID_CURSOR")
            return member, []
        has_more = bool(payload.get("has_more") or payload.get("truncated"))
        provider_status = payload.get("status", "ready")
        if provider_status in DIAGNOSTIC_PROVIDER_REASONS.values():
            reason = payload.get("reason")
            if (
                not isinstance(reason, str)
                or DIAGNOSTIC_PROVIDER_REASONS.get(reason) != provider_status
            ):
                member.update(status="invalid", reason="INVALID_PROVIDER_STATUS")
                return member, []
            member.update(
                status=provider_status,
                reason=reason,
                stream_id=stream_id,
                next_seq=next_seq,
                dropped_before=dropped_before,
                count=0,
            )
            return member, []
        if provider_status != "ready":
            member.update(status="invalid", reason="INVALID_PROVIDER_STATUS")
            return member, []
        reset = bool(
            (expected_stream_id and stream_id and expected_stream_id != stream_id)
            or next_seq < after_seq
        )
        if reset:
            try:
                payload = await self._diagnostic_call(reader, after_seq=0, limit=limit)
            except TimeoutError:
                member.update(status="timeout", reason="DIAGNOSTIC_READ_TIMEOUT")
                return member, []
            except Exception as exc:
                member.update(status="read_failed", reason=type(exc).__name__)
                return member, []
            if not isinstance(payload, dict) or not isinstance(
                payload.get("events"), list
            ):
                member.update(status="invalid", reason="INVALID_PAYLOAD")
                return member, []
            raw_stream_id = payload.get("stream_id", "")
            if raw_stream_id in (None, ""):
                stream_id = ""
            elif not isinstance(
                raw_stream_id, str
            ) or not _DIAGNOSTIC_STREAM_ID.fullmatch(raw_stream_id):
                member.update(status="invalid", reason="INVALID_STREAM_ID")
                return member, []
            else:
                stream_id = raw_stream_id
            try:
                next_seq = max(0, int(payload.get("next_seq", 0)))
                dropped_before = max(0, int(payload.get("dropped_before", 0)))
            except (TypeError, ValueError):
                member.update(status="invalid", reason="INVALID_CURSOR")
                return member, []
            has_more = bool(payload.get("has_more") or payload.get("truncated"))
        raw_events = payload["events"]
        if len(raw_events) > limit:
            # 提供方未声明截断，但连接器按 limit 截取会导致静默丢失：这里显式标记。
            has_more = True
        events = [
            normalized
            for raw_event in raw_events[:limit]
            if (
                normalized := self._normalize_diagnostic_event(
                    raw_event, plugin_id=item.plugin_id, plugin_name=item.key
                )
            )
        ]
        member.update(
            status="ready",
            stream_id=stream_id,
            next_seq=next_seq,
            dropped_before=dropped_before,
            gap=bool(not reset and after_seq < dropped_before),
            reset=reset,
            has_more=has_more,
            truncated=has_more,
            count=len(events),
        )
        return member, events

    async def _diagnostic_logs_core(
        self, data: dict[str, Any]
    ) -> tuple[dict[str, Any], int]:
        """诊断日志聚合内核：Page 与独立 WebUI 共用的唯一实现。"""
        cursors = data.get("cursors", {})
        if not isinstance(cursors, dict):
            return {"success": False, "error": "INVALID_DIAGNOSTIC_CURSORS"}, 400
        streams = data.get("streams", {})
        if not isinstance(streams, dict):
            return {"success": False, "error": "INVALID_DIAGNOSTIC_STREAMS"}, 400
        providers = await self._diagnostic_providers()
        try:
            limit = min(1000, max(1, int(data.get("limit", 1000))))
            normalized_cursors = {
                item.plugin_id: max(0, int(cursors.get(item.plugin_id, 0)))
                for item in providers
            }
        except (TypeError, ValueError):
            return {"success": False, "error": "INVALID_DIAGNOSTIC_CURSOR"}, 400
        normalized_streams: dict[str, str] = {}
        for item in providers:
            value = streams.get(item.plugin_id, "")
            if value in (None, ""):
                normalized_streams[item.plugin_id] = ""
            elif isinstance(value, str) and _DIAGNOSTIC_STREAM_ID.fullmatch(value):
                normalized_streams[item.plugin_id] = value
            else:
                return {"success": False, "error": "INVALID_DIAGNOSTIC_STREAM"}, 400
        rows = await asyncio.gather(
            *(
                self._read_plugin_diagnostics(
                    item,
                    after_seq=normalized_cursors[item.plugin_id],
                    limit=limit,
                    expected_stream_id=normalized_streams[item.plugin_id],
                )
                for item in providers
            )
        )
        link_contributions = await asyncio.gather(
            *(self._read_plugin_link_state(item) for item in providers)
        )
        link_health = aggregate_link_health(
            [item for item in link_contributions if item]
        )
        members = [row[0] for row in rows]
        order = {item.plugin_id: index for index, item in enumerate(providers)}
        events = [event for _, chunk in rows for event in chunk]
        events.sort(
            key=lambda event: (
                str(event.get("timestamp") or ""),
                order.get(str(event.get("plugin_id") or ""), len(order)),
                int(event.get("seq") or 0),
            )
        )
        return {
            "success": True,
            "contract": "series.diagnostics.aggregate@1.0",
            "events": events,
            "members": members,
            "count": len(events),
            # 联动健康：成员 diagnostic_state() 的只读合并（事件流仍只做历史）
            "link_health": link_health,
        }, 200

    async def _pages_diagnostic_logs(self):
        data = await self._request_json()
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return json_response(
                {"success": False, "error": "INVALID_JSON_PAYLOAD"}, status=400
            )
        payload, status = await self._diagnostic_logs_core(data)
        if status != 200:
            return json_response(payload, status=status)
        return json_response(payload)

    async def _diagnostic_clear_core(
        self, data: dict[str, Any]
    ) -> tuple[dict[str, Any], int]:
        """诊断清空内核：Page 与独立 WebUI 共用的唯一实现。"""
        if (
            not isinstance(data, dict)
            or not set(data).issubset({"confirm", "plugin_ids"})
            or data.get("confirm") is not True
        ):
            return {"success": False, "error": "CONFIRMATION_REQUIRED"}, 400
        providers = await self._diagnostic_providers()
        provider_by_id = {item.plugin_id: item for item in providers}
        requested = data.get("plugin_ids")
        if requested is None:
            selected = [item.plugin_id for item in providers]
        elif isinstance(requested, list) and all(
            isinstance(item, str) for item in requested
        ):
            selected = list(dict.fromkeys(requested))
        else:
            return {"success": False, "error": "INVALID_PLUGIN_IDS"}, 400
        unknown = [
            plugin_id for plugin_id in selected if plugin_id not in provider_by_id
        ]
        if unknown:
            return {"success": False, "error": "PLUGIN_NOT_TRUSTED"}, 403
        cleared: list[str] = []
        unavailable: list[str] = []
        for plugin_id in selected:
            try:
                instance = await self._diagnostic_instance(plugin_id)
                clearer = (
                    getattr(instance, "diagnostic_clear", None)
                    if instance is not None
                    else None
                )
                if not callable(clearer):
                    unavailable.append(plugin_id)
                    continue
                await self._diagnostic_call(clearer)
                cleared.append(plugin_id)
            except Exception:
                unavailable.append(plugin_id)
        return {
            "success": True,
            "cleared": cleared,
            "unavailable": unavailable,
        }, 200

    async def _pages_clear_diagnostic_logs(self):
        data = await self._request_json()
        payload, status = await self._diagnostic_clear_core(
            data if isinstance(data, dict) else data
        )
        if status != 200:
            return json_response(payload, status=status)
        return json_response(payload)

    def _webui_auth_service(self) -> WebUIAuth:
        service = getattr(self, "webui_auth", None)
        if isinstance(service, WebUIAuth):
            return service
        store = getattr(self, "store", None)
        if store is None:
            raise RuntimeError("WEBUI_AUTH_UNAVAILABLE")
        service = WebUIAuth(store)
        self.webui_auth = service
        return service

    @staticmethod
    def _webui_cookie(name: str = "nx_update_manager_session") -> str | None:
        try:
            cookies = getattr(request, "cookies", None) if request is not None else None
        except RuntimeError:
            return None
        if cookies is None:
            return None
        try:
            value = cookies.get(name)
        except AttributeError:
            return None
        return value if isinstance(value, str) else None

    @staticmethod
    def _webui_response(
        payload: dict[str, Any],
        *,
        status: int = 200,
        session_token: str | None = None,
        clear_session: bool = False,
    ):
        response = json_response(payload, status=status)
        response_obj = response[0] if isinstance(response, tuple) else response
        setter = getattr(response_obj, "set_cookie", None)
        if callable(setter):
            if session_token:
                setter(
                    "nx_update_manager_session",
                    session_token,
                    httponly=True,
                    samesite="Strict",
                    secure=False,
                    max_age=8 * 60 * 60,
                    path="/",
                )
            elif clear_session:
                setter(
                    "nx_update_manager_session",
                    "",
                    httponly=True,
                    samesite="Strict",
                    secure=False,
                    max_age=0,
                    expires=0,
                    path="/",
                )
        return response

    async def _pages_webui_admins(self):
        return json_response(
            {"success": True, "admins": self._webui_auth_service().list_admins()}
        )

    async def _pages_webui_admin_create(self):
        data = await self._request_json()
        if not isinstance(data, dict) or set(data) != {"username", "password", "role"}:
            return json_response(
                {"success": False, "error": "INVALID_JSON_PAYLOAD"}, status=400
            )
        try:
            admin = self._webui_auth_service().create_admin(
                data["username"], data["password"], data["role"]
            )
        except WebUIAuthError as exc:
            return json_response({"success": False, "error": str(exc)}, status=400)
        return json_response({"success": True, "admin": admin})

    async def _pages_webui_admin_update(self):
        data = await self._request_json()
        if not isinstance(data, dict) or "admin_id" not in data:
            return json_response(
                {"success": False, "error": "INVALID_JSON_PAYLOAD"}, status=400
            )
        allowed = {"admin_id", "password", "role", "enabled"}
        if set(data) - allowed or len(set(data) & (allowed - {"admin_id"})) == 0:
            return json_response(
                {"success": False, "error": "INVALID_JSON_PAYLOAD"}, status=400
            )
        try:
            admin = self._webui_auth_service().change_admin(
                data["admin_id"],
                password=data.get("password"),
                role=data.get("role"),
                enabled=data.get("enabled"),
            )
        except WebUIAuthError as exc:
            return json_response({"success": False, "error": str(exc)}, status=400)
        return json_response({"success": True, "admin": admin})

    async def _pages_webui_login(self):
        data = await self._request_json()
        if not isinstance(data, dict) or set(data) != {"username", "password"}:
            return self._webui_response(
                {"success": False, "error": "INVALID_JSON_PAYLOAD"}, status=400
            )
        try:
            session = self._webui_auth_service().authenticate(
                data["username"], data["password"]
            )
        except WebUIAuthError as exc:
            return self._webui_response(
                {"success": False, "error": str(exc)}, status=401
            )
        return self._webui_response(
            {
                "success": True,
                "session": {
                    "username": session.username,
                    "role": session.role,
                },
            },
            session_token=session.token,
        )

    async def _pages_webui_logout(self):
        service = self._webui_auth_service()
        service.revoke(self._webui_cookie())
        return self._webui_response({"success": True}, clear_session=True)

    def _webui_current_session(self):
        return self._webui_auth_service().session(self._webui_cookie())

    async def _pages_webui_session(self):
        session = self._webui_current_session()
        if session is None:
            return json_response(
                {
                    "success": True,
                    "authenticated": False,
                    "configured": self._webui_auth_service().has_enabled_admin(),
                }
            )
        return json_response(
            {
                "success": True,
                "authenticated": True,
                "configured": True,
                "session": {"username": session.username, "role": session.role},
            }
        )

    async def _webui_modules_payload(self) -> dict[str, Any]:
        items = await self.catalog.scan()
        trusted_ids = set(TRUSTED_BY_ID)
        version_state = self.store.read("webui-version-state.json", {})
        state_items = (
            version_state.get("items", {}) if isinstance(version_state, dict) else {}
        )
        if not isinstance(state_items, dict):
            state_items = {}
        checked_at = (
            str(version_state.get("checked_at") or "")
            if isinstance(version_state, dict)
            else ""
        )
        modules = []
        seen: set[str] = set()
        for item in items:
            # The operations center manages the fixed Ningxin-Suxi registry only.
            # Repository ownership and a diagnostic contract are insufficient to
            # grant lifecycle controls to an arbitrary plugin.
            if item.plugin_id not in trusted_ids:
                continue
            trusted = TRUSTED_BY_ID.get(item.plugin_id)
            canonical_id = trusted.plugin_id if trusted else item.plugin_id
            if canonical_id in seen:
                continue
            seen.add(canonical_id)
            contract_info = await self._webui_module_contracts(
                item.plugin_id, canonical_id
            )
            per_state = state_items.get(canonical_id)
            per_state = per_state if isinstance(per_state, dict) else {}
            modules.append(
                {
                    "plugin_id": canonical_id,
                    "display_name": trusted.display_name
                    if trusted
                    else item.display_name or item.plugin_id,
                    "version": item.current_version,
                    "activated": bool(item.activated),
                    "loaded": bool(item.loaded),
                    "eligible": bool(item.eligible),
                    **contract_info,
                    "status": "normal" if item.activated and item.loaded else "offline",
                    "update_available": bool(per_state.get("update_available")),
                    "version_status": str(
                        per_state.get("version_status") or "not_checked"
                    ),
                    "latest_version": str(per_state.get("latest_version") or ""),
                    "local_commit": per_state.get("local_commit"),
                    "remote_commit": per_state.get("remote_commit"),
                    "commit_status": str(per_state.get("commit_status") or "unknown"),
                    "commit_source": str(per_state.get("commit_source") or "none"),
                    "commit_reason": str(per_state.get("commit_reason") or "unknown"),
                    "check_reason": str(per_state.get("check_reason") or "unknown"),
                    "versions_checked_at": checked_at,
                }
            )
        for trusted in TRUSTED_SERIES:
            plugin_id = trusted.plugin_id
            if plugin_id == "astrbot_plugin_orchestration_hub":
                continue
            if plugin_id in seen:
                continue
            seen.add(plugin_id)
            per_state = state_items.get(plugin_id)
            per_state = per_state if isinstance(per_state, dict) else {}
            modules.append(
                {
                    "plugin_id": plugin_id,
                    "display_name": trusted.display_name,
                    "version": "",
                    "activated": False,
                    "loaded": False,
                    "eligible": False,
                    "contracts": 0,
                    "contract_source": "unavailable",
                    "contract_details": {
                        "diagnostics": False,
                        "control": False,
                        "webui": False,
                        "webui_panels": 0,
                        "runtime": False,
                        "model_router": False,
                        "module": None,
                        "standalone": None,
                    },
                    "status": "not_installed",
                    "update_available": False,
                    "version_status": "not_checked",
                    "latest_version": str(per_state.get("latest_version") or ""),
                    "local_commit": per_state.get("local_commit"),
                    "remote_commit": per_state.get("remote_commit"),
                    "commit_status": str(per_state.get("commit_status") or "unknown"),
                    "commit_source": str(per_state.get("commit_source") or "none"),
                    "commit_reason": str(per_state.get("commit_reason") or "unknown"),
                    "check_reason": str(per_state.get("check_reason") or "unknown"),
                    "versions_checked_at": checked_at,
                }
            )
        return {
            "source": "trusted_registry",
            "modules": modules,
        }

    async def _pages_webui_modules(self):
        if self._webui_current_session() is None:
            return json_response(
                {"success": False, "error": "AUTH_REQUIRED"}, status=401
            )
        return json_response({"success": True, **await self._webui_modules_payload()})

    async def _webui_module_contracts(
        self, runtime_id: str, canonical_id: str
    ) -> dict[str, Any]:
        """Count only explicit, read-only contract declarations from a module.

        The control center must not invent a capability count or inspect arbitrary
        attributes.  The two declarations are intentionally narrow and already
        used by the diagnostics/runtime integrations.
        """
        getter = getattr(self.adapter, "get_plugin_instance", None)
        if not callable(getter):
            return {"contracts": 0, "contract_source": "unavailable"}
        instance = None
        for plugin_id in dict.fromkeys((runtime_id, canonical_id)):
            try:
                instance = getter(plugin_id)
                if inspect.isawaitable(instance):
                    instance = await instance
            except Exception:
                instance = None
            if instance is not None:
                break
        if instance is None:
            return {"contracts": 0, "contract_source": "unavailable"}
        count = 0
        details = {
            "diagnostics": False,
            "control": False,
            "webui": False,
            "webui_panels": 0,
            "runtime": False,
            "model_router": False,
            "module": None,
            "standalone": None,
        }
        contract_methods = {
            "diagnostic_log_contract": "series.diagnostics",
            "series_control_contract": "series.control",
            "webui_panels_contract": "series.webui",
            "series_module_contract": "series.module",
            "series_runtime_contract": "update_manager.series_runtime",
            "series_model_router_contract": "series.model_router",
        }
        identities = {runtime_id, canonical_id}
        for method_name, expected_name in contract_methods.items():
            declaration = getattr(instance, method_name, None)
            if not callable(declaration):
                continue
            try:
                value = declaration()
                if inspect.isawaitable(value):
                    value = await value
            except Exception:
                continue
            if not isinstance(value, dict):
                continue
            raw_name = value.get("name")
            if not isinstance(raw_name, str):
                continue
            name, separator, suffix = raw_name.partition("@")
            if name != expected_name:
                continue
            version = value.get("version")
            if separator and (not suffix or version != suffix):
                continue
            # Actual shared contracts include qualified and bare names. An
            # explicit contradictory module identity is never counted.
            declared_id = value.get("plugin_id")
            declared_series = value.get("series_id")
            if declared_id is not None and (not isinstance(declared_id, str) or declared_id not in identities):
                continue
            if declared_series is not None and declared_series != DIAGNOSTIC_SERIES_ID:
                continue
            if name == "series.module":
                if declared_id not in identities or declared_series != DIAGNOSTIC_SERIES_ID:
                    continue
                module = _normalize_module_contract({**value, "name": "series.module@1.0"})
                if module is not None:
                    count += 1
                    details["module"] = module
                    if details["standalone"] is None:
                        details["standalone"] = module["standalone"]
                continue
            if name == "series.webui":
                # v1 and v2 both exist in the actual series. The legacy bare
                # declaration with no version remains read-only summary compatible.
                major = version.split(".", 1)[0] if isinstance(version, str) else ""
                if not (major in {"1", "2"} or (not separator and version in (None, ""))):
                    continue
                count += 1
                details["webui"] = True
                details["webui_version"] = version or "legacy"
                panels = value.get("panels")
                if isinstance(panels, (list, tuple)):
                    details["webui_panels"] = len(panels)
                standalone = value.get("standalone")
                if isinstance(standalone, dict):
                    details["standalone"] = {
                        "available": bool(standalone.get("available")),
                        "entry": str(standalone.get("entry") or ""),
                        "pages": [str(item) for item in standalone.get("pages", []) if isinstance(item, str)]
                        if isinstance(standalone.get("pages"), (list, tuple))
                        else [],
                    }
                continue
            if isinstance(version, str) and version.split(".", 1)[0] == "1":
                count += 1
                if name == "series.diagnostics":
                    details["diagnostics"] = True
                elif name == "series.control":
                    details["control"] = True
                elif name == "series.model_router":
                    details["model_router"] = True
                elif name == "update_manager.series_runtime":
                    details["runtime"] = True
        return {
            "contracts": count,
            "contract_source": "self_declared" if count else "unavailable",
            "contract_details": details,
        }

    async def _webui_diagnostics_payload(self) -> dict[str, Any]:
        providers = await self._diagnostic_providers()
        return {
            "providers": [
                {
                    "plugin_id": item.plugin_id,
                    "display_name": item.display_name,
                    "status": "ready" if item.self_declared else "available",
                }
                for item in providers
            ]
        }

    async def _pages_webui_diagnostics(self):
        if self._webui_current_session() is None:
            return json_response(
                {"success": False, "error": "AUTH_REQUIRED"}, status=401
            )
        return json_response(
            {"success": True, **await self._webui_diagnostics_payload()}
        )

    async def _pages_webui_url(self):
        server = getattr(self, "webui_server", None)
        # Expose the configured endpoint even before the listener starts.
        preview = server or self._new_webui_server()
        request_host = self._webui_request_host(preview)
        public_url_configured = bool(getattr(preview, "public_url", ""))
        return json_response(
            {
                "success": True,
                "enabled": bool(server is not None),
                "configured_enabled": self._get_bool("webui_enabled", True),
                "ready": bool(server is not None and server.started),
                "host": preview.host,
                "port": preview.port,
                "url": preview.url_for_host(request_host),
                "public_url_configured": public_url_configured,
                "url_warning": "" if public_url_configured else "PUBLIC_URL_NOT_CONFIGURED",
            }
        )

    @staticmethod
    def _request_hostname() -> str:
        """Read the dashboard host across AstrBot web-request adapters."""
        try:
            raw_host = str(getattr(request, "host", "") or "")
            if not raw_host:
                headers = getattr(request, "headers", None)
                if headers is not None:
                    try:
                        raw_host = str(headers.get("Host", "") or "")
                    except (AttributeError, TypeError):
                        raw_host = ""
            if not raw_host:
                url = getattr(request, "url", None)
                raw_host = str(getattr(url, "netloc", "") or "")
                if not raw_host:
                    raw_host = str(getattr(url, "host", "") or "")
        except (RuntimeError, AttributeError):
            raw_host = ""
        # 只取请求 hostname，避免把查询串、用户名或外部 URL 拼入跳转地址。
        return urlsplit(f"//{raw_host}").hostname or ""

    @classmethod
    def _webui_request_host(cls, server: Any) -> str:
        if server is None or getattr(server, "host", "") not in {"0.0.0.0", "::"}:
            return ""
        return cls._request_hostname()

    async def _pages_webui_start(self):
        starter = getattr(self, "_start_webui_from_page", None)
        if not callable(starter):
            return json_response(
                {"success": False, "error": "WEBUI_UNAVAILABLE"}, status=503
            )
        try:
            server = await starter(self._request_hostname())
        except Exception as exc:
            diagnostic_operation(
                "page",
                "webui.start",
                "独立 WebUI 启动",
                emit_start=False,
            ).fail(exc, summary="独立 WebUI 启动失败")
            return json_response(
                {"success": False, "error": "WEBUI_START_FAILED"}, status=503
            )
        request_host = self._webui_request_host(server)
        public_url_configured = bool(getattr(server, "public_url", ""))
        return json_response(
            {
                "success": True,
                "enabled": True,
                "configured_enabled": True,
                "ready": bool(server.started),
                "host": server.host,
                "port": server.port,
                "url": server.url_for_host(request_host),
                "public_url_configured": public_url_configured,
                "url_warning": "" if public_url_configured else "PUBLIC_URL_NOT_CONFIGURED",
            }
        )

    async def _request_json(self) -> Any:
        if request is None:
            return None
        try:
            json_reader = getattr(request, "json", None)
        except RuntimeError:
            return None
        if callable(json_reader):
            value = json_reader(default={})
        else:
            get_json = getattr(request, "get_json", None)
            if not callable(get_json):
                return None
            value = get_json(force=True)
        if inspect.isawaitable(value):
            value = await value
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return None
        return value

    async def _save_config_core(
        self, data: dict[str, Any]
    ) -> tuple[dict[str, Any], int]:
        """配置保存内核：schema 校验 + 双层持久化 + 运行时应用 + 调度重建。

        Page 与独立 WebUI 共用，保证两条入口的校验与副作用完全一致。
        """
        schema = self._schema()
        changes: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for key, value in data.items():
            if key not in schema:
                errors[key] = "UNKNOWN_FIELD"
                continue
            if key in READ_ONLY_KEYS:
                errors[key] = "RESTART_ONLY_FIELD"
                continue
            if key in SENSITIVE_KEYS and value in (None, "", "********"):
                continue
            try:
                changes[key] = self._coerce_page_value(key, value, schema[key])
                if PagesAPIMixin._is_model_routing_field(key, schema[key]):
                    changes[key] = normalize_routes(changes[key])
                if key == "webui_port":
                    port = int(changes[key])
                    if port < 1 or port > 65535:
                        raise ValueError("port out of range")
                    changes[key] = port
                if key == "webui_public_url":
                    raw_url = str(changes[key] or "").strip().rstrip("/")
                    if raw_url:
                        parsed = urlsplit(raw_url)
                        if (
                            parsed.scheme.lower() not in {"http", "https"}
                            or not parsed.hostname
                            or parsed.username
                            or parsed.password
                            or parsed.query
                            or parsed.fragment
                            or parsed.path not in {"", "/"}
                        ):
                            raise ValueError("public url must be an http(s) origin")
                        parsed.port  # 触发非法端口校验
                        changes[key] = f"{parsed.scheme.lower()}://{parsed.netloc}"
                    else:
                        changes[key] = ""
            except (TypeError, ValueError):
                errors[key] = "INVALID_VALUE"
        if errors:
            return (
                {"success": False, "error": "VALIDATION_FAILED", "fields": errors},
                400,
            )

        updated_overrides = {**self._config_overrides, **changes}
        try:
            self.store.write("manager-config.json", updated_overrides)
        except Exception as exc:
            return (
                {
                    "success": False,
                    "error": "CONFIG_PERSIST_FAILED",
                    "detail": str(exc) or type(exc).__name__,
                },
                500,
            )

        self._config_overrides = updated_overrides
        native_saved = False
        if self._native_config is not None:
            try:
                self._native_config.update(changes)
                self._native_config.save_config()
                native_saved = True
            except Exception:
                native_saved = False
        try:
            self._apply_page_runtime_config()
        except Exception as exc:
            return (
                {
                    "success": False,
                    "error": "CONFIG_APPLY_FAILED",
                    "detail": str(exc) or type(exc).__name__,
                    "persisted": {"local": True, "native": native_saved},
                },
                500,
            )

        if any(str(key).startswith("auto_backup_") for key in changes):
            refresh = getattr(self, "_refresh_backup_schedule", None)
            if callable(refresh):
                await refresh()

        schedule_updated = False
        if {"enabled", "auto_update_enabled"} & changes.keys():
            try:
                if self.enabled and self.auto_update_enabled:
                    await self.scheduler.rebuild()
                else:
                    await self.scheduler.remove_job()
                schedule_updated = True
            except Exception as exc:
                return (
                    {
                        "success": False,
                        "error": "SCHEDULE_UPDATE_FAILED",
                        "detail": str(exc) or type(exc).__name__,
                        "config": self._public_config(),
                        "persisted": {"local": True, "native": native_saved},
                    },
                    500,
                )
        restart_required = bool(
            {"webui_host", "webui_port", "webui_public_url"} & changes.keys()
        )
        return {
            "success": True,
            "config": self._public_config(),
            "persisted": {"local": True, "native": native_saved},
            "schedule_updated": schedule_updated,
            "restart_required": restart_required,
        }, 200

    async def _pages_save_config(self):
        data = await self._request_json()
        if not isinstance(data, dict):
            return json_response(
                {"success": False, "error": "INVALID_JSON_PAYLOAD"}, status=400
            )
        payload, status = await self._save_config_core(data)
        if status != 200:
            return json_response(payload, status=status)
        return json_response(payload)

    # ------------------------------------------------------------ 镜像加速

    def _mirror_benchmark_timeout(self) -> float:
        """单站测速的墙钟预算；非法值回落到默认，避免页面长时间转圈。"""
        return normalize_benchmark_timeout(
            self._get(
                "mirror_benchmark_timeout_seconds",
                DEFAULT_BENCHMARK_TIMEOUT_SECONDS,
            ),
            default=DEFAULT_BENCHMARK_TIMEOUT_SECONDS,
        )

    def _mirror_payload(self) -> dict[str, Any]:
        """镜像候选快照：内置站、自定义站、当前选中项与测速预算。"""
        custom = parse_mirror_candidates(self._get("github_mirror_candidates", ""))
        selected = resolve_mirror(self._get("github_mirror", ""))
        candidates = available_mirrors(custom)
        # 选中项可能来自历史配置且已不在候选里，仍要在列表中可见并保持勾选。
        if selected and selected not in candidates:
            candidates = candidates + (selected,)
        return {
            "success": True,
            "selected": selected,
            "direct": selected is None,
            "builtin": list(BUILTIN_MIRRORS),
            "custom": list(custom),
            "candidates": [
                {
                    "url": url,
                    "builtin": url in BUILTIN_MIRRORS,
                    "selected": url == selected,
                }
                for url in candidates
            ],
            "probe_url": BENCHMARK_PROBE_URL,
            "benchmark_timeout_seconds": self._mirror_benchmark_timeout(),
        }

    async def _pages_mirrors(self):
        return json_response(self._mirror_payload())

    async def _benchmark_mirrors_core(
        self, data: dict[str, Any] | None
    ) -> tuple[dict[str, Any], int]:
        """并发测速候选加速站；单站失败只标记该站不可用，绝不抛栈。"""
        requested = data.get("mirrors") if isinstance(data, dict) else None
        if requested is None:
            targets = tuple(
                item["url"] for item in self._mirror_payload()["candidates"]
            )
        elif isinstance(requested, list):
            targets = parse_mirror_candidates(requested)
        else:
            return {"success": False, "error": "INVALID_FIELD_TYPE:mirrors"}, 400
        timeout_seconds = self._mirror_benchmark_timeout()

        async def measure(mirror: str) -> dict[str, Any]:
            probe_url = apply_mirror(BENCHMARK_PROBE_URL, mirror)
            available, latency_ms, error = await self.registry.probe_latency(
                probe_url, timeout_seconds=timeout_seconds
            )
            return {
                "url": mirror,
                "available": available,
                "latency_ms": latency_ms,
                "error": error,
            }

        results = await bounded_gather(
            [partial(measure, mirror) for mirror in targets],
            limit=self._version_check_concurrency(),
        )
        return {
            "success": True,
            "results": results,
            "probe_url": BENCHMARK_PROBE_URL,
            "benchmark_timeout_seconds": timeout_seconds,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }, 200

    async def _pages_benchmark_mirrors(self):
        payload, status = await self._benchmark_mirrors_core(await self._request_json())
        return json_response(payload, status=status)

    async def _rule_payload(self, rule: UpdateRule | None = None) -> dict[str, Any]:
        current = rule or self.scheduler.load()
        catalog = await self.catalog.scan()
        selectable = [
            {
                "plugin_id": item.plugin_id,
                "display_name": item.display_name or item.plugin_id,
                "version": item.current_version,
            }
            for item in catalog
            if item.plugin_id != PLUGIN_ID and item.eligible and item.loaded
        ]
        next_run = self.scheduler.next_run(current)
        return {
            "success": True,
            "rule": current.to_dict(),
            "next_run": next_run.isoformat() if next_run else None,
            "global": {
                "enabled": self.enabled,
                "auto_update_enabled": self.auto_update_enabled,
                "effective": self.enabled
                and self.auto_update_enabled
                and current.enabled,
            },
            "catalog": selectable,
            "policy_note": "CHECK_ONLY_WILL_NOT_UPDATE"
            if current.policy == "check_only"
            else None,
        }

    async def _pages_get_rule(self):
        try:
            return json_response(await self._rule_payload())
        except (RuleValidationError, TypeError) as exc:
            return json_response(
                {
                    "success": False,
                    "error": "RULE_LOAD_FAILED",
                    "detail": str(exc) or type(exc).__name__,
                },
                status=500,
            )

    @staticmethod
    def _coerce_rule_changes(data: dict[str, Any]) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        bool_keys = {"enabled", "prerelease"}
        int_keys = {
            "jitter_minutes",
            "minimum_release_age_hours",
            "misfire_grace_minutes",
        }
        string_keys = {"local_time", "timezone", "policy", "on_failure"}
        for key, value in data.items():
            if key == "expected_revision":
                continue
            if key in bool_keys:
                if not isinstance(value, bool):
                    raise RuleValidationError(f"INVALID_FIELD_TYPE:{key}")
                changes[key] = value
            elif key in int_keys:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise RuleValidationError(f"INVALID_FIELD_TYPE:{key}")
                changes[key] = value
            elif key in string_keys:
                if not isinstance(value, str):
                    raise RuleValidationError(f"INVALID_FIELD_TYPE:{key}")
                changes[key] = value
            elif key == "plugin_ids":
                if not isinstance(value, list) or any(
                    not isinstance(plugin_id, str) for plugin_id in value
                ):
                    raise RuleValidationError("INVALID_FIELD_TYPE:plugin_ids")
                changes[key] = tuple(dict.fromkeys(value))
        return changes

    async def _save_rule_core(
        self, data: dict[str, Any] | None
    ) -> tuple[dict[str, Any], int]:
        """Page 与独立 WebUI 共用的每日规则保存内核。"""
        if not isinstance(data, dict):
            return {"success": False, "error": "INVALID_JSON_PAYLOAD"}, 400
        allowed = RULE_WRITABLE_KEYS | {"expected_revision"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            return {
                "success": False,
                "error": "UNKNOWN_RULE_FIELDS",
                "fields": unknown,
            }, 400
        expected_revision = data.get("expected_revision")
        if isinstance(expected_revision, bool) or not isinstance(
            expected_revision, int
        ):
            return {"success": False, "error": "EXPECTED_REVISION_REQUIRED"}, 400
        try:
            current = self.scheduler.load()
            changes = self._coerce_rule_changes(data)
            candidate = replace(current, **changes)
            selected = set(candidate.plugin_ids)
            catalog = {item.plugin_id: item for item in await self.catalog.scan()}
            if PLUGIN_ID in selected:
                raise RuleValidationError("SELF_RULE_TARGET_BLOCKED")
            invalid = sorted(
                plugin_id
                for plugin_id in selected
                if plugin_id not in catalog
                or not catalog[plugin_id].eligible
                or not catalog[plugin_id].loaded
            )
            if invalid:
                raise RuleValidationError(
                    "PLUGIN_NOT_CURRENTLY_ELIGIBLE_OR_LOADED:" + ",".join(invalid)
                )
            saved = self.scheduler.save(candidate, expected_revision=expected_revision)
            if self.enabled and self.auto_update_enabled and saved.enabled:
                await self.scheduler.rebuild()
                schedule_action = "rebuilt"
            else:
                await self.scheduler.remove_job()
                schedule_action = "removed"
            payload = await self._rule_payload(saved)
            payload["schedule_action"] = schedule_action
            return payload, 200
        except RuleConflictError as exc:
            return {
                "success": False,
                "error": "RULE_REVISION_CONFLICT",
                "detail": str(exc),
                "current_revision": self.scheduler.load().revision,
            }, 409
        except RuleValidationError as exc:
            return {
                "success": False,
                "error": str(exc).split(":", 1)[0],
                "detail": str(exc),
            }, 400
        except Exception as exc:
            return {
                "success": False,
                "error": "RULE_SAVE_OR_SCHEDULE_FAILED",
                "detail": str(exc) or type(exc).__name__,
            }, 500

    async def _pages_save_rule(self):
        payload, status = await self._save_rule_core(await self._request_json())
        return json_response(payload, status=status)

    @staticmethod
    def _coerce_page_value(key: str, value: Any, field: dict[str, Any]) -> Any:
        kind = field.get("type")
        if kind == "bool":
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and value.lower() in {"true", "false"}:
                return value.lower() == "true"
            raise ValueError(key)
        if kind == "int":
            value = int(value)
            if value < 0:
                raise ValueError(key)
            return value
        if kind == "float":
            value = float(value)
            if value < 0:
                raise ValueError(key)
            return value
        if kind == "string":
            value = str(value)
            options = field.get("options")
            if options and value not in options:
                raise ValueError(key)
            if key == "auto_backup_local_time":
                try:
                    return validate_local_time(value)
                except BackupScheduleError as exc:
                    raise ValueError(key) from exc
            if key == "auto_backup_timezone":
                try:
                    return validate_timezone(value)
                except BackupScheduleError as exc:
                    raise ValueError(key) from exc
            if key == "auto_backup_dir":
                text = str(value or "").strip()
                if not text:
                    return ""
                check = validate_backup_dir(text)
                if not check.get("ok"):
                    raise ValueError(key)
                return str(check.get("path") or "")
            if key == "github_mirror" and value.strip():
                # 选中的加速站必须是合法 https 前缀，保存即拒绝而不是静默回直连。
                normalized = normalize_mirror(value)
                if normalized is None:
                    raise ValueError(key)
                return normalized
            return value
        if PagesAPIMixin._is_model_routing_field(key, field):
            normalized = normalize_routes(value)
            if not isinstance(value, dict):
                raise ValueError(key)
            for route in value.values():
                if not isinstance(route, dict):
                    raise ValueError(key)
                if set(route) - {"provider_id", "model", "voice"}:
                    raise ValueError(key)
            return normalized
        raise TypeError(key)

    def _apply_page_runtime_config(self) -> None:
        self.enabled = self._get_bool("enabled", True)
        self.auto_update_enabled = self._get_bool("auto_update_enabled", False)
        self.planner.ttl_seconds = int(self._get("plan_ttl_seconds", 900))
        self.registry.timeout = type(self.registry.timeout)(
            total=int(self._get("network_timeout_seconds", 15))
        )
        self.registry.cache_ttl = int(
            self._get("cache_ttl_seconds", DEFAULT_CACHE_TTL_SECONDS)
        )
        self.registry.raw_timeout_seconds = max(
            1.0,
            float(self._get("raw_timeout_seconds", DEFAULT_RAW_TIMEOUT_SECONDS)),
        )
        self.registry.proxy = normalize_optional_setting(self._get("proxy", ""))
        self.registry.token = normalize_optional_setting(self._get("github_token", ""))
        # 镜像热应用：改完立即生效，非法或留空一律回到直连。
        self.registry.mirror = resolve_mirror(self._get("github_mirror", ""))
        self.transaction.health.stability_seconds = max(
            0.0, float(self._get("health_stability_seconds", 2.0))
        )
        self._apply_log_level(str(self._get("log_level", "INFO")))

    @staticmethod
    def _clean_commit(value: Any) -> str | None:
        if value is None:
            return None
        candidate = str(value).strip()
        return candidate.lower() if _COMMIT_SHA.fullmatch(candidate) else None

    def _installed_commit_records(self) -> dict[str, dict[str, Any]]:
        raw = self.store.read(INSTALLED_COMMITS_FILE, {})
        if not isinstance(raw, dict):
            return {}
        items = raw.get("items", raw)
        if not isinstance(items, dict):
            return {}
        return {
            str(plugin_id): dict(record)
            for plugin_id, record in items.items()
            if isinstance(record, dict)
        }

    def _persisted_installed_commit(self, plugin_id: str) -> str | None:
        records = self._installed_commit_records()
        identities = [str(plugin_id)]
        trusted = TRUSTED_BY_ID.get(str(plugin_id))
        if trusted is not None and trusted.plugin_id not in identities:
            identities.append(trusted.plugin_id)
        for identity in identities:
            record = records.get(identity)
            if not isinstance(record, dict):
                continue
            commit = self._clean_commit(record.get("commit"))
            if commit:
                return commit
        return None

    def _remember_installed_commit(
        self,
        plugin_id: str,
        commit: Any,
        *,
        source_url: str = "",
    ) -> str | None:
        clean = self._clean_commit(commit)
        if not plugin_id or clean is None:
            return None
        items = self._installed_commit_records()
        items[str(plugin_id)] = {
            "commit": clean,
            "source_url": str(source_url or ""),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
        self.store.write(
            INSTALLED_COMMITS_FILE,
            {"schema_version": 1, "items": items},
        )
        return clean

    def _forget_installed_commit(self, plugin_id: str) -> None:
        items = self._installed_commit_records()
        identities = [str(plugin_id)]
        trusted = TRUSTED_BY_ID.get(str(plugin_id))
        if trusted is not None and trusted.plugin_id not in identities:
            identities.append(trusted.plugin_id)
        changed = False
        for identity in identities:
            if items.pop(identity, None) is not None:
                changed = True
        if changed:
            self.store.write(
                INSTALLED_COMMITS_FILE,
                {"schema_version": 1, "items": items},
            )

    def _set_installed_commit_after_mutation(
        self,
        plugin_id: str,
        commit: Any,
        *,
        source_url: str = "",
    ) -> str | None:
        """成功写入后记录新 commit；未知 commit 时清除旧记录避免误报最新。"""
        clean = self._clean_commit(commit)
        if clean is None:
            self._forget_installed_commit(plugin_id)
            return None
        return self._remember_installed_commit(
            plugin_id, clean, source_url=source_url
        )

    @staticmethod
    def _candidate_installed_commit(candidate: Any) -> str | None:
        evidence = getattr(candidate, "evidence", {}) or {}
        return (
            PagesAPIMixin._clean_commit(getattr(candidate, "commit", None))
            or PagesAPIMixin._clean_commit(evidence.get("installed_commit"))
        )

    async def _installed_commit_for_mutation(
        self,
        plugin_id: str,
        source_url: str,
        snapshot: Any,
        *,
        candidate: Any = None,
    ) -> str | None:
        """更新成功后尽量解析真实安装 commit；解析不到时以 None 清除旧记录。"""
        commit = self._candidate_installed_commit(candidate) if candidate else None
        if commit is None:
            directory = self._plugin_directory(
                getattr(snapshot, "root_dir_name", None)
            )
            commit = self.registry.read_local_git_commit(directory)
        repo = self.registry.repository_from_url(source_url)
        if commit is None and repo:
            remembered = self.registry.remembered_commit(repo)
            tag = str(getattr(candidate, "tag", "") or "") if candidate else ""
            archive_url = str(getattr(candidate, "archive_url", "") or "") if candidate else ""
            if tag:
                try:
                    resolved, reason, _etag = await self.registry.resolve_ref_commit(
                        repo, tag
                    )
                except Exception:
                    resolved, reason = None, "unavailable"
                if reason == "ok":
                    commit = resolved
            elif candidate is None or "/zipball/" in archive_url:
                commit = remembered
        if commit is None and candidate is None and repo:
            try:
                statuses = await self.registry.commit_statuses(
                    {repo: {"fetch_remote": True}}, force_refresh=False
                )
            except Exception:
                statuses = {}
            commit = statuses.get(repo, {}).get("remote_commit")
        return self._clean_commit(commit)

    def _plugin_directory(self, root_dir_name: str | None) -> Path | None:
        if not root_dir_name:
            return None
        root = getattr(self, "plugin_root", None)
        if root is None:
            root = getattr(getattr(self, "transaction", None), "plugin_root", None)
        if root is None:
            return None
        root_path = Path(root).resolve()
        candidate = (root_path / str(root_dir_name)).resolve()
        try:
            candidate.relative_to(root_path)
        except ValueError:
            return None
        return candidate

    def _local_commit_identity(
        self, plugin_id: str, root_dir_name: str | None
    ) -> tuple[str | None, str]:
        directory = self._plugin_directory(root_dir_name)
        git_commit = self.registry.read_local_git_commit(directory)
        if git_commit:
            return git_commit, "git"
        persisted = self._persisted_installed_commit(plugin_id)
        if persisted:
            return persisted, "persisted"
        return None, "none"

    @staticmethod
    def _unknown_commit_fields(reason: str = "local_commit_missing") -> dict[str, Any]:
        return {
            "local_commit": None,
            "remote_commit": None,
            "commit_status": "unknown",
            "commit_source": "none",
            "local_commit_source": "none",
            "remote_commit_source": "none",
            "commit_reason": reason,
            "commit_checked_at": None,
            "commit_release_tag": None,
            "commit_release_published_at": None,
            "commit_stale": False,
            "commit_backoff_seconds": None,
        }

    async def _commit_fields_for_targets(
        self, targets: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        if not targets:
            return {}
        try:
            return await self.registry.commit_statuses(
                targets, force_refresh=True
            )
        except Exception:
            return {}

    def _remember_committed_plan_items(self, plan: Any, run: Any) -> None:
        """把事务已提交计划项的目标 commit 写为 installed_commit。"""
        if not isinstance(run, dict):
            return
        committed = {
            str(item.get("plugin_id") or "")
            for item in run.get("results", [])
            if isinstance(item, dict) and item.get("state") == "COMMITTED"
        }
        for item in getattr(plan, "items", ()):
            if str(getattr(item, "plugin_id", "") or "") not in committed:
                continue
            self._set_installed_commit_after_mutation(
                str(getattr(item, "plugin_id", "") or ""),
                getattr(item, "commit", None),
                source_url=str(getattr(item, "source_url", "") or ""),
            )

    def _catalog_lifecycle(self, item, capabilities) -> dict[str, Any]:
        reason = None
        if not item.loaded:
            reason = "PLUGIN_NOT_LOADED"
        elif "RESERVED_PLUGIN" in item.reasons:
            reason = "RESERVED_PLUGIN"
        elif item.plugin_id == PLUGIN_ID:
            reason = "SELF_LIFECYCLE_BLOCKED"
        can_enable = bool(not reason and capabilities.turn_on_plugin)
        can_disable = bool(not reason and capabilities.turn_off_plugin)
        if not reason and not (can_enable if not item.activated else can_disable):
            reason = "LIFECYCLE_CAPABILITY_UNAVAILABLE"
        return {
            "operable": can_disable if item.activated else can_enable,
            "reason": reason,
        }

    def _catalog_update_lifecycle(self, item, capabilities) -> dict[str, Any]:
        """判断目录项能否被检查版本与更新。

        与启停能力分开算：启停只要插件已加载即可，更新还要求来源可回溯到
        具体的 GitHub 仓库。``registry.github_latest`` 只认
        ``https://github.com/{owner}/{repo}``，market 来源或 URL 缺失的行
        必须在这里就被挡住，不能放进网络调用去换一个必然失败的报错。
        """
        reason = None
        if item.plugin_id == PLUGIN_ID:
            # 自更新会在替换自身代码的过程中打断正在执行的更新流程。
            reason = "SELF_UPDATE_BLOCKED"
        elif "RESERVED_PLUGIN" in item.reasons:
            reason = "RESERVED_PLUGIN"
        elif not item.loaded:
            reason = "PLUGIN_NOT_LOADED"
        elif item.source_kind != "github" or not item.source_url:
            reason = "SOURCE_REQUIRED"
        checkable = reason is None
        if checkable and not capabilities.update_plugin:
            reason = "UPDATE_CAPABILITY_UNAVAILABLE"
        return {
            # 可检查与可更新分开：能力缺失时仍允许查看是否有新版本。
            "checkable": checkable,
            "operable": checkable and bool(capabilities.update_plugin),
            "reason": reason,
        }

    async def _pages_catalog(self):
        items = await self.catalog.scan()
        report = self.adapter.last_discovery_report
        capabilities = self.adapter.probe_capabilities()
        diagnostics = list(report.diagnostics)
        if not items:
            if report.roots_checked == 0:
                diagnostics.append("DISCOVERY_UNAVAILABLE")
            else:
                diagnostics.append("NO_PLUGIN_METADATA_FOUND")
        return json_response(
            {
                "success": True,
                "diagnostics": {
                    "runtime_count": report.runtime_count,
                    "discovered_count": report.discovered_count,
                    "roots_checked": report.roots_checked,
                    "messages": sorted(set(diagnostics)),
                },
                "items": [
                    {
                        "plugin_id": item.plugin_id,
                        "display_name": item.display_name or item.plugin_id,
                        "version": item.current_version,
                        "activated": item.activated,
                        "loaded": item.loaded,
                        "eligible": item.eligible,
                        "reasons": list(item.reasons),
                        "source_kind": item.source_kind,
                        "source_url": item.source_url,
                        "lifecycle": self._catalog_lifecycle(item, capabilities),
                        # 更新能力随目录一起返回，但不含版本号：GET catalog 保持零网络请求，
                        # 进入页面不会因为几十个插件的版本探测而变慢或消耗 GitHub 配额。
                        "update_lifecycle": self._catalog_update_lifecycle(
                            item, capabilities
                        ),
                    }
                    for item in items
                ],
            }
        )

    async def _pages_check_catalog(self):
        """按需检查目录插件的最新版本。

        只在用户点击「检查更新」时调用，不参与页面初始加载——目录是全量插件
        （可能几十个），无条件全量探测会拖慢首屏并快速耗尽 GitHub 匿名配额。
        可选 ``plugin_ids`` 只检查指定插件，用于更新成功后单项复查。
        """
        data = await self._request_json()
        force_refresh = True
        requested: set[str] | None = None
        if isinstance(data, dict):
            if "force_refresh" in data:
                value = data["force_refresh"]
                if not isinstance(value, bool):
                    return json_response(
                        {"success": False, "error": "INVALID_FIELD_TYPE:force_refresh"},
                        status=400,
                    )
                force_refresh = value
            if data.get("plugin_ids") is not None:
                raw = data["plugin_ids"]
                if not isinstance(raw, list) or not all(
                    isinstance(entry, str) for entry in raw
                ):
                    return json_response(
                        {"success": False, "error": "INVALID_FIELD_TYPE:plugin_ids"},
                        status=400,
                    )
                requested = {entry.strip() for entry in raw if entry.strip()}

        items = await self.catalog.scan()
        capabilities = self.adapter.probe_capabilities()
        targets = [
            item
            for item in items
            if self._catalog_update_lifecycle(item, capabilities)["checkable"]
            and (requested is None or item.plugin_id in requested)
        ]

        async def inspect(item):
            checked_at = datetime.now(timezone.utc).isoformat()
            local_commit, local_source = self._local_commit_identity(
                item.plugin_id, getattr(item, "root_dir_name", None)
            )
            repo = self.registry.repository_from_url(item.source_url or "")
            branch = ""
            check_reason = "check_failed"
            try:
                candidate = await self._check_latest_with_timeout(
                    item.plugin_id,
                    item.current_version or "",
                    item.source_url or "",
                    force_refresh=force_refresh,
                )
                latest_version = candidate.target_version
                branch = str(getattr(candidate, "default_branch", "") or "")
                check_reason = (
                    self.registry.latest_check_reason(
                        item.plugin_id,
                        item.current_version or "",
                        item.source_url or "",
                    )
                    or "network"
                )
                update_available, version_status = self._version_state(
                    item.current_version or "", latest_version
                )
                failure: dict[str, Any] = {
                    "error": None,
                    "error_detail": None,
                    "error_context": {},
                }
            except Exception as exc:
                # 单个仓库探测失败只影响该行，其余插件照常返回版本。
                latest_version = ""
                update_available, version_status = False, "check_failed"
                failure = self._recommendation_error(exc, item.source_url or "")
            return {
                "plugin_id": item.plugin_id,
                "current_version": item.current_version,
                "latest_version": latest_version,
                "update_available": update_available,
                "version_status": version_status,
                "checked_at": checked_at,
                "check_reason": check_reason,
                "_commit_repo": repo,
                "_commit_branch": branch,
                "_commit_local": local_commit,
                "_commit_local_source": local_source,
                **failure,
            }

        with self.registry.check_only_mode():
            checked = await bounded_gather(
                [partial(inspect, item) for item in targets],
                limit=self._version_check_concurrency(),
            )
        commit_targets = {
            str(row["_commit_repo"]): {
                "branch": row.get("_commit_branch") or None,
                "local_commit": row.get("_commit_local"),
                "local_source": row.get("_commit_local_source") or "none",
                "fetch_remote": not bool(row.get("_commit_local")),
            }
            for row in checked
            if row.get("_commit_repo")
        }
        commit_map = await self._commit_fields_for_targets(commit_targets)
        for row in checked:
            repo = str(row.pop("_commit_repo", "") or "")
            had_local = bool(row.get("_commit_local"))
            row.pop("_commit_branch", None)
            row.pop("_commit_local", None)
            row.pop("_commit_local_source", None)
            row.update(
                commit_map.get(repo)
                or self._unknown_commit_fields(
                    "local_commit_missing"
                    if not had_local
                    else "remote_commit_unavailable"
                )
            )
        return json_response(
            {
                "success": True,
                "items": list(checked),
                "rate_limit": self.registry.rate_limit_status(),
            }
        )

    async def _catalog_update_target(self):
        """校验目录更新入参并返回目标目录项与强制模式。

        与 ``_catalog_plugin_id`` 同样严格：key 集合精确匹配、强制二次确认、
        必须在册且通过更新资格复核。资格在这里重新算一遍而不是信任前端，
        避免页面数据过期后把不该更新的插件放进来。
        """
        data = await self._request_json()
        if not isinstance(data, dict):
            raise ValueError("INVALID_JSON_PAYLOAD")
        if set(data) not in (
            {"plugin_id", "confirm"},
            {"plugin_id", "confirm", "force"},
        ):
            raise ValueError("CONFIRMATION_REQUIRED")
        if data.get("confirm") is not True:
            raise ValueError("CONFIRMATION_REQUIRED")
        force = data.get("force", False)
        if not isinstance(force, bool):
            raise ValueError("INVALID_FORCE_FLAG")
        plugin_id = data.get("plugin_id")
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise ValueError("INVALID_PLUGIN_ID")
        plugin_id = plugin_id.strip()
        if plugin_id == PLUGIN_ID:
            raise ValueError("SELF_UPDATE_BLOCKED")
        catalog = {item.plugin_id: item for item in await self.catalog.scan()}
        item = catalog.get(plugin_id)
        if item is None:
            raise ValueError("PLUGIN_NOT_FOUND")
        lifecycle = self._catalog_update_lifecycle(
            item, self.adapter.probe_capabilities()
        )
        if not lifecycle["operable"]:
            raise ValueError(str(lifecycle["reason"] or "PLUGIN_NOT_MANAGEABLE"))
        return item, force

    async def _pages_catalog_update(self):
        try:
            item, force = await self._catalog_update_target()
            candidate = await self.registry.github_latest(
                item.plugin_id,
                item.current_version or "",
                item.source_url or "",
                force_refresh=True,
            )
            update_available, version_status = self._version_state(
                item.current_version or "", candidate.target_version
            )
            if force:
                if version_status not in {
                    "update_available",
                    "up_to_date",
                    "local_newer",
                }:
                    raise ValueError("FORCE_UPDATE_VERSION_UNAVAILABLE")
            elif not update_available:
                # 普通模式没有新版本就不该触发下载与热重载。
                raise ValueError("NO_UPDATE_AVAILABLE")
            snapshot = await self.adapter.update_plugin(
                item.plugin_id,
                source_kind="github",
                source_url=item.source_url or "",
                archive_url=candidate.archive_url,
            )
            remembered_commit = await self._installed_commit_for_mutation(
                item.plugin_id,
                item.source_url or "",
                snapshot,
                candidate=candidate,
            )
            self._set_installed_commit_after_mutation(
                item.plugin_id,
                remembered_commit,
                source_url=item.source_url or "",
            )
            return json_response(
                {
                    "success": True,
                    "plugin_id": item.plugin_id,
                    "updated": True,
                    "forced": force,
                    "version_status": version_status,
                    "version": snapshot.version,
                    "lifecycle": self._lifecycle("update", snapshot),
                }
            )
        except Exception as exc:
            return self._mutation_error(exc)

    async def _catalog_plugin_id(
        self, *, require_confirmation: bool, enabled: bool
    ) -> str:
        data = await self._request_json()
        if not isinstance(data, dict):
            raise ValueError("INVALID_JSON_PAYLOAD")
        expected = {"plugin_id", "confirm"} if require_confirmation else {"plugin_id"}
        if set(data) != expected:
            raise ValueError(
                "CONFIRMATION_REQUIRED"
                if require_confirmation
                else "INVALID_JSON_PAYLOAD"
            )
        if require_confirmation and data.get("confirm") is not True:
            raise ValueError("CONFIRMATION_REQUIRED")
        plugin_id = data.get("plugin_id")
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise ValueError("INVALID_PLUGIN_ID")
        plugin_id = plugin_id.strip()
        if plugin_id == PLUGIN_ID:
            raise ValueError("SELF_LIFECYCLE_BLOCKED")
        catalog = {item.plugin_id: item for item in await self.catalog.scan()}
        item = catalog.get(plugin_id)
        if item is None:
            raise ValueError("PLUGIN_NOT_FOUND")
        lifecycle = self._catalog_lifecycle(item, self.adapter.probe_capabilities())
        if not lifecycle["operable"]:
            raise ValueError(str(lifecycle["reason"] or "PLUGIN_NOT_MANAGEABLE"))
        if item.activated is enabled:
            raise ValueError("PLUGIN_STATE_UNCHANGED")
        return plugin_id

    async def _installed_trusted_plugin(self, plugin_id: str):
        trusted = TRUSTED_BY_ID[plugin_id]
        for identity in trusted_plugin_identities(trusted):
            snapshot = await self.adapter.get_plugin(identity)
            if snapshot is not None:
                return identity, snapshot
        return trusted.plugin_id, None

    async def _set_catalog_enabled(self, enabled: bool):
        try:
            plugin_id = await self._catalog_plugin_id(
                require_confirmation=not enabled, enabled=enabled
            )
            snapshot = await self.adapter.set_plugin_enabled(plugin_id, enabled)
            if snapshot.activated is not enabled or not snapshot.loaded:
                raise RuntimeError("ACTIVATION_RESULT_MISMATCH")
            operation = "enable" if enabled else "disable"
            return json_response(
                {
                    "success": True,
                    "plugin_id": plugin_id,
                    "activated": snapshot.activated,
                    "lifecycle": self._lifecycle(operation, snapshot),
                }
            )
        except Exception as exc:
            return self._mutation_error(exc)

    async def _pages_catalog_enable(self):
        return await self._set_catalog_enabled(True)

    async def _pages_catalog_disable(self):
        return await self._set_catalog_enabled(False)

    async def _trusted_plugin_id(self, *, require_confirmation: bool = True) -> str:
        data = await self._request_json()
        if not isinstance(data, dict):
            raise ValueError("INVALID_JSON_PAYLOAD")
        expected_keys = (
            {"plugin_id", "confirm"} if require_confirmation else {"plugin_id"}
        )
        if set(data) != expected_keys:
            raise ValueError(
                "CONFIRMATION_REQUIRED"
                if require_confirmation
                else "INVALID_JSON_PAYLOAD"
            )
        if require_confirmation and data.get("confirm") is not True:
            raise ValueError("CONFIRMATION_REQUIRED")
        plugin_id = data.get("plugin_id")
        if not isinstance(plugin_id, str) or plugin_id not in TRUSTED_BY_ID:
            raise ValueError("PLUGIN_NOT_TRUSTED")
        return TRUSTED_BY_ID[plugin_id].plugin_id

    @staticmethod
    def _mutation_error(exc: Exception):
        known = {
            "INVALID_JSON_PAYLOAD": 400,
            "CONFIRMATION_REQUIRED": 400,
            "PLUGIN_NOT_TRUSTED": 403,
            "SELF_UPDATE_BLOCKED": 403,
            "SELF_DISABLE_BLOCKED": 403,
            "SELF_LIFECYCLE_BLOCKED": 403,
            "RESERVED_PLUGIN": 403,
            "INVALID_PLUGIN_ID": 400,
            "INVALID_FORCE_FLAG": 400,
            "PLUGIN_NOT_FOUND": 404,
            "PLUGIN_NOT_LOADED": 409,
            "PLUGIN_STATE_UNCHANGED": 409,
            "LIFECYCLE_CAPABILITY_UNAVAILABLE": 503,
            "PLUGIN_ALREADY_INSTALLED": 409,
            "PLUGIN_NOT_MANAGEABLE": 409,
            "ARCHIVE_URL_REQUIRED": 409,
            "SOURCE_REQUIRED": 409,
            "NO_UPDATE_AVAILABLE": 409,
            "FORCE_UPDATE_VERSION_UNAVAILABLE": 409,
            "UPDATE_CAPABILITY_UNAVAILABLE": 503,
        }
        code = str(exc) if str(exc) in known else type(exc).__name__.upper()
        status = known.get(
            code, 503 if isinstance(exc, AdapterUnavailableError) else 500
        )
        return json_response(
            {"success": False, "error": code, "detail": redact(code)}, status=status
        )

    @staticmethod
    def _version_state(current: str, latest: str) -> tuple[bool, str]:
        if not current:
            return False, "not_installed"
        try:
            current_version, latest_version = Version(current), Version(latest)
        except InvalidVersion:
            return False, "unknown"
        if latest_version > current_version:
            return True, "update_available"
        if latest_version == current_version:
            return False, "up_to_date"
        return False, "local_newer"

    def _recommendation_error(self, exc: Exception, repo_url: str) -> dict[str, Any]:
        raw_code = getattr(exc, "code", None) or str(exc) or type(exc).__name__
        code = (
            raw_code
            if re.fullmatch(r"[A-Z][A-Z0-9_]*", raw_code)
            else type(exc).__name__.upper()
        )
        context = exc.to_dict()["context"] if isinstance(exc, RegistryError) else {}
        context.setdefault("repo", repo_url)
        if context.get("rate_limited"):
            # 限流失败必须能回答"多久后可重试"与"如何提额"。
            context.setdefault("token_configured", bool(self.registry.token))
            context["token_hint_required"] = not context["token_configured"]
        detail = redact(str(exc) or type(exc).__name__)
        detail = re.sub(r"(?i)\b(?:gh[pousr]_[a-z0-9_]+|bearer\s+\S+)", "***", detail)
        return {
            "error": code,
            "error_detail": detail,
            "error_context": context,
        }

    def _version_check_concurrency(self) -> int:
        return normalize_concurrency(
            self._get("version_check_concurrency", DEFAULT_CHECK_CONCURRENCY),
            default=DEFAULT_CHECK_CONCURRENCY,
        )

    def _version_check_timeout(self) -> float:
        """单个插件版本检查的墙钟上限；<=0 表示不额外限制。"""
        try:
            return max(0.0, float(self._get("version_check_timeout_seconds", 25)))
        except (TypeError, ValueError):
            return 25.0

    async def _check_latest_with_timeout(
        self,
        plugin_id: str,
        current_version: str,
        repo_url: str,
        *,
        force_refresh: bool,
    ):
        """给单个插件套一个墙钟上限，慢仓库不能拖住整批检查。"""
        call = self.registry.github_latest(
            plugin_id, current_version, repo_url, force_refresh=force_refresh
        )
        budget = self._version_check_timeout()
        if not budget:
            return await call
        try:
            return await asyncio.wait_for(call, timeout=budget)
        except asyncio.TimeoutError as exc:
            raise RegistryError("VERSION_CHECK_TIMEOUT", repo=repo_url) from exc

    async def _recommendation_payload(
        self, *, force_refresh: bool, check_versions: bool = True
    ) -> dict[str, Any]:
        snapshots = await self.adapter.snapshot_plugins()
        installed = {
            identity: item
            for item in snapshots
            for identity in (item.name, item.root_dir_name)
            if identity
        }
        capabilities = self.adapter.probe_capabilities()

        async def inspect_latest(trusted):
            snapshot = next(
                (
                    installed.get(identity)
                    for identity in trusted_plugin_identities(trusted)
                    if installed.get(identity) is not None
                ),
                None,
            )
            if not check_versions:
                # A normal GET is used for the initial page render.  It must be
                # deterministic and local: network version probes belong only
                # to the explicit check-latest action.  Returning an explicit
                # unknown state keeps lifecycle actions disabled until a check
                # supplies a fresh version comparison.
                return (
                    trusted,
                    snapshot,
                    {
                        "latest_version": "",
                        "update_available": False,
                        "version_status": "unknown",
                        "download_url": "",
                        "default_branch": "",
                        "checked_at": None,
                        "error": None,
                        "error_detail": None,
                        "error_context": {},
                    },
                )
            checked_at = datetime.now(timezone.utc).isoformat()
            check_reason = "check_failed"
            try:
                candidate = await self._check_latest_with_timeout(
                    trusted.plugin_id,
                    snapshot.version if snapshot else "",
                    trusted.repo_url,
                    force_refresh=force_refresh,
                )
                latest_version = candidate.target_version
                check_reason = (
                    self.registry.latest_check_reason(
                        trusted.plugin_id,
                        snapshot.version if snapshot else "",
                        trusted.repo_url,
                    )
                    or "network"
                )
                update_available, version_status = self._version_state(
                    snapshot.version if snapshot else "", latest_version
                )
                download_url = getattr(candidate, "archive_url", None) or ""
                default_branch = getattr(candidate, "default_branch", None) or ""
                error = None
            except Exception as exc:
                latest_version = ""
                update_available, version_status = False, "check_failed"
                download_url = ""
                default_branch = ""
                failure = self._recommendation_error(exc, trusted.repo_url)
                error = failure["error"]
                error_context = failure["error_context"]
                error_detail = failure["error_detail"]
            else:
                error_context = {}
                error_detail = None
            return (
                trusted,
                snapshot,
                {
                    "latest_version": latest_version,
                    "update_available": update_available,
                    "version_status": version_status,
                    "download_url": download_url,
                    "default_branch": default_branch,
                    "checked_at": checked_at,
                    "check_reason": check_reason,
                    "error": error,
                    "error_detail": error_detail,
                    "error_context": error_context,
                },
            )

        with self.registry.check_only_mode():
            checked = await bounded_gather(
                [partial(inspect_latest, trusted) for trusted in TRUSTED_SERIES],
                limit=self._version_check_concurrency(),
            )
        commit_targets: dict[str, dict[str, Any]] = {}
        commit_lookup: dict[str, tuple[str | None, str | None, str]] = {}
        if check_versions:
            for trusted, snapshot, version_check in checked:
                repo = self.registry.repository_from_url(trusted.repo_url)
                if snapshot is None:
                    local_commit, local_source = None, "none"
                else:
                    local_commit, local_source = self._local_commit_identity(
                        trusted.plugin_id, snapshot.root_dir_name
                    )
                commit_lookup[trusted.plugin_id] = (
                    repo,
                    local_commit,
                    local_source,
                )
                if repo:
                    commit_targets[repo] = {
                        "branch": version_check.get("default_branch") or None,
                        "local_commit": local_commit,
                        "local_source": local_source,
                        "fetch_remote": not bool(local_commit),
                    }
        commit_map = await self._commit_fields_for_targets(commit_targets)
        items = []
        for trusted, snapshot, version_check in checked:
            repo, local_commit, local_source = commit_lookup.get(
                trusted.plugin_id, (None, None, "none")
            )
            commit_fields = (
                commit_map.get(repo)
                or self._unknown_commit_fields(
                    "local_commit_missing"
                    if check_versions and not local_commit
                    else "remote_commit_unavailable"
                )
                if check_versions
                else {}
            )
            items.append(
                {
                    "key": trusted.key,
                    "plugin_id": trusted.plugin_id,
                    "name": trusted.display_name,
                    "repo_url": trusted.repo_url,
                    "description_zh": trusted.description_zh,
                    "installed": snapshot is not None,
                    "version": snapshot.version if snapshot else "",
                    "loaded": snapshot.loaded if snapshot else False,
                    "activated": snapshot.activated if snapshot else False,
                    **version_check,
                    **commit_fields,
                    "actions": {
                        "install": snapshot is None and capabilities.install_plugin,
                        "update": bool(
                            snapshot
                            and snapshot.loaded
                            and version_check["update_available"]
                            and trusted.plugin_id != PLUGIN_ID
                            and capabilities.update_plugin
                        ),
                        "force_update": bool(
                            snapshot
                            and snapshot.loaded
                            and trusted.plugin_id != PLUGIN_ID
                            and capabilities.update_plugin
                        ),
                        "enable": bool(
                            snapshot
                            and snapshot.loaded
                            and not snapshot.activated
                            and capabilities.turn_on_plugin
                        ),
                        "disable": bool(
                            snapshot
                            and snapshot.loaded
                            and snapshot.activated
                            and trusted.plugin_id != PLUGIN_ID
                            and capabilities.turn_off_plugin
                        ),
                    },
                }
            )
        self_item = next(
            (item for item in items if item["plugin_id"] == PLUGIN_ID), None
        )
        self_update = None
        if self_item is not None:
            self_update = {
                "current_version": self_item["version"],
                "latest_version": self_item["latest_version"],
                "update_available": self_item["update_available"],
                "version_status": self_item["version_status"],
                "checked_at": self_item["checked_at"],
                "error": self_item["error"],
                "repo_url": self_item["repo_url"],
            }
            if check_versions:
                self_update.update(
                    {
                        key: self_item[key]
                        for key in (
                            "local_commit",
                            "remote_commit",
                            "commit_status",
                            "commit_source",
                            "local_commit_source",
                            "remote_commit_source",
                            "commit_reason",
                            "check_reason",
                            "commit_checked_at",
                            "commit_release_tag",
                            "commit_release_published_at",
                            "commit_stale",
                            "commit_backoff_seconds",
                        )
                        if key in self_item
                    }
                )
        rate_limit = (
            self.registry.rate_limit_status()
            if callable(getattr(self.registry, "rate_limit_status", None))
            else None
        )
        return {
            "success": True,
            "items": items,
            "self_update": self_update,
            "rate_limit": rate_limit,
        }

    async def _pages_recommendations(self):
        return json_response(
            await self._recommendation_payload(
                force_refresh=False,
                check_versions=False,
            )
        )

    async def _pages_check_recommendations(self):
        # 默认强制刷新（手动"检查最新版本"）；调用方可显式复用 registry 缓存。
        data = await self._request_json()
        force_refresh = True
        if isinstance(data, dict) and "force_refresh" in data:
            value = data["force_refresh"]
            if not isinstance(value, bool):
                return json_response(
                    {"success": False, "error": "INVALID_FIELD_TYPE:force_refresh"},
                    status=400,
                )
            force_refresh = value
        return json_response(
            await self._recommendation_payload(
                force_refresh=force_refresh,
                check_versions=True,
            )
        )

    @staticmethod
    def _lifecycle(operation: str, snapshot) -> dict[str, Any]:
        return {
            "operation": operation,
            "managed_by": "astrbot_plugin_manager",
            "direct_load": operation == "install",
            "internal_hot_reload": operation in {"update", "enable"},
            "extra_reload": False,
            "extra_reload_performed": False,
            "snapshot_verified": True,
            "snapshot": {
                "version": snapshot.version,
                "loaded": snapshot.loaded,
                "activated": snapshot.activated,
            },
        }

    async def _apply_recommended_plugin(
        self, plugin_id: str, operation: str, *, force: bool = False
    ) -> dict[str, Any]:
        item = TRUSTED_BY_ID[plugin_id]
        if operation == "install":
            if force:
                raise ValueError("INVALID_FORCE_FLAG")
            snapshot = await self.adapter.install_plugin(
                plugin_id, repo_url=item.repo_url
            )
            remembered_commit = await self._installed_commit_for_mutation(
                plugin_id, item.repo_url, snapshot
            )
            self._set_installed_commit_after_mutation(
                plugin_id, remembered_commit, source_url=item.repo_url
            )
            version_status = "not_installed"
        elif operation == "update":
            if plugin_id == PLUGIN_ID:
                raise ValueError("SELF_UPDATE_BLOCKED")
            runtime_plugin_id, current = await self._installed_trusted_plugin(plugin_id)
            if current is None or not current.loaded:
                raise ValueError("PLUGIN_NOT_MANAGEABLE")
            candidate = await self.registry.github_latest(
                plugin_id,
                current.version,
                item.repo_url,
                force_refresh=True,
            )
            update_available, version_status = self._version_state(
                current.version, candidate.target_version
            )
            if force:
                if version_status not in {
                    "update_available",
                    "up_to_date",
                    "local_newer",
                }:
                    raise ValueError("FORCE_UPDATE_VERSION_UNAVAILABLE")
            elif not update_available:
                raise ValueError("NO_UPDATE_AVAILABLE")
            snapshot = await self.adapter.update_plugin(
                runtime_plugin_id,
                source_kind="github",
                source_url=item.repo_url,
                archive_url=candidate.archive_url,
            )
            remembered_commit = await self._installed_commit_for_mutation(
                plugin_id,
                item.repo_url,
                snapshot,
                candidate=candidate,
            )
            self._set_installed_commit_after_mutation(
                plugin_id, remembered_commit, source_url=item.repo_url
            )
        else:
            raise ValueError("INVALID_OPERATION")
        return {
            "plugin_id": plugin_id,
            "operation": operation,
            "success": True,
            "forced": force,
            "version_status": version_status,
            "version": snapshot.version,
            "lifecycle": self._lifecycle(operation, snapshot),
        }

    async def _apply_all_recommendations_core(
        self, data: dict[str, Any] | None
    ) -> tuple[dict[str, Any], int]:
        """Page 与独立 WebUI 共用的一键安装/更新内核。"""
        try:
            if not isinstance(data, dict) or set(data) != {"confirm"}:
                raise ValueError("CONFIRMATION_REQUIRED")
            if data.get("confirm") is not True:
                raise ValueError("CONFIRMATION_REQUIRED")

            payload = await self._recommendation_payload(force_refresh=True)
            targets = []
            for item in payload["items"]:
                if item["actions"]["install"]:
                    targets.append((item["plugin_id"], "install"))
                elif item["actions"]["update"]:
                    targets.append((item["plugin_id"], "update"))

            results = []
            for plugin_id, operation in targets:
                try:
                    results.append(
                        await self._apply_recommended_plugin(plugin_id, operation)
                    )
                except Exception as exc:
                    error_response = self._mutation_error(exc)
                    error_payload = (
                        error_response[0]
                        if isinstance(error_response, tuple)
                        else error_response
                    )
                    results.append(
                        {
                            "plugin_id": plugin_id,
                            "operation": operation,
                            "success": False,
                            "error": error_payload.get("error", "UNKNOWN"),
                            "detail": error_payload.get("detail", "UNKNOWN"),
                        }
                    )

            succeeded = sum(1 for result in results if result["success"])
            return {
                "success": True,
                "all_succeeded": all(result["success"] for result in results),
                "total": len(results),
                "succeeded": succeeded,
                "failed": len(results) - succeeded,
                "results": results,
            }, 200
        except Exception as exc:
            response = self._mutation_error(exc)
            payload, status = (
                response if isinstance(response, tuple) else (response, 200)
            )
            return dict(payload), int(status)

    async def _pages_apply_all_recommendations(self):
        payload, status = await self._apply_all_recommendations_core(
            await self._request_json()
        )
        return json_response(payload, status=status)

    async def _pages_install(self):
        try:
            plugin_id = await self._trusted_plugin_id()
            result = await self._apply_recommended_plugin(plugin_id, "install")
            return json_response(
                {
                    "success": True,
                    "plugin_id": plugin_id,
                    "installed": True,
                    "version": result["version"],
                    "lifecycle": result["lifecycle"],
                }
            )
        except Exception as exc:
            return self._mutation_error(exc)

    async def _pages_update(self):
        try:
            plugin_id, force = await self._trusted_update_target()
            result = await self._apply_recommended_plugin(
                plugin_id, "update", force=force
            )
            return json_response(
                {
                    "success": True,
                    "plugin_id": plugin_id,
                    "updated": True,
                    "forced": result["forced"],
                    "version_status": result["version_status"],
                    "version": result["version"],
                    "lifecycle": result["lifecycle"],
                }
            )
        except Exception as exc:
            return self._mutation_error(exc)

    async def _trusted_update_target(self) -> tuple[str, bool]:
        data = await self._request_json()
        if not isinstance(data, dict):
            raise ValueError("INVALID_JSON_PAYLOAD")
        if set(data) not in (
            {"plugin_id", "confirm"},
            {"plugin_id", "confirm", "force"},
        ):
            raise ValueError("CONFIRMATION_REQUIRED")
        if data.get("confirm") is not True:
            raise ValueError("CONFIRMATION_REQUIRED")
        force = data.get("force", False)
        if not isinstance(force, bool):
            raise ValueError("INVALID_FORCE_FLAG")
        plugin_id = data.get("plugin_id")
        if not isinstance(plugin_id, str) or plugin_id not in TRUSTED_BY_ID:
            raise ValueError("PLUGIN_NOT_TRUSTED")
        if plugin_id == PLUGIN_ID:
            raise ValueError("SELF_UPDATE_BLOCKED")
        return TRUSTED_BY_ID[plugin_id].plugin_id, force

    async def _set_recommended_enabled(self, enabled: bool):
        try:
            plugin_id = await self._trusted_plugin_id(require_confirmation=not enabled)
            if plugin_id == PLUGIN_ID and not enabled:
                raise ValueError("SELF_DISABLE_BLOCKED")
            runtime_plugin_id, current = await self._installed_trusted_plugin(plugin_id)
            if current is None:
                raise ValueError("PLUGIN_NOT_FOUND")
            snapshot = await self.adapter.set_plugin_enabled(runtime_plugin_id, enabled)
            operation = "enable" if enabled else "disable"
            return json_response(
                {
                    "success": True,
                    "plugin_id": plugin_id,
                    "activated": snapshot.activated,
                    "lifecycle": self._lifecycle(operation, snapshot),
                }
            )
        except Exception as exc:
            return self._mutation_error(exc)

    async def _pages_enable(self):
        return await self._set_recommended_enabled(True)

    async def _pages_disable(self):
        return await self._set_recommended_enabled(False)
