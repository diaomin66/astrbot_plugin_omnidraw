"""
AstrBot 万象画卷插件。

负责命令入口、LLM 工具、配置页面 API、图片缓存与后台视频任务生命周期。
"""
import asyncio
import base64
import binascii
import copy
import hashlib
import ipaddress
import json
import mimetypes
import os
import random
import re
import socket
import threading
import time
import uuid
from dataclasses import replace
from urllib.parse import parse_qs, urljoin, urlparse
from typing import Any, AsyncGenerator, Callable, Dict, Iterable, List, Optional, Tuple

import aiohttp
from quart import jsonify, request, send_file

try:
    from astrbot.api.star import Context, Star, register
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.message_components import Image, Plain, At
    from astrbot.api import llm_tool, logger
except ImportError:
    from astrbot.api.star import Context, Star, register
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.event.components import Image, Plain, At
    from astrbot.api import llm_tool
    from astrbot.api.utils import logger

try:
    from astrbot.api.event import EventMessageType
except ImportError:
    from astrbot.api.event.filter import EventMessageType

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path
except Exception:
    def get_astrbot_data_path() -> str:
        return os.path.join(os.getcwd(), "data")

from .constants import (
    DEFAULT_BATCH_LIMIT,
    DEFAULT_DRAW_ERROR_MESSAGE,
    DEFAULT_DRAW_PENDING_MESSAGE,
    DEFAULT_SELFIE_ERROR_MESSAGE,
    DEFAULT_SELFIE_PENDING_MESSAGE,
    MAX_IMAGE_BYTES,
    MessageEmoji,
)
from .core.chain_manager import ChainManager, ChainRunResult
from .core.image_options import is_gif_request, normalize_gif_options
from .core.parser import CommandParser
from .core.persona_manager import PersonaManager
from .core.prompt_optimizer import PromptOptimizer
from .core.video_manager import VideoManager
from .models import PLUGIN_AUTHOR, PLUGIN_NAME, PLUGIN_VERSION, PluginConfig, _cleanup_unused_persona_refs
from .utils import (
    guess_image_content_type,
    handle_errors,
    save_image_bytes,
    sniff_image_content_type,
    split_data_url,
)

try:
    from astrbot.api.message_components import File
except ImportError:
    try:
        from astrbot.api.event.components import File
    except ImportError:
        File = None

PAGE_PREVIEW_IMAGE_BYTES = 80 * 1024 * 1024
MAX_PAGE_IMAGE_TOKENS = 4096
NATIVE_ACTIVE_PERSONA_FILE_PREFIX = "files/persona_config/persona_ref_image/"
CACHE_DIR_NAMES = ("temp_images", "user_refs")
PLUGIN_RESULT_ERROR_MAX_LENGTH = 240
MAX_REFERENCE_IMAGES_PER_REQUEST = 14
MAX_REMOTE_REDIRECTS = 3
MASKED_API_KEY_PREFIX = "••••"
MAX_BACKGROUND_TASKS = 16
MAX_ACTIVE_BACKGROUND_TASKS = 4
MAX_CONFIG_REQUEST_BYTES = 128 * 1024 * 1024
MAX_PLUGIN_REQUEST_BYTES = 96 * 1024 * 1024
MAX_PROMPT_CHARS = 16_000
MAX_EXTRA_PARAMS_CHARS = 8_192
CACHE_IMAGE_EXTENSIONS = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".avif",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
    ".jfif",
})
DEFAULT_CACHE_CLEANUP_INTERVAL_HOURS = 24
DEFAULT_MAX_CACHE_SIZE_MB = 512
LEGACY_COMMAND_PREFIXES = ("/", "!", "！", ".")
PRESET_VIEW_COMMANDS = ("查看预设",)
PRESET_LIST_COMMANDS = ("查看预设", "极速宏")
PRESET_ADD_COMMANDS = ("添加预设",)
PRESET_DELETE_COMMANDS = ("删除预设",)
RESERVED_PRESET_NAMES = frozenset({
    "万象帮助",
    "查看预设",
    "极速宏",
    "添加预设",
    "删除预设",
    "清理缓存",
    "签到",
    "人设",
    "切换人设",
    "切换链路",
    "切换模型",
    "画",
    "自拍",
    "视频",
})
RESERVED_GENERATION_PARAM_KEYS = frozenset({
    "user_refs",
    "user_ref",
    "persona_refs",
    "persona_ref",
    "n",
    "stream",
    "messages",
    "input",
    "prompt",
    "tools",
})
LEGACY_PERSONA_CONFIG_KEYS = (
    "persona_name",
    "persona_base_prompt",
    "persona_ref_image",
    "persona_ref_images",
)
LEGACY_PROVIDER_API_KEY_KEYS = ("API密钥",)
CONFIG_KEYS = {
    "permission_config",
    "persona_config",
    "optimizer_config",
    "router_config",
    "presets",
    "providers",
    "video_providers",
    "usage_config",
    "cache_config",
    "reply_config",
    "chibi_config",
    "verbose_report",
    "show_generation_time",
    "show_request_model",
    "persona_name",
    "persona_base_prompt",
    "persona_ref_image",
    "persona_ref_images",
}


@register(PLUGIN_NAME, PLUGIN_AUTHOR, f"万象画卷 v{PLUGIN_VERSION}", PLUGIN_VERSION)
class OmniDrawPlugin(Star):
    def __init__(self, context: Context, config: Optional[dict] = None):
        super().__init__(context)

        self.data_dir = self._resolve_data_dir()
        os.makedirs(self.data_dir, exist_ok=True)
        self.config_path = os.path.join(self.data_dir, "omnidraw_persist_config.json")
        self.usage_stats_path = os.path.join(self.data_dir, "omnidraw_usage_stats.json")
        self._usage_stats = self._load_usage_stats()
        self._quota_reservations: Dict[str, int] = {}
        self._background_tasks = set()
        self._background_task_kinds: Dict[asyncio.Task, str] = {}
        self._background_semaphore: Optional[asyncio.Semaphore] = None
        self._background_semaphore_loop = None
        self._config_lock = threading.RLock()
        self._usage_lock = threading.RLock()
        self._cache_lease_lock = threading.RLock()
        self._cache_leases: Dict[str, int] = {}
        self._cache_cleanup_task: Optional[asyncio.Task] = None
        self._page_image_tokens: Dict[str, str] = {}
        self._page_image_lock = threading.RLock()
        self._page_image_secret = self._load_page_image_secret()
        try:
            self._event_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._event_loop = None
        self._native_config = config if hasattr(config, "save_config") else None
        self._native_config_path = str(getattr(config, "config_path", "") or "")
        self._native_config_stamp = self._file_stamp(self._native_config_path)
        self._native_config_mtime = self._get_mtime(self._native_config_path)
        self._native_config_signature = self._file_signature(self._native_config_path)
        self._persist_config_mtime = self._get_mtime(self.config_path)

        self.cmd_parser = CommandParser()
        self._apply_runtime_config(self._load_initial_config(config or {}))
        self._persist_config()
        self._safe_update_context_config()
        self._cleanup_persona_refs()

        self.context.register_web_api(
            f"/{PLUGIN_NAME}/get_config",
            self.get_config_handler,
            ["GET"],
            "获取万象画卷配置",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/get_page_config",
            self.get_page_config_handler,
            ["GET"],
            "获取万象画卷轻量页面配置",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/save_config",
            self.save_config_handler,
            ["POST"],
            "保存万象画卷配置",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/get_usage_stats",
            self.get_usage_stats_handler,
            ["GET"],
            "获取万象画卷当日生图统计",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/get_cache_stats",
            self.get_cache_stats_handler,
            ["GET"],
            "获取万象画卷图片缓存统计",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/clear_cache",
            self.clear_cache_handler,
            ["POST"],
            "清理万象画卷图片缓存",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/get_image",
            self.get_image_handler,
            ["GET"],
            "获取万象画卷本地参考图预览",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/generate_image_for_plugin",
            self.generate_image_for_plugin_handler,
            ["POST"],
            "为其他插件生成图片并返回结果",
        )

    def _resolve_data_dir(self) -> str:
        base_data_dir = str(get_astrbot_data_path())
        return os.path.join(base_data_dir, "plugin_data", PLUGIN_NAME)

    def _get_mtime(self, path: str) -> float:
        if not path:
            return 0.0
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    def _file_signature(self, path: str) -> str:
        if not path:
            return ""
        try:
            with open(path, "rb") as file:
                return hashlib.sha256(file.read()).hexdigest()
        except OSError:
            return ""

    def _file_stamp(self, path: str) -> Optional[Tuple[int, int, int, int]]:
        if not path:
            return None
        try:
            stat = os.stat(path)
            return stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size
        except OSError:
            return None

    def _load_json_file(self, path: str) -> Dict[str, Any]:
        if not path or not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8-sig") as file:
                data = json.load(file)
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            logger.error(f"[OmniDraw] 读取配置失败: {path} {exc}", exc_info=True)
            return {}

    def _today_key(self) -> str:
        return time.strftime("%Y-%m-%d", time.localtime())

    def _to_nonnegative_int(self, value: Any, default: int = 0) -> int:
        try:
            parsed = int(float(str(value).strip()))
        except Exception:
            parsed = default
        return max(0, parsed)

    def _load_usage_stats(self) -> Dict[str, Any]:
        return self._normalize_usage_stats(self._load_json_file(self.usage_stats_path))

    def _normalize_usage_stats(self, stats: Dict[str, Any]) -> Dict[str, Any]:
        today = self._today_key()
        if not isinstance(stats, dict) or stats.get("date") != today:
            return {"date": today, "total": 0, "users": {}}

        users = stats.get("users")
        if not isinstance(users, dict):
            users = {}

        normalized_users = {}
        for raw_user_id, raw_record in users.items():
            user_id = str(raw_user_id or "").strip()
            if not user_id:
                continue
            record = raw_record if isinstance(raw_record, dict) else {"count": raw_record}
            count = self._to_nonnegative_int(record.get("count", 0))
            bonus = self._to_nonnegative_int(record.get("bonus", 0))
            checkin_at = self._to_nonnegative_int(record.get("checkin_at", 0))
            normalized_record = {
                "user_id": user_id,
                "count": count,
                "bonus": bonus,
                "checkin_at": checkin_at,
                "last_at": self._to_nonnegative_int(record.get("last_at", 0)),
            }
            for key in ("display_name", "group_id", "access_level"):
                value = str(record.get(key, "")).strip()
                if value:
                    normalized_record[key] = value
            normalized_users[user_id] = normalized_record

        return {
            "date": today,
            "total": sum(record["count"] for record in normalized_users.values()),
            "users": normalized_users,
        }

    def _current_usage_stats(self) -> Dict[str, Any]:
        with self._usage_lock:
            self._usage_stats = self._normalize_usage_stats(self._usage_stats)
            return self._usage_stats

    def _persist_usage_stats(self) -> None:
        with self._usage_lock:
            os.makedirs(self.data_dir, exist_ok=True)
            tmp_path = f"{self.usage_stats_path}.{uuid.uuid4().hex}.tmp"
            try:
                with open(tmp_path, "w", encoding="utf-8") as file:
                    json.dump(self._current_usage_stats(), file, ensure_ascii=False, indent=4)
                os.replace(tmp_path, self.usage_stats_path)
            except Exception as exc:
                logger.error(f"[OmniDraw] 生图统计保存失败: {exc}", exc_info=True)
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass

    def _usage_stats_for_page(self) -> Dict[str, Any]:
        with self._usage_lock:
            stats = copy.deepcopy(self._normalize_usage_stats(self._usage_stats))
            self._usage_stats = copy.deepcopy(stats)
        users = sorted(
            stats.get("users", {}).values(),
            key=lambda item: (-self._to_nonnegative_int(item.get("count", 0)), str(item.get("user_id", ""))),
        )
        limit = self._daily_image_limit()
        return {
            "date": stats.get("date", self._today_key()),
            "total": stats.get("total", 0),
            "users": users,
            "quota": {
                "enabled": limit > 0,
                "daily_limit": limit,
                "checkin_enabled": bool(getattr(self.plugin_config, "enable_checkin", False)),
                "checkin_bonus_min": self._to_nonnegative_int(getattr(self.plugin_config, "checkin_bonus_min", 1), 1),
                "checkin_bonus_max": self._to_nonnegative_int(getattr(self.plugin_config, "checkin_bonus_max", 3), 3),
            },
        }

    def _clean_runtime_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(config, dict):
            return {}

        def strip_template_keys(value: Any) -> Any:
            if isinstance(value, dict):
                return {key: strip_template_keys(item) for key, item in value.items() if key != "__template_key"}
            if isinstance(value, list):
                return [strip_template_keys(item) for item in value]
            return copy.deepcopy(value)

        cleaned = {key: strip_template_keys(value) for key, value in config.items() if key in CONFIG_KEYS}
        for section in ("providers", "video_providers"):
            providers = cleaned.get(section)
            if not isinstance(providers, list):
                continue
            for provider in providers:
                if not isinstance(provider, dict):
                    continue
                if "api_keys" not in provider:
                    for legacy_key in LEGACY_PROVIDER_API_KEY_KEYS:
                        if legacy_key in provider:
                            provider["api_keys"] = provider[legacy_key]
                            break
                for legacy_key in LEGACY_PROVIDER_API_KEY_KEYS:
                    provider.pop(legacy_key, None)

        presets = cleaned.get("presets")
        if isinstance(presets, list):
            filtered_presets = []
            for preset in presets:
                if isinstance(preset, dict):
                    preset_name = str(preset.get("name", "")).strip()
                elif isinstance(preset, str):
                    separator = ":" if ":" in preset else ("：" if "：" in preset else "")
                    preset_name = preset.split(separator, 1)[0].strip() if separator else ""
                else:
                    preset_name = ""
                if preset_name in RESERVED_PRESET_NAMES:
                    logger.warning(f"[OmniDraw] 已忽略与内置指令同名的预设: {preset_name}")
                    continue
                filtered_presets.append(preset)
            cleaned["presets"] = filtered_presets
        self._sync_native_active_persona_upload(cleaned)
        return cleaned

    def _merge_config_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        def merge(base: Any, updates: Any) -> Any:
            if isinstance(base, dict) and isinstance(updates, dict):
                merged = copy.deepcopy(base)
                for key, value in updates.items():
                    merged[key] = merge(merged.get(key), value)
                return merged
            return copy.deepcopy(updates)

        return merge(self.raw_config, payload)

    def _api_key_lines(self, value: Any) -> List[str]:
        if isinstance(value, (list, tuple)):
            values = value
        else:
            values = str(value or "").replace("\r", "\n").split("\n")
        return [str(item).strip() for item in values if str(item).strip()]

    def _mask_api_key(self, value: Any) -> str:
        key = str(value or "").strip()
        if not key:
            return ""
        suffix = key[-4:] if len(key) >= 4 else ""
        return f"{MASKED_API_KEY_PREFIX}{suffix}"

    def _mask_config_api_keys(self, config: Dict[str, Any]) -> None:
        for section in ("providers", "video_providers"):
            providers = config.get(section)
            if not isinstance(providers, list):
                continue
            for provider in providers:
                if not isinstance(provider, dict):
                    continue
                keys = self._api_key_lines(provider.get("api_keys", ""))
                provider["api_keys"] = "\n".join(self._mask_api_key(key) for key in keys)
                provider["api_keys_configured"] = bool(keys)

    def _restore_masked_api_keys(self, payload: Dict[str, Any]) -> None:
        for section in ("providers", "video_providers"):
            incoming = payload.get(section)
            existing = self.raw_config.get(section, [])
            if not isinstance(incoming, list) or not isinstance(existing, list):
                continue
            existing_by_id = {
                str(item.get("id", "")).strip(): self._api_key_lines(item.get("api_keys", ""))
                for item in existing
                if isinstance(item, dict)
            }
            for provider in incoming:
                if not isinstance(provider, dict):
                    continue
                if "api_keys" not in provider:
                    continue
                provider_id = str(provider.get("id", "")).strip()
                old_keys = list(existing_by_id.get(provider_id, []))
                new_keys = self._api_key_lines(provider.get("api_keys", ""))
                restored = []
                unmatched_old_keys = list(old_keys)
                for key in new_keys:
                    if key.startswith(MASKED_API_KEY_PREFIX):
                        matched_index = next(
                            (
                                index
                                for index, old_key in enumerate(unmatched_old_keys)
                                if self._mask_api_key(old_key) == key
                            ),
                            None,
                        )
                        if matched_index is not None:
                            restored.append(unmatched_old_keys.pop(matched_index))
                    else:
                        restored.append(key)
                # _conf_schema.json declares api_keys as text (a string). Writing the
                # list back makes the dashboard reject the whole plugin config with
                # "expected string, got list". Join here; every reader (_api_key_lines,
                # _split_csv_or_lines and the page textarea) already accepts both forms.
                provider["api_keys"] = "\n".join(restored)
                provider.pop("api_keys_configured", None)

    def _sync_native_active_persona_upload(self, config: Dict[str, Any]) -> None:
        persona_config = config.get("persona_config")
        if not isinstance(persona_config, dict):
            return

        upload_refs = self._as_config_list(
            persona_config.get("persona_ref_image") or persona_config.get("persona_ref_images")
        )
        if not any(self._is_native_file_ref(ref) for ref in upload_refs):
            return

        profiles = persona_config.get("profiles")
        if not isinstance(profiles, list) or not profiles:
            profiles = [{
                "id": persona_config.get("active_persona_id") or "default",
                "persona_name": persona_config.get("persona_name", "默认助理"),
                "persona_base_prompt": persona_config.get("persona_base_prompt", ""),
                "persona_ref_image": [],
            }]
            persona_config["profiles"] = profiles

        active_profile = self._find_active_persona_profile(persona_config, profiles)
        if active_profile is not None:
            active_profile["persona_ref_image"] = upload_refs

    def _as_config_list(self, value: Any) -> List[Any]:
        if isinstance(value, list):
            return [item for item in value if item]
        if isinstance(value, tuple):
            return [item for item in value if item]
        return [value] if value else []

    def _find_active_persona_profile(self, persona_config: Dict[str, Any], profiles: List[Any]) -> Optional[Dict[str, Any]]:
        active_id = str(persona_config.get("active_persona_id") or "").strip().lower()
        dict_profiles = [profile for profile in profiles if isinstance(profile, dict)]
        if not dict_profiles:
            return None
        if active_id:
            for profile in dict_profiles:
                if str(profile.get("id") or "").strip().lower() == active_id:
                    return profile
        return dict_profiles[0]

    def _is_native_file_ref(self, image_ref: Any) -> bool:
        return str(image_ref or "").replace("\\", "/").lstrip("/").startswith("files/")

    def _native_file_ref_for_config(self, image_ref: Any) -> str:
        if not image_ref:
            return ""
        normalized = str(image_ref).replace("\\", "/").lstrip("/")
        if normalized.startswith(NATIVE_ACTIVE_PERSONA_FILE_PREFIX):
            return normalized
        if not os.path.isabs(str(image_ref)):
            return ""

        plugin_data_dir = os.path.abspath(self.data_dir)
        abs_ref = os.path.abspath(str(image_ref))
        try:
            common = os.path.commonpath([plugin_data_dir, abs_ref])
        except ValueError:
            return ""
        if common != plugin_data_dir:
            return ""
        rel_ref = os.path.relpath(abs_ref, plugin_data_dir).replace("\\", "/")
        if rel_ref.startswith(NATIVE_ACTIVE_PERSONA_FILE_PREFIX):
            return rel_ref
        # Pages 上传的参考图落在 persona_refs/ 下，原生页的 file 字段也可能返回
        # files/xxx.png。以前只认 files/persona_config/persona_ref_image/ 前缀，
        # 这些图在原生配置页里回显为空，看起来就像「参考图没保存」。
        if os.path.isfile(abs_ref):
            return rel_ref
        return ""

    def _native_active_persona_file_refs(self, persona_config: Dict[str, Any]) -> List[str]:
        profiles = persona_config.get("profiles")
        if not isinstance(profiles, list):
            return []
        active_profile = self._find_active_persona_profile(persona_config, profiles)
        if not active_profile:
            return []
        refs = []
        for ref in self._as_config_list(active_profile.get("persona_ref_image")):
            native_ref = self._native_file_ref_for_config(ref)
            if native_ref and native_ref not in refs:
                refs.append(native_ref)
        return refs

    def _config_for_native_page(self) -> Dict[str, Any]:
        native_config = copy.deepcopy(self.raw_config)

        def mark_template_items(items: Any, template_key: str) -> List[Any]:
            if not isinstance(items, list):
                return []
            marked = []
            for item in items:
                if isinstance(item, dict):
                    item = copy.deepcopy(item)
                    item["__template_key"] = str(item.get("__template_key") or template_key)
                marked.append(item)
            return marked

        native_config["providers"] = mark_template_items(native_config.get("providers", []), "image_provider")
        native_config["video_providers"] = mark_template_items(native_config.get("video_providers", []), "video_provider")

        persona_config = native_config.get("persona_config")
        if isinstance(persona_config, dict):
            persona_config["profiles"] = mark_template_items(persona_config.get("profiles", []), "persona")
            persona_config["persona_ref_image"] = self._native_active_persona_file_refs(persona_config)
        return native_config

    def _has_config_payload(self, config: Dict[str, Any]) -> bool:
        if not isinstance(config, dict):
            return False
        if config.get("providers") or config.get("video_providers") or config.get("presets"):
            return True
        if config.get("verbose_report"):
            return True

        permission_config = config.get("permission_config")
        if isinstance(permission_config, dict):
            for key in (
                "usable_users",
                "access_users",
                "use_whitelist",
                "allowed_users",
                "unlimited_users",
                "user_whitelist",
                "blocked_users",
                "user_blacklist",
                "unlimited_groups",
                "group_whitelist",
            ):
                if str(permission_config.get(key, "")).strip():
                    return True

        usage_config = config.get("usage_config")
        if isinstance(usage_config, dict):
            if bool(usage_config.get("enable_daily_limit")):
                return True
            if self._to_nonnegative_int(usage_config.get("daily_image_limit", 20), 20) != 20:
                return True
            if bool(usage_config.get("enable_checkin")):
                return True
            if self._to_nonnegative_int(usage_config.get("checkin_bonus_min", 1), 1) != 1:
                return True
            if self._to_nonnegative_int(usage_config.get("checkin_bonus_max", 3), 3) != 3:
                return True

        cache_config = config.get("cache_config")
        if isinstance(cache_config, dict):
            if bool(cache_config.get("enable_scheduled_cleanup")):
                return True
            if self._to_nonnegative_int(
                cache_config.get("scheduled_cleanup_interval_hours", DEFAULT_CACHE_CLEANUP_INTERVAL_HOURS),
                DEFAULT_CACHE_CLEANUP_INTERVAL_HOURS,
            ) != DEFAULT_CACHE_CLEANUP_INTERVAL_HOURS:
                return True
            if bool(cache_config.get("enable_size_limit_cleanup")):
                return True
            if self._to_nonnegative_int(
                cache_config.get("max_cache_size_mb", DEFAULT_MAX_CACHE_SIZE_MB),
                DEFAULT_MAX_CACHE_SIZE_MB,
            ) != DEFAULT_MAX_CACHE_SIZE_MB:
                return True

        reply_config = config.get("reply_config")
        if isinstance(reply_config, dict):
            reply_defaults = {
                "draw_pending_message": DEFAULT_DRAW_PENDING_MESSAGE,
                "selfie_pending_message": DEFAULT_SELFIE_PENDING_MESSAGE,
                "draw_error_message": DEFAULT_DRAW_ERROR_MESSAGE,
                "selfie_error_message": DEFAULT_SELFIE_ERROR_MESSAGE,
            }
            for key, default in reply_defaults.items():
                value = str(reply_config.get(key, "")).strip()
                if value and value != default:
                    return True

        router_config = config.get("router_config")
        if isinstance(router_config, dict):
            route_defaults = {
                "chain_text2img": "node_1",
                "chain_selfie": "node_1",
                "chain_video": "video_node_1",
            }
            for key, default in route_defaults.items():
                value = router_config.get(key)
                if value not in (None, "", default):
                    return True

        optimizer_config = config.get("optimizer_config")
        if isinstance(optimizer_config, dict):
            optimizer_defaults = {
                "enable_optimizer": True,
                "optimizer_style": "手机日常原生感",
                "chain_optimizer": "node_1",
                "optimizer_model": "gpt-4o-mini",
                "optimizer_timeout": 15,
                "max_batch_count": 0,
                "optimizer_custom_prompt": "",
            }
            for key, default in optimizer_defaults.items():
                value = optimizer_config.get(key)
                if value not in (None, "", default):
                    return True

        persona_config = config.get("persona_config")
        if isinstance(persona_config, dict):
            if persona_config.get("active_persona_id") not in (None, "", "default"):
                return True
            profiles = persona_config.get("profiles")
            if isinstance(profiles, list) and profiles:
                for index, profile in enumerate(profiles):
                    if not isinstance(profile, dict):
                        continue
                    default_name = "默认助理" if index == 0 else f"人设 {index + 1}"
                    if str(profile.get("id", "")).strip() not in ("", "default" if index == 0 else f"persona_{index + 1}"):
                        return True
                    if str(profile.get("persona_name", "")).strip() not in ("", default_name):
                        return True
                    if str(profile.get("persona_base_prompt", "")).strip():
                        return True
                    if profile.get("persona_ref_image"):
                        return True
            if str(persona_config.get("persona_name", "")).strip() not in ("", "默认助理"):
                return True
            if str(persona_config.get("persona_base_prompt", "")).strip():
                return True
            if persona_config.get("persona_ref_image") or persona_config.get("persona_ref_images"):
                return True
        return False

    @staticmethod
    def _merge_dicts(base: Any, updates: Any) -> Any:
        """深合并：updates 覆盖 base 的同名键，base 独有的键保留。"""
        if isinstance(base, dict) and isinstance(updates, dict):
            merged = copy.deepcopy(base)
            for key, value in updates.items():
                merged[key] = OmniDrawPlugin._merge_dicts(merged.get(key), value)
            return merged
        return copy.deepcopy(updates)

    def _load_initial_config(self, fallback_config: Dict[str, Any]) -> Dict[str, Any]:
        native_config = self._clean_runtime_config(dict(fallback_config)) if isinstance(fallback_config, dict) else {}
        native_has_payload = self._has_config_payload(native_config)
        persisted_config = self._clean_runtime_config(self._load_json_file(self.config_path))
        persisted_has_payload = self._has_config_payload(persisted_config)

        # 插件自己的持久化配置是权威来源；原生配置只作为首次安装的种子和镜像。
        # 但如果面板刚改过原生配置（比自存档新），要采纳它——只是不能整体替换：
        # AstrBot 有时会把原生文件重写成缺字段的默认值，整体替换会把用户设置冲掉，
        # 所以以自存档为底、用原生覆盖同名键，原生没有的键（例如 chibi_config）保留。
        native_mtime = getattr(self, "_native_config_mtime", None)
        persist_mtime = getattr(self, "_persist_config_mtime", None)
        native_is_newer = (
            isinstance(native_mtime, (int, float))
            and isinstance(persist_mtime, (int, float))
            and native_mtime > persist_mtime
        )
        if persisted_has_payload and native_has_payload and native_is_newer:
            return self._merge_dicts(persisted_config, native_config)
        if persisted_has_payload:
            return persisted_config
        if native_has_payload:
            return native_config
        if native_config:
            return native_config
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as file:
                    data = json.load(file)
                if isinstance(data, dict):
                    return self._clean_runtime_config(data)
                logger.warning("[OmniDraw] 本地配置不是 JSON 对象，已回退到 AstrBot 原生配置。")
            except Exception as exc:
                logger.error(f"[OmniDraw] 读取本地持久化配置失败: {exc}", exc_info=True)
        return native_config

    def _apply_runtime_config(self, raw_config: Dict[str, Any]) -> None:
        previous = getattr(self, "plugin_config", None)
        candidate = self._clean_runtime_config(raw_config if isinstance(raw_config, dict) else {})
        config = PluginConfig.from_dict(candidate, self.data_dir, cleanup_persona_refs=False)
        for legacy_key in LEGACY_PERSONA_CONFIG_KEYS:
            candidate.pop(legacy_key, None)
        managers = PersonaManager(config), VideoManager(config), PromptOptimizer(config)
        self.raw_config = candidate
        self.plugin_config = config
        self.persona_manager, self.video_manager, self.prompt_optimizer = managers
        schedule_fields = ("enable_scheduled_cleanup", "scheduled_cleanup_interval_hours")
        size_fields = ("enable_size_limit_cleanup", "max_cache_size_mb")
        if previous is None or any(getattr(previous, key) != getattr(config, key) for key in schedule_fields):
            self._restart_cache_cleanup_task()
        if previous is None or any(getattr(previous, key) != getattr(config, key) for key in size_fields):
            self._prune_cache_if_needed("config_reload")

    def _cleanup_persona_refs(self) -> None:
        # Delete retired references only after the new configuration has committed.
        try:
            active_refs = [ref for profile in self.plugin_config.personas for ref in profile.ref_images]
            _cleanup_unused_persona_refs(os.path.join(self.data_dir, "persona_refs"), active_refs)
        except Exception as exc:
            logger.warning(f"[OmniDraw] 清理未使用的人设参考图失败，已保留文件: {exc}")

    def _prepare_runtime_config(self, raw_config: Dict[str, Any]) -> Dict[str, Any]:
        candidate = self._clean_runtime_config(raw_config if isinstance(raw_config, dict) else {})
        PluginConfig.from_dict(candidate, self.data_dir, cleanup_persona_refs=False)
        for legacy_key in LEGACY_PERSONA_CONFIG_KEYS:
            candidate.pop(legacy_key, None)
        return candidate

    def _persist_config(self) -> None:
        with self._config_lock:
            os.makedirs(self.data_dir, exist_ok=True)
            tmp_path = f"{self.config_path}.{uuid.uuid4().hex}.tmp"
            try:
                with open(tmp_path, "w", encoding="utf-8") as file:
                    json.dump(self.raw_config, file, ensure_ascii=False, indent=4)
                os.replace(tmp_path, self.config_path)
                self._persist_config_mtime = self._get_mtime(self.config_path)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

    def _safe_update_context_config(self) -> None:
        if self._native_config is not None and hasattr(self._native_config, "save_config"):
            try:
                previous_native = copy.deepcopy(dict(self._native_config))
            except Exception:
                previous_native = {}
            try:
                native_config = self._config_for_native_page()
                self._native_config.clear()
                self._native_config.update(native_config)
                self._native_config.save_config()
                self._native_config_stamp = self._file_stamp(self._native_config_path)
                self._native_config_mtime = self._get_mtime(self._native_config_path)
                self._native_config_signature = self._file_signature(self._native_config_path)
                return
            except Exception as exc:
                try:
                    self._native_config.clear()
                    self._native_config.update(previous_native)
                except Exception:
                    pass
                logger.warning(f"[OmniDraw] AstrBot 原生配置同步失败，已保留本地持久化配置: {exc}")

        if not hasattr(self.context, "update_config"):
            return
        try:
            self.context.update_config(self.raw_config)
        except Exception as exc:
            logger.warning(f"[OmniDraw] AstrBot 主配置同步失败，已保留本地持久化配置: {exc}")

    def _refresh_from_native_config_if_changed(self) -> None:
        if not self._native_config_path:
            return
        stamp = self._file_stamp(self._native_config_path)
        if stamp is not None and stamp == getattr(self, "_native_config_stamp", None):
            return
        with self._config_lock:
            stamp = self._file_stamp(self._native_config_path)
            if stamp is not None and stamp == getattr(self, "_native_config_stamp", None):
                return
            current_mtime = self._get_mtime(self._native_config_path)
            current_signature = self._file_signature(self._native_config_path)
            if current_signature and current_signature == self._native_config_signature:
                self._native_config_stamp = stamp
                self._native_config_mtime = current_mtime
                return
            native_config = self._clean_runtime_config(self._load_json_file(self._native_config_path))
            if not native_config:
                self._native_config_stamp = stamp
                self._native_config_mtime = current_mtime
                self._native_config_signature = current_signature
                return
            previous_raw = copy.deepcopy(self.raw_config)
            previous_runtime = (
                self.plugin_config,
                self.persona_manager,
                self.video_manager,
                self.prompt_optimizer,
            )
            persisted_candidate = False
            try:
                # 合并而不是整体替换：原生缺字段时不要冲掉自存档里的设置
                candidate = self._prepare_runtime_config(
                    self._merge_dicts(self.raw_config, native_config)
                )
                if candidate != self.raw_config:
                    self.raw_config = candidate
                    self._persist_config()
                    persisted_candidate = True
                    self._apply_runtime_config(candidate)
                self._native_config_stamp = stamp
                self._native_config_mtime = current_mtime
                self._native_config_signature = current_signature
                if self._native_config is not None:
                    self._native_config.clear()
                    self._native_config.update(self._config_for_native_page())
                logger.info("[OmniDraw] 已从 AstrBot 原生配置热同步最新设置。")
            except Exception:
                self.raw_config = previous_raw
                (
                    self.plugin_config,
                    self.persona_manager,
                    self.video_manager,
                    self.prompt_optimizer,
                ) = previous_runtime
                if persisted_candidate:
                    try:
                        self._persist_config()
                    except Exception as rollback_exc:
                        logger.error(f"[OmniDraw] 原生配置热同步回滚持久化失败: {rollback_exc}", exc_info=True)
                raise
            self._cleanup_persona_refs()

    def _read_page_config(self, compact: bool) -> Dict[str, Any]:
        with self._config_lock:
            self._refresh_from_native_config_if_changed()
            return self._config_for_page(compact=compact)

    async def get_config_handler(self):
        self._event_loop = asyncio.get_running_loop()
        config = await asyncio.to_thread(self._read_page_config, False)
        return jsonify(config)

    async def get_page_config_handler(self):
        self._event_loop = asyncio.get_running_loop()
        config = await asyncio.to_thread(self._read_page_config, True)
        return jsonify(config)

    async def get_usage_stats_handler(self):
        self._event_loop = asyncio.get_running_loop()
        await asyncio.to_thread(self._refresh_from_native_config_if_changed)
        stats = await asyncio.to_thread(self._usage_stats_for_page)
        return jsonify({"success": True, "stats": stats})

    async def get_cache_stats_handler(self):
        self._event_loop = asyncio.get_running_loop()
        await asyncio.to_thread(self._refresh_from_native_config_if_changed)
        stats = await asyncio.to_thread(self._cache_stats_for_page)
        return jsonify({"success": True, "stats": stats})

    def _config_for_page(self, compact: bool = False) -> Dict[str, Any]:
        page_config = copy.deepcopy(self.raw_config)
        self._mask_config_api_keys(page_config)
        persona_config = page_config.get("persona_config")
        if not isinstance(persona_config, dict):
            return page_config

        profiles = persona_config.get("profiles")
        if isinstance(profiles, list):
            for profile in profiles:
                if not isinstance(profile, dict):
                    continue
                raw_profile_images = profile.get("persona_ref_image", [])
                if not isinstance(raw_profile_images, list):
                    raw_profile_images = [raw_profile_images] if raw_profile_images else []
                profile["persona_ref_image"] = self._image_refs_for_page(raw_profile_images, compact=compact)

        raw_images = persona_config.get("persona_ref_image", [])
        if not isinstance(raw_images, list):
            raw_images = [raw_images] if raw_images else []
        persona_config["persona_ref_image"] = self._image_refs_for_page(raw_images, compact=compact)
        return page_config

    def _page_persona_refs(self) -> Dict[str, Any]:
        persona = self.raw_config.get("persona_config", {})
        return {
            "profiles": [{
                "id": profile.get("id", ""),
                "persona_ref_image": self._image_refs_for_page(profile.get("persona_ref_image", []), compact=True),
            } for profile in persona.get("profiles", []) if isinstance(profile, dict)],
            "persona_ref_image": self._image_refs_for_page(persona.get("persona_ref_image", []), compact=True),
        }

    def _image_refs_for_page(self, image_refs: Iterable[Any], compact: bool = False) -> List[str]:
        refs = []
        for image_ref in image_refs:
            if not image_ref:
                continue
            page_ref = self._image_ref_for_page(image_ref, compact=compact)
            if page_ref:
                refs.append(page_ref)
        return refs

    def _image_ref_for_page(self, image_ref: str, compact: bool = False) -> str:
        image_ref = str(image_ref)
        resolved_preview = self._resolve_page_image_ref(image_ref)
        if resolved_preview:
            image_ref = resolved_preview
        elif self._is_page_image_preview_ref(image_ref):
            return ""

        if image_ref.lower().startswith(("http://", "https://")):
            parsed = urlparse(image_ref)
            if parsed.username or parsed.password:
                return ""
            return image_ref
        if image_ref.lower().startswith("data:image"):
            try:
                data, content_type = split_data_url(image_ref)
                if len(data) > PAGE_PREVIEW_IMAGE_BYTES or not self._looks_like_image_bytes(data[:32]):
                    return ""
                return f"data:{content_type};base64,{base64.b64encode(data).decode('ascii')}"
            except (ValueError, binascii.Error):
                return ""
        if not self._is_safe_page_image_path(image_ref):
            return ""
        try:
            if compact or os.path.getsize(image_ref) > PAGE_PREVIEW_IMAGE_BYTES:
                return self._local_image_preview_url(image_ref)
            mime_type = mimetypes.guess_type(image_ref)[0] or "image/png"
            with open(image_ref, "rb") as file:
                encoded = base64.b64encode(file.read()).decode("utf-8")
            return f"data:{mime_type};base64,{encoded}"
        except OSError:
            return ""

    def _is_safe_page_image_path(self, image_path: str) -> bool:
        try:
            path = self._validate_local_image_path(image_path, self.data_dir)
            return bool(path and os.path.isfile(path))
        except (OSError, ValueError, TypeError):
            return False

    def _load_page_image_secret(self) -> str:
        # 预览 token 由这个密钥派生。以前每次启动都随机生成，重启后旧页面上
        # 的 ?token=... 全部失效，保存参考图时会报「预览已失效」。落盘复用即可。
        secret_path = os.path.join(self.data_dir, ".page_image_secret")
        try:
            with open(secret_path, "r", encoding="utf-8") as file:
                secret = file.read().strip()
            if len(secret) >= 32:
                return secret
        except OSError:
            pass
        secret = uuid.uuid4().hex
        try:
            with open(secret_path, "w", encoding="utf-8") as file:
                file.write(secret)
        except OSError as exc:
            logger.warning(f"[OmniDraw] 参考图预览密钥写入失败，重启后需刷新配置页: {exc}")
        return secret

    def _local_image_preview_url(self, image_ref: str) -> str:
        abs_path = os.path.abspath(image_ref)
        token = hashlib.sha256(f"{self._page_image_secret}\0{abs_path}".encode("utf-8")).hexdigest()
        with self._page_image_lock:
            self._page_image_tokens.pop(token, None)
            self._page_image_tokens[token] = abs_path
            while len(self._page_image_tokens) > MAX_PAGE_IMAGE_TOKENS:
                self._page_image_tokens.pop(next(iter(self._page_image_tokens)))
        return f"/{PLUGIN_NAME}/get_image?token={token}"

    def _is_page_image_preview_ref(self, image_ref: str) -> bool:
        return f"{PLUGIN_NAME}/get_image" in str(image_ref)

    def _extract_page_image_token(self, image_ref: str) -> str:
        if not self._is_page_image_preview_ref(image_ref):
            return ""
        try:
            parsed = urlparse(str(image_ref))
            token = parse_qs(parsed.query).get("token", [""])[0]
        except Exception:
            token = ""
        return str(token).strip()

    def _resolve_page_image_ref(self, image_ref: str) -> str:
        token = self._extract_page_image_token(image_ref)
        if not token:
            return ""
        with self._page_image_lock:
            image_path = self._page_image_tokens.get(token, "")
        return image_path if image_path and os.path.exists(image_path) else ""

    def _normalize_saved_page_images(self, config: Dict[str, Any]) -> None:
        persona_config = config.get("persona_config")
        if not isinstance(persona_config, dict):
            return

        def normalize_refs(value: Any) -> List[str]:
            if isinstance(value, list):
                raw_refs = value
            elif value:
                raw_refs = [value]
            else:
                raw_refs = []

            refs = []
            for ref in raw_refs:
                ref_str = str(ref or "")
                if not ref_str:
                    continue
                if self._is_page_image_preview_ref(ref_str):
                    resolved = self._resolve_page_image_ref(ref_str)
                    if not resolved or not self._is_safe_page_image_path(resolved):
                        raise ValueError("参考图预览已失效，请刷新配置页后重试；原配置未修改。")
                    refs.append(resolved)
                    continue
                refs.append(ref_str)
            return refs

        persona_config["persona_ref_image"] = normalize_refs(persona_config.get("persona_ref_image", []))
        # Q版参考图同样是图片路径，必须走同样的解析与安全校验；
        # 它存的是多行文本，这里按行拆开归一化再拼回。
        chibi_config = persona_config.get("chibi_config")
        if isinstance(chibi_config, dict):
            raw_chibi = str(chibi_config.get("chibi_ref_image", "") or "")
            chibi_lines = [item.strip() for item in raw_chibi.replace("\r", "\n").split("\n") if item.strip()]
            if chibi_lines:
                chibi_config["chibi_ref_image"] = "\n".join(normalize_refs(chibi_lines))
        profiles = persona_config.get("profiles", [])
        if isinstance(profiles, list):
            for profile in profiles:
                if isinstance(profile, dict):
                    profile["persona_ref_image"] = normalize_refs(profile.get("persona_ref_image", []))

    async def get_image_handler(self):
        token = str(request.args.get("token", "")).strip()
        with self._page_image_lock:
            image_path = self._page_image_tokens.get(token)
        if not image_path or not self._is_safe_page_image_path(image_path):
            return jsonify({"success": False, "message": "参考图预览已失效，请刷新配置页。"}), 404

        if request.args.get("format") == "data_url":
            # AstrBot's Page bridge transports JSON, not binary fetch responses.
            data_url = await asyncio.to_thread(self._image_ref_for_page, image_path)
            if not data_url.startswith("data:image/"):
                return jsonify({"success": False, "message": "参考图无法预览。"}), 413
            return jsonify({"success": True, "data_url": data_url})

        mime_type = mimetypes.guess_type(image_path)[0] or "image/png"
        return await send_file(image_path, mimetype=mime_type)

    async def generate_image_for_plugin_handler(self):
        content_length = getattr(request, "content_length", None)
        if content_length and content_length > MAX_PLUGIN_REQUEST_BYTES:
            return jsonify({"success": False, "message": "请求体超过大小限制。", "images": []}), 413
        payload = await request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"success": False, "message": "请求体必须是 JSON 对象。"}), 400

        try:
            prompt_value = str(payload.get("prompt", payload.get("action", "")) or "")
            extra_params_value = str(payload.get("extra_params", "") or "")
            if len(prompt_value) > MAX_PROMPT_CHARS or len(extra_params_value) > MAX_EXTRA_PARAMS_CHARS:
                return jsonify({"success": False, "message": "提示词或附加参数过长。", "images": []}), 413
            result = await self.generate_images_for_plugin(
                prompt=prompt_value,
                count=payload.get("count", 1),
                aspect_ratio=str(payload.get("aspect_ratio", "") or ""),
                size=str(payload.get("size", payload.get("resolution", "")) or ""),
                extra_params=extra_params_value,
                refs=payload.get("refs", payload.get("user_refs", [])),
                mode="selfie" if "selfie" in payload and self._plugin_bool(payload.get("selfie"), default=False) else str(
                    payload.get("mode", payload.get("chain_type", payload.get("type", ""))) or ""
                ),
                event=None,
                record_usage=False,
                use_gif=self._plugin_bool(payload.get("use_gif"), default=False),
                frame_count=payload.get("frame_count", 9),
                frame_duration_ms=payload.get("frame_duration_ms", 200),
            )
            status_code = 200 if result.get("success") else 500
            return jsonify(result), status_code
        except Exception as exc:
            logger.error(f"[OmniDraw] 插件生图 API 失败: {exc}", exc_info=True)
            return jsonify({
                "success": False,
                "message": f"画图失败 ({self._safe_plugin_error_message(exc)})。",
                "images": [],
            }), 500

    async def _run_config_operation(self, operation: Callable[..., Any], *args: Any) -> Any:
        self._event_loop = asyncio.get_running_loop()
        save_task = asyncio.create_task(asyncio.to_thread(operation, *args))
        try:
            return await asyncio.shield(save_task)
        except asyncio.CancelledError:
            # A disconnected caller must not abandon a half-finished transaction.
            while not save_task.done():
                try:
                    await asyncio.shield(save_task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not save_task.cancelled() and save_task.exception() is not None:
                logger.error(f"[OmniDraw] 调用方取消后配置操作失败: {save_task.exception()}")
            raise

    async def save_config_handler(self):
        content_length = getattr(request, "content_length", None)
        if content_length and content_length > MAX_CONFIG_REQUEST_BYTES:
            return jsonify({"success": False, "message": "配置请求体超过大小限制。"}), 413
        new_config = await request.get_json(silent=True)
        if not isinstance(new_config, dict):
            return jsonify({"success": False, "message": "配置格式错误：请求体必须是 JSON 对象。"}), 400

        try:
            result = await self._run_config_operation(self._save_page_config, new_config)
        except Exception as exc:
            logger.error(f"[OmniDraw] 配置保存失败: {exc}", exc_info=True)
            return jsonify({
                "success": False,
                "message": f"配置保存失败: {self._safe_plugin_error_message(exc)}",
            }), 400 if isinstance(exc, ValueError) else 500

        logger.info(f"[OmniDraw] 配置已持久化并热重载: {self.config_path}")
        return jsonify(result)

    def _save_page_config(self, new_config: Dict[str, Any]) -> Dict[str, Any]:
        with self._config_lock:
            if getattr(self, "_native_config_path", ""):
                self._refresh_from_native_config_if_changed()
            previous_raw = copy.deepcopy(self.raw_config)
            previous_runtime = (
                self.plugin_config,
                self.persona_manager,
                self.video_manager,
                self.prompt_optimizer,
            )
            persisted_candidate = False
            try:
                new_config = copy.deepcopy(new_config)
                self._normalize_saved_page_images(new_config)
                self._restore_masked_api_keys(new_config)
                candidate = self._prepare_runtime_config(self._merge_config_payload(new_config))
                if candidate == self.raw_config:
                    return {"success": True, "message": "配置已保存，热重载生效。", "persona_refs": self._page_persona_refs()}
                self.raw_config = candidate
                self._persist_config()
                persisted_candidate = True
                self._apply_runtime_config(candidate)
                self._safe_update_context_config()
            except Exception:
                self.raw_config = previous_raw
                (
                    self.plugin_config,
                    self.persona_manager,
                    self.video_manager,
                    self.prompt_optimizer,
                ) = previous_runtime
                if persisted_candidate:
                    try:
                        self._persist_config()
                    except Exception as rollback_exc:
                        logger.error(f"[OmniDraw] 配置回滚持久化失败: {rollback_exc}", exc_info=True)
                raise
            self._cleanup_persona_refs()
            return {"success": True, "message": "配置已保存，热重载生效。", "persona_refs": self._page_persona_refs()}

    async def clear_cache_handler(self):
        self._event_loop = asyncio.get_running_loop()
        await asyncio.to_thread(self._refresh_from_native_config_if_changed)
        result = await asyncio.to_thread(lambda: self._clear_cache_images(reason="webui"))
        stats = await asyncio.to_thread(self._cache_stats_for_page)
        return jsonify({"success": True, "message": "缓存已清理。", "cleanup": result, "stats": stats})

    def _create_background_task(
        self,
        coro: Any,
        kind: str = "generic",
        leased_paths: Optional[Iterable[str]] = None,
    ) -> asyncio.Task:
        leases = self._lease_cache_paths(leased_paths or [])
        if len(self._background_tasks) >= MAX_BACKGROUND_TASKS:
            self._release_cache_paths(leases)
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            raise RuntimeError("后台任务队列已满，请稍后再试。")

        loop = asyncio.get_running_loop()
        if self._background_semaphore is None or self._background_semaphore_loop is not loop:
            self._background_semaphore = asyncio.Semaphore(MAX_ACTIVE_BACKGROUND_TASKS)
            self._background_semaphore_loop = loop

        lifecycle = {"coroutine_started": False, "finalized": False}

        def finalize_lifecycle() -> None:
            if lifecycle["finalized"]:
                return
            lifecycle["finalized"] = True
            if not lifecycle["coroutine_started"]:
                close = getattr(coro, "close", None)
                if callable(close):
                    close()
            self._release_cache_paths(leases)

        async def run_limited() -> None:
            try:
                if kind == "scheduler":
                    lifecycle["coroutine_started"] = True
                    await coro
                    return
                async with self._background_semaphore:
                    lifecycle["coroutine_started"] = True
                    await coro
            finally:
                finalize_lifecycle()

        task = asyncio.create_task(run_limited())
        self._background_tasks.add(task)
        self._background_task_kinds[task] = str(kind or "generic")

        def _cleanup(done_task: asyncio.Task) -> None:
            finalize_lifecycle()
            self._background_tasks.discard(done_task)
            self._background_task_kinds.pop(done_task, None)
            if done_task.cancelled():
                return
            try:
                exc = done_task.exception()
            except asyncio.CancelledError:
                return
            if exc:
                logger.error(
                    f"[OmniDraw] 后台任务异常退出: {exc}",
                    exc_info=(type(exc), exc, exc.__traceback__),
                )

        task.add_done_callback(_cleanup)
        return task

    async def terminate(self):
        if not self._background_tasks:
            return
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
        self._background_task_kinds.clear()
        self._background_semaphore = None
        self._background_semaphore_loop = None
        self._cache_cleanup_task = None
        logger.info("[OmniDraw] 已取消所有后台视频任务。")

    def _cache_dir_paths(self) -> Dict[str, str]:
        return {name: os.path.abspath(os.path.join(self.data_dir, name)) for name in CACHE_DIR_NAMES}

    def _lease_cache_paths(self, paths: Iterable[str]) -> List[str]:
        leased = []
        with self._cache_lease_lock:
            for path in paths or []:
                abs_path = os.path.abspath(str(path or ""))
                if not abs_path:
                    continue
                self._cache_leases[abs_path] = self._cache_leases.get(abs_path, 0) + 1
                leased.append(abs_path)
        return leased

    def _release_cache_paths(self, paths: Iterable[str]) -> None:
        with self._cache_lease_lock:
            for path in paths or []:
                abs_path = os.path.abspath(str(path or ""))
                current = self._cache_leases.get(abs_path, 0)
                if current > 1:
                    self._cache_leases[abs_path] = current - 1
                else:
                    self._cache_leases.pop(abs_path, None)

    def _leased_cache_paths(self) -> set:
        with self._cache_lease_lock:
            return {path for path, count in self._cache_leases.items() if count > 0}

    def _is_cache_image_file(self, file_path: str, root_path: str) -> bool:
        abs_file = os.path.abspath(file_path)
        abs_root = os.path.abspath(root_path)
        try:
            common = os.path.commonpath([abs_root, abs_file])
        except ValueError:
            return False
        if common != abs_root:
            return False
        return os.path.splitext(abs_file)[1].lower() in CACHE_IMAGE_EXTENSIONS

    def _iter_cache_image_files(self) -> List[Dict[str, Any]]:
        files = []
        for cache_name, root_path in self._cache_dir_paths().items():
            if not os.path.isdir(root_path):
                continue
            for current_root, _, filenames in os.walk(root_path):
                abs_current_root = os.path.abspath(current_root)
                try:
                    if os.path.commonpath([root_path, abs_current_root]) != root_path:
                        continue
                except ValueError:
                    continue
                for filename in filenames:
                    file_path = os.path.abspath(os.path.join(abs_current_root, filename))
                    if not self._is_cache_image_file(file_path, root_path):
                        continue
                    try:
                        stat = os.stat(file_path)
                    except OSError:
                        continue
                    if not os.path.isfile(file_path):
                        continue
                    files.append(
                        {
                            "cache_name": cache_name,
                            "path": file_path,
                            "bytes": max(0, int(stat.st_size)),
                            "mtime": float(stat.st_mtime),
                        }
                    )
        return files

    def _format_bytes(self, size: int) -> str:
        value = float(max(0, int(size or 0)))
        for unit in ("B", "KB", "MB", "GB"):
            if value < 1024 or unit == "GB":
                return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
            value /= 1024
        return f"{value:.1f} GB"

    def _cache_stats_for_page(self) -> Dict[str, Any]:
        dir_paths = self._cache_dir_paths()
        dir_stats = {
            name: {
                "count": 0,
                "bytes": 0,
                "human_size": "0 B",
            }
            for name, path in dir_paths.items()
        }

        files = self._iter_cache_image_files()
        for item in files:
            stats = dir_stats.get(item["cache_name"])
            if not stats:
                continue
            stats["count"] += 1
            stats["bytes"] += item["bytes"]

        total_bytes = 0
        total_count = 0
        for stats in dir_stats.values():
            total_bytes += stats["bytes"]
            total_count += stats["count"]
            stats["human_size"] = self._format_bytes(stats["bytes"])

        return {
            "dirs": dir_stats,
            "total": {
                "count": total_count,
                "bytes": total_bytes,
                "human_size": self._format_bytes(total_bytes),
            },
            "targets": list(CACHE_DIR_NAMES),
            "image_extensions": sorted(CACHE_IMAGE_EXTENSIONS),
            "scanned_at": int(time.time()),
        }

    def _delete_cache_files(
        self,
        files: Iterable[Dict[str, Any]],
        reason: str = "manual",
        protected_paths: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        dir_paths = self._cache_dir_paths()
        protected = {os.path.abspath(path) for path in (protected_paths or []) if path}
        protected.update(self._leased_cache_paths())
        result = {
            "reason": reason,
            "deleted_count": 0,
            "deleted_bytes": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "human_deleted_size": "0 B",
            "dirs": {
                name: {"deleted_count": 0, "deleted_bytes": 0, "human_deleted_size": "0 B"}
                for name in CACHE_DIR_NAMES
            },
            "failed": [],
        }

        for item in files:
            cache_name = str(item.get("cache_name", ""))
            file_path = os.path.abspath(str(item.get("path", "")))
            root_path = dir_paths.get(cache_name)
            if not file_path or not root_path or file_path in protected:
                result["skipped_count"] += 1
                continue
            if not self._is_cache_image_file(file_path, root_path):
                result["skipped_count"] += 1
                continue
            try:
                file_size = os.path.getsize(file_path) if os.path.exists(file_path) else int(item.get("bytes", 0))
                with self._cache_lease_lock:
                    if self._cache_leases.get(file_path, 0) > 0:
                        result["skipped_count"] += 1
                        continue
                    os.remove(file_path)
                result["deleted_count"] += 1
                result["deleted_bytes"] += max(0, int(file_size))
                dir_result = result["dirs"].setdefault(
                    cache_name,
                    {"deleted_count": 0, "deleted_bytes": 0, "human_deleted_size": "0 B"},
                )
                dir_result["deleted_count"] += 1
                dir_result["deleted_bytes"] += max(0, int(file_size))
            except OSError as exc:
                result["failed_count"] += 1
                result["failed"].append({"path": file_path, "error": str(exc)})

        result["human_deleted_size"] = self._format_bytes(result["deleted_bytes"])
        for dir_result in result["dirs"].values():
            dir_result["human_deleted_size"] = self._format_bytes(dir_result["deleted_bytes"])
        return result

    def _clear_cache_images(self, reason: str = "manual") -> Dict[str, Any]:
        before = self._cache_stats_for_page()
        result = self._delete_cache_files(self._iter_cache_image_files(), reason=reason)
        result["before"] = before["total"]
        result["after"] = self._cache_stats_for_page()["total"]
        logger.info(
            f"[OmniDraw] 缓存清理完成({reason})：删除 {result['deleted_count']} 个图片文件，"
            f"释放 {result['human_deleted_size']}。"
        )
        return result

    def _cache_size_limit_bytes(self) -> int:
        configured_mb = self._to_nonnegative_int(
            getattr(self.plugin_config, "max_cache_size_mb", DEFAULT_MAX_CACHE_SIZE_MB),
            DEFAULT_MAX_CACHE_SIZE_MB,
        )
        return max(1, configured_mb) * 1024 * 1024

    def _prune_cache_if_needed(
        self,
        trigger: str = "auto",
        protected_paths: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        if not getattr(self.plugin_config, "enable_size_limit_cleanup", False):
            return {"skipped": True, "reason": "size_limit_disabled"}

        files = self._iter_cache_image_files()
        total_bytes = sum(item["bytes"] for item in files)
        limit_bytes = self._cache_size_limit_bytes()
        if total_bytes <= limit_bytes:
            return {"skipped": True, "reason": "under_limit", "total_bytes": total_bytes, "limit_bytes": limit_bytes}

        protected = {os.path.abspath(path) for path in (protected_paths or []) if path}
        protected.update(self._leased_cache_paths())
        candidates = sorted(files, key=lambda item: (item.get("mtime", 0), item.get("path", "")))
        delete_files = []
        remaining_bytes = total_bytes
        for item in candidates:
            if remaining_bytes <= limit_bytes:
                break
            file_path = os.path.abspath(str(item.get("path", "")))
            if file_path in protected:
                continue
            delete_files.append(item)
            remaining_bytes -= item["bytes"]

        if not delete_files:
            return {
                "skipped": True,
                "reason": "only_protected_files_over_limit",
                "total_bytes": total_bytes,
                "limit_bytes": limit_bytes,
            }

        result = self._delete_cache_files(delete_files, reason=f"size_limit:{trigger}", protected_paths=protected)
        result["before"] = {"bytes": total_bytes, "human_size": self._format_bytes(total_bytes), "count": len(files)}
        result["after"] = self._cache_stats_for_page()["total"]
        logger.info(
            f"[OmniDraw] 缓存达到上限，自动清理 {result['deleted_count']} 个图片文件，"
            f"释放 {result['human_deleted_size']}。"
        )
        return result

    def _cache_cleanup_interval_seconds(self) -> int:
        configured_hours = self._to_nonnegative_int(
            getattr(self.plugin_config, "scheduled_cleanup_interval_hours", DEFAULT_CACHE_CLEANUP_INTERVAL_HOURS),
            DEFAULT_CACHE_CLEANUP_INTERVAL_HOURS,
        )
        return max(1, configured_hours) * 3600

    def _restart_cache_cleanup_task(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        owner_loop = getattr(self, "_event_loop", None)
        if owner_loop is not None and owner_loop is not loop and not owner_loop.is_closed():
            owner_loop.call_soon_threadsafe(self._restart_cache_cleanup_task)
            return
        current = getattr(self, "_cache_cleanup_task", None)
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None
        if current and not current.done() and current is not current_task:
            current.cancel()
        self._cache_cleanup_task = None

        if not getattr(self.plugin_config, "enable_scheduled_cleanup", False):
            return

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("[OmniDraw] 当前没有运行中的事件循环，定时缓存清理将在下次配置热加载后启动。")
            return

        self._cache_cleanup_task = self._create_background_task(
            self._cache_cleanup_scheduler(),
            kind="scheduler",
        )
        logger.info(
            f"[OmniDraw] 已启用定时缓存清理，每 {self._cache_cleanup_interval_seconds() // 3600} 小时清理一次。"
        )

    async def _cache_cleanup_scheduler(self) -> None:
        try:
            while getattr(self.plugin_config, "enable_scheduled_cleanup", False):
                await asyncio.sleep(self._cache_cleanup_interval_seconds())
                if not getattr(self.plugin_config, "enable_scheduled_cleanup", False):
                    return
                await asyncio.to_thread(self._clear_cache_images, reason="scheduled")
        except asyncio.CancelledError:
            raise

    def _extract_at_user_id(self, obj: Any) -> str:
        for attr in ("qq", "user_id", "target", "id", "uin"):
            value = getattr(obj, attr, None)
            if value:
                return str(value).strip()
        return ""

    def _build_qq_avatar_url(self, user_id: str) -> str:
        user_id = str(user_id or "").strip()
        if not user_id or user_id.lower() == "all" or not re.fullmatch(r"\d+", user_id):
            return ""
        return f"https://q1.qlogo.cn/g?b=qq&nk={user_id}&s=640"

    def _extend_command_prefixes(self, prefixes: List[str], value: Any) -> None:
        if value is None:
            return
        if isinstance(value, (list, tuple, set)):
            for item in value:
                self._extend_command_prefixes(prefixes, item)
            return

        prefix = str(value).strip()
        if prefix not in prefixes:
            prefixes.append(prefix)

    def _configured_astrbot_command_prefixes(self) -> List[str]:
        config_path = os.path.join(get_astrbot_data_path(), "cmd_config.json")
        try:
            stat = os.stat(config_path)
            signature = f"{stat.st_mtime_ns}:{stat.st_size}"
        except OSError:
            signature = ""
        if (
            getattr(self, "_astrbot_cmd_prefix_config_path", "") == config_path
            and getattr(self, "_astrbot_cmd_prefix_config_signature", None) == signature
        ):
            return list(getattr(self, "_astrbot_cmd_prefix_cache", []))

        prefixes: List[str] = []
        command_config = self._load_json_file(config_path)
        self._extend_command_prefixes(prefixes, command_config.get("wake_prefix"))
        self._extend_command_prefixes(prefixes, command_config.get("command_prefix"))
        self._extend_command_prefixes(prefixes, command_config.get("command_prefixes"))

        self._astrbot_cmd_prefix_config_path = config_path
        self._astrbot_cmd_prefix_config_signature = signature
        self._astrbot_cmd_prefix_cache = list(prefixes)
        return prefixes

    def _command_prefixes(self) -> List[str]:
        prefixes: List[str] = []
        self._extend_command_prefixes(prefixes, self._configured_astrbot_command_prefixes())
        self._extend_command_prefixes(prefixes, LEGACY_COMMAND_PREFIXES)
        return prefixes or ["/"]

    def _command_text_without_prefix(self, text: str, allow_bare: bool = False) -> str:
        text = str(text or "").strip()
        if not text:
            return ""

        prefixes = self._command_prefixes()
        for prefix in sorted((item for item in prefixes if item), key=len, reverse=True):
            if text.startswith(prefix):
                return text[len(prefix):].lstrip()

        if allow_bare or "" in prefixes:
            return text
        return ""

    def _event_is_at_or_wake_command(self, event: AstrMessageEvent) -> bool:
        value = getattr(event, "is_at_or_wake_command", False)
        if callable(value):
            try:
                value = value()
            except Exception:
                value = False
        return bool(value)

    def _event_command_text(self, event: AstrMessageEvent, allow_bare: bool = False) -> str:
        return self._command_text_without_prefix(
            self._get_event_text(event),
            allow_bare=allow_bare or self._event_is_at_or_wake_command(event),
        )

    def _stop_event_if_possible(self, event: AstrMessageEvent) -> None:
        stop_event = getattr(event, "stop_event", None)
        if callable(stop_event):
            try:
                stop_event()
            except Exception:
                pass

    async def _send_plain_message(self, event: AstrMessageEvent, message: str) -> Optional[Any]:
        result = event.plain_result(message)
        send = getattr(event, "send", None)
        if callable(send):
            try:
                await send(result)
            except Exception as exc:
                logger.warning(f"[OmniDraw] 等待提示发送失败，生成任务继续执行: {exc}")
            return None
        return result

    def _command_prefix_regex(self) -> str:
        prefixes = [prefix for prefix in self._command_prefixes() if prefix]
        if not prefixes:
            return ""
        escaped = [re.escape(prefix) for prefix in sorted(prefixes, key=len, reverse=True)]
        return "(?:" + "|".join(escaped) + ")"

    def _display_command_prefix(self) -> str:
        for prefix in self._command_prefixes():
            if prefix:
                return prefix
        return ""

    def _message_component_has_command(self, obj: Any, command: str) -> bool:
        if not command or type(obj).__name__ != "Plain":
            return False
        text = str(getattr(obj, "text", "") or "")
        prefix_pattern = self._command_prefix_regex()
        prefix_part = rf"(?:{prefix_pattern})?" if prefix_pattern else ""
        pattern = rf"(^|\s){prefix_part}{re.escape(command)}(?:\s|$)"
        return bool(re.search(pattern, text))

    def _get_event_images(
        self,
        event: AstrMessageEvent,
        include_at_avatars: bool = False,
        at_after_command: str = "",
    ) -> List[str]:
        images = []
        visited = set()
        allow_at_avatar = not bool(at_after_command)

        def _search(obj: Any) -> None:
            nonlocal allow_at_avatar
            if obj is None or id(obj) in visited:
                return
            visited.add(id(obj))
            obj_type = type(obj).__name__

            if obj_type == "Image":
                path = getattr(obj, "path", getattr(obj, "file", getattr(obj, "file_path", None)))
                url = getattr(obj, "url", None)
                ref = path if path and not str(path).startswith("http") else url
                if ref:
                    images.append(str(ref))
                return

            if include_at_avatars and allow_at_avatar and (obj_type == "At" or isinstance(obj, At)):
                _at_uid = self._extract_at_user_id(obj)
                try:
                    _self_id = str(event.get_self_id() or "")
                except Exception:
                    _self_id = ""
                # [patched] 跳过 @ 机器人自己，否则唤醒用的 @ 会把 bot 头像当成参考图
                if _self_id and str(_at_uid) == _self_id:
                    return
                avatar_url = self._build_qq_avatar_url(_at_uid)
                if avatar_url:
                    images.append(avatar_url)
                return

            if obj_type == "Plain":
                if self._message_component_has_command(obj, at_after_command):
                    allow_at_avatar = True
                text = getattr(obj, "text", "")
                if text and str(text).startswith("data:image"):
                    images.append(str(text))
                return

            if isinstance(obj, (list, tuple)):
                for item in obj:
                    _search(item)
                return

            attrs = []
            if hasattr(obj, "__dict__"):
                attrs.extend(vars(obj).keys())
            if hasattr(obj, "__slots__"):
                attrs.extend(obj.__slots__)
            blocked = {"context", "star", "bot", "provider", "session", "config", "plugin_config"}
            for key in set(attrs) - blocked:
                try:
                    _search(getattr(obj, key))
                except Exception:
                    continue

        _search(getattr(event, "message_obj", None))
        quote_obj = getattr(getattr(event, "message_obj", None), "quote", None)
        if quote_obj:
            _search(quote_obj)

        seen = set()
        return [item for item in images if not (item in seen or seen.add(item))]

    async def _read_response_limited(self, response: aiohttp.ClientResponse, limit: int = MAX_IMAGE_BYTES) -> bytes:
        chunks = []
        total = 0
        async for chunk in response.content.iter_chunked(64 * 1024):
            total += len(chunk)
            if total > limit:
                raise ValueError(f"图片超过大小限制 {limit // 1024 // 1024}MB")
            chunks.append(chunk)
        return b"".join(chunks)

    def _looks_like_image_bytes(self, image_bytes: bytes) -> bool:
        if not image_bytes:
            return False
        if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return True
        if image_bytes.startswith(b"\xff\xd8\xff"):
            return True
        if image_bytes.startswith((b"GIF87a", b"GIF89a", b"BM")):
            return True
        if image_bytes.startswith((b"II*\x00", b"MM\x00*")):
            return True
        if len(image_bytes) >= 12 and image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
            return True
        if (
            len(image_bytes) >= 12
            and image_bytes[4:8] == b"ftyp"
            and image_bytes[8:12] in {b"avif", b"avis"}
        ):
            return True
        return False

    def _is_path_within_root(self, path: str, root: str) -> bool:
        try:
            real_path = os.path.realpath(os.path.abspath(path))
            real_root = os.path.realpath(os.path.abspath(root))
            return os.path.commonpath([real_root, real_path]) == real_root
        except (OSError, ValueError):
            return False

    def _validate_local_image_path(self, path: str, allowed_root: str = "") -> str:
        abs_path = os.path.abspath(str(path or ""))
        if not abs_path or not os.path.isfile(abs_path) or os.path.islink(abs_path):
            raise ValueError("本地参考图必须是可读取的普通文件")
        if allowed_root:
            if not self._is_path_within_root(abs_path, allowed_root):
                raise ValueError("本地参考图不在允许目录内")
            if not self._is_path_within_root(os.path.realpath(abs_path), os.path.realpath(allowed_root)):
                raise ValueError("本地参考图不在允许目录内")
        current = os.path.abspath(allowed_root or os.path.dirname(abs_path))
        try:
            relative = os.path.relpath(abs_path, current)
            for component in relative.split(os.sep):
                if component in {"", "."}:
                    continue
                current = os.path.join(current, component)
                if os.path.islink(current):
                    raise ValueError("本地参考图路径不允许包含符号链接")
        except ValueError:
            raise
        if os.path.getsize(abs_path) > MAX_IMAGE_BYTES:
            raise ValueError(f"图片超过大小限制 {MAX_IMAGE_BYTES // 1024 // 1024}MB")
        with open(abs_path, "rb") as file:
            header = file.read(32)
        if not self._looks_like_image_bytes(header):
            raise ValueError("本地参考文件不是受支持的图片")
        return abs_path

    def _validate_remote_image_url(self, image_url: str) -> None:
        parsed = urlparse(str(image_url or "").strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("参考图 URL 仅支持 http/https")
        if parsed.username or parsed.password:
            raise ValueError("参考图 URL 不允许包含用户凭据")

        try:
            addresses = socket.getaddrinfo(
                parsed.hostname,
                parsed.port or (443 if parsed.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        except OSError as exc:
            raise ValueError(f"参考图域名解析失败: {exc}") from exc

        resolved_ips = {item[4][0] for item in addresses if item and item[4]}
        if not resolved_ips:
            raise ValueError("参考图域名没有可用地址")
        for value in resolved_ips:
            try:
                if not ipaddress.ip_address(value).is_global:
                    raise ValueError("参考图 URL 不允许访问本机、私网或链路本地地址")
            except ValueError as exc:
                if "不允许访问" in str(exc):
                    raise
                raise ValueError("参考图域名解析结果无效") from exc

    async def _download_remote_image(
        self,
        session: aiohttp.ClientSession,
        image_url: str,
        headers: Dict[str, str],
    ) -> Tuple[bytes, str, str]:
        current_url = str(image_url or "").strip()
        for redirect_count in range(MAX_REMOTE_REDIRECTS + 1):
            await asyncio.to_thread(self._validate_remote_image_url, current_url)
            async with session.get(
                current_url,
                headers=headers,
                timeout=15,
                allow_redirects=False,
            ) as response:
                if 300 <= response.status < 400:
                    location = str(response.headers.get("Location", "") or "").strip()
                    if not location or redirect_count >= MAX_REMOTE_REDIRECTS:
                        raise ValueError("参考图重定向次数过多或缺少目标地址")
                    current_url = urljoin(current_url, location)
                    continue
                if response.status != 200:
                    raise ValueError(f"参考图下载失败，状态码 {response.status}")
                image_bytes = await self._read_response_limited(response)
                if not self._looks_like_image_bytes(image_bytes[:32]):
                    raise ValueError("远程内容不是受支持的图片")
                return image_bytes, response.headers.get("Content-Type", ""), current_url
        raise ValueError("参考图重定向次数过多")

    async def _process_and_save_images(self, raw_images: Iterable[str], session: Optional[aiohttp.ClientSession] = None) -> List[str]:
        processed_paths = []
        if not raw_images:
            return processed_paths

        raw_images = list(raw_images)
        if len(raw_images) > MAX_REFERENCE_IMAGES_PER_REQUEST:
            raise ValueError(f"参考图最多允许 {MAX_REFERENCE_IMAGES_PER_REQUEST} 张")

        save_dir = os.path.join(self.data_dir, "user_refs")
        os.makedirs(save_dir, exist_ok=True)
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

        session_obj = session
        session_owner = False
        try:
            for idx, img_ref in enumerate(raw_images):
                if not img_ref:
                    continue
                img_ref = str(img_ref)
                lowered_ref = img_ref.lower()

                if lowered_ref.startswith("data:image"):
                    try:
                        max_data_url_chars = (MAX_IMAGE_BYTES * 4 // 3) + 4096
                        if len(img_ref) > max_data_url_chars:
                            raise ValueError("Base64 图片超过大小限制")
                        decoded, content_type = split_data_url(img_ref)
                        if len(decoded) > MAX_IMAGE_BYTES:
                            raise ValueError("Base64 图片超过大小限制")
                        if not self._looks_like_image_bytes(decoded[:32]):
                            raise ValueError("Base64 内容不是受支持的图片")
                        file_path = await asyncio.to_thread(
                            save_image_bytes,
                            decoded,
                            save_dir,
                            img_ref,
                            "ref",
                            idx,
                            content_type,
                        )
                        processed_paths.append(file_path)
                    except (IndexError, ValueError, binascii.Error, OSError) as exc:
                        logger.warning(f"[OmniDraw] Base64 参考图处理失败: {exc}")
                    continue

                if not lowered_ref.startswith(("http://", "https://")):
                    try:
                        processed_paths.append(self._validate_local_image_path(img_ref))
                    except (OSError, ValueError) as exc:
                        logger.warning(f"[OmniDraw] 本地参考图处理失败: {exc}")
                    continue

                if session_obj is None:
                    session_obj = aiohttp.ClientSession()
                    session_owner = True

                for attempt in range(1, 4):
                    try:
                        img_data, content_type, final_url = await self._download_remote_image(
                            session_obj,
                            img_ref,
                            headers,
                        )
                        file_path = await asyncio.to_thread(
                            save_image_bytes,
                            img_data,
                            save_dir,
                            final_url,
                            "ref",
                            idx,
                            content_type,
                        )
                        processed_paths.append(file_path)
                        break
                    except Exception as exc:
                        if attempt == 3:
                            parsed = urlparse(img_ref)
                            safe_source = f"{parsed.scheme}://{parsed.hostname or ''}{parsed.path}"
                            logger.warning(f"[OmniDraw] 参考图下载失败: {safe_source} ({exc})")
                        else:
                            await asyncio.sleep(1)

            await asyncio.to_thread(lambda: self._prune_cache_if_needed("user_refs", protected_paths=processed_paths))
        finally:
            if session_owner:
                await session_obj.close()
        return processed_paths

    def _normalize_count(self, count: Any) -> int:
        try:
            parsed_count = int(float(str(count).strip()))
        except Exception:
            parsed_count = 1
        limit = self.plugin_config.max_batch_count or DEFAULT_BATCH_LIMIT
        return min(max(1, parsed_count), max(1, limit))

    def _get_event_user_id(self, event: AstrMessageEvent) -> str:
        try:
            sender_id = event.get_sender_id()
            if sender_id:
                return str(sender_id)
        except Exception:
            pass

        message_obj = getattr(event, "message_obj", None)
        for attr in ("sender_id", "user_id", "member_id"):
            value = getattr(event, attr, None) or getattr(message_obj, attr, None)
            if value:
                return str(value)
        return "unknown"

    def _get_event_user_label(self, event: AstrMessageEvent) -> str:
        for method_name in ("get_sender_name", "get_sender_nickname"):
            method = getattr(event, method_name, None)
            if callable(method):
                try:
                    value = method()
                    if value:
                        return str(value)
                except Exception:
                    pass

        message_obj = getattr(event, "message_obj", None)
        sender = getattr(message_obj, "sender", None)
        for obj in (sender, message_obj, event):
            for attr in ("nickname", "card", "username", "name", "sender_name"):
                value = getattr(obj, attr, None)
                if value:
                    return str(value)
        return ""

    def _event_is_group_message(self, event: AstrMessageEvent) -> bool:
        method = getattr(event, "get_message_type", None)
        if callable(method):
            try:
                value = method()
                raw_value = getattr(value, "value", value)
                if "group" in str(raw_value).lower():
                    return True
            except Exception:
                pass

        message_obj = getattr(event, "message_obj", None)
        for obj in (message_obj, event):
            for attr in ("type", "message_type"):
                value = getattr(obj, attr, None)
                raw_value = getattr(value, "value", value)
                if "group" in str(raw_value).lower():
                    return True
        return False

    def _get_event_group_id(self, event: AstrMessageEvent) -> str:
        for method_name in ("get_group_id",):
            method = getattr(event, method_name, None)
            if callable(method):
                try:
                    value = method()
                    if value:
                        return str(value)
                except Exception:
                    pass

        message_obj = getattr(event, "message_obj", None)
        for obj in (message_obj, event):
            for attr in ("group_id", "group", "room_id", "channel_id"):
                value = getattr(obj, attr, None)
                if value:
                    return str(value)

        if self._event_is_group_message(event):
            for method_name in ("get_session_id",):
                method = getattr(event, method_name, None)
                if callable(method):
                    try:
                        value = str(method() or "").strip()
                        if value:
                            return value
                    except Exception:
                        pass
            for obj in (event, message_obj):
                value = str(getattr(obj, "session_id", "") or "").strip()
                if value:
                    return value

        for method_name in ("get_session_id",):
            method = getattr(event, method_name, None)
            if callable(method):
                try:
                    value = method()
                    group_id = self._extract_group_id_from_text(value)
                    if group_id:
                        return group_id
                except Exception:
                    pass

        for obj in (event, message_obj):
            for attr in ("unified_msg_origin", "session_id", "session", "origin"):
                group_id = self._extract_group_id_from_text(getattr(obj, attr, ""))
                if group_id:
                    return group_id
        return ""

    def _extract_group_id_from_text(self, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        parts = text.split(":", 2)
        if len(parts) == 3 and "group" in parts[1].lower():
            return parts[2].strip()
        lowered = text.lower()
        if "group" not in lowered and "群" not in text:
            return ""
        labelled_match = re.search(r"(?:group_id|group|群)[=:_\-\s]+(\d+)", text, flags=re.I)
        if labelled_match:
            return labelled_match.group(1)
        matches = re.findall(r"\d+", text)
        return matches[0] if matches else ""

    def _config_id_set(self, value: Any) -> set:
        if isinstance(value, (list, tuple, set)):
            source = value
        else:
            source = re.split(r"[\s,]+", str(value or "").replace("\r", "\n"))
        return {str(item).strip() for item in source if str(item).strip()}

    def _access_status(self, event: AstrMessageEvent, refresh: bool = True) -> Dict[str, Any]:
        if refresh:
            self._refresh_from_native_config_if_changed()

        user_id = self._get_event_user_id(event)
        group_id = self._get_event_group_id(event)
        usable_users = self._config_id_set(getattr(self.plugin_config, "usable_users", []))
        blocked_users = self._config_id_set(getattr(self.plugin_config, "blocked_users", []))
        unlimited_users = self._config_id_set(getattr(self.plugin_config, "unlimited_users", []))
        if not unlimited_users:
            unlimited_users = self._config_id_set(getattr(self.plugin_config, "allowed_users", []))
        unlimited_groups = self._config_id_set(getattr(self.plugin_config, "unlimited_groups", []))

        status = {
            "user_id": user_id,
            "group_id": group_id,
            "allowed": True,
            "unlimited": False,
            "level": "limited",
            "reason": "",
        }
        if user_id in blocked_users:
            status.update({"allowed": False, "level": "blocked_user", "reason": "用户黑名单"})
            return status
        if usable_users and user_id not in usable_users:
            status.update({"allowed": False, "level": "not_usable_user", "reason": "可使用人员白名单"})
            return status
        if usable_users:
            status.update({"level": "usable_user", "reason": "可使用人员白名单"})
        if user_id in unlimited_users:
            status.update({"unlimited": True, "level": "unlimited_user", "reason": "用户白名单"})
            return status
        if group_id and group_id in unlimited_groups:
            status.update({"unlimited": True, "level": "unlimited_group", "reason": "群组白名单"})
            return status
        return status

    def _permission_denied_message(self, event: AstrMessageEvent) -> str:
        status = self._access_status(event)
        if status.get("allowed", True):
            return ""
        if status.get("level") == "not_usable_user":
            return f"{MessageEmoji.WARNING} 当前仅允许可使用人员白名单内用户使用万象画卷。"
        return f"{MessageEmoji.WARNING} 你已被加入用户黑名单，无法使用万象画卷。"

    def _daily_image_limit(self) -> int:
        if not getattr(self.plugin_config, "enable_daily_limit", False):
            return 0
        configured_limit = self._to_nonnegative_int(getattr(self.plugin_config, "daily_image_limit", 20), 20)
        return max(1, configured_limit)

    def _image_quota_state(self, event: AstrMessageEvent) -> Dict[str, Any]:
        status = self._access_status(event)
        limit = self._daily_image_limit()
        user_id = status.get("user_id") or self._get_event_user_id(event)
        with self._usage_lock:
            stats = self._normalize_usage_stats(self._usage_stats)
            self._usage_stats = stats
            record = stats.get("users", {}).get(user_id, {})
            used = self._to_nonnegative_int(record.get("count", 0))
            bonus = self._to_nonnegative_int(record.get("bonus", 0))
            reserved = self._to_nonnegative_int(self._quota_reservations.get(user_id, 0))
        effective_limit = 0 if status.get("unlimited") or limit <= 0 else limit + bonus
        return {
            **status,
            "base_limit": limit,
            "bonus": bonus,
            "effective_limit": effective_limit,
            "used": used,
            "reserved": reserved,
            "remaining": max(0, effective_limit - used - reserved) if effective_limit > 0 else 0,
            "checkin_at": self._to_nonnegative_int(record.get("checkin_at", 0)),
        }

    def _reserve_image_quota(self, event: AstrMessageEvent, requested_count: int) -> Tuple[str, int]:
        requested_count = max(1, self._to_nonnegative_int(requested_count, 1))
        with self._usage_lock:
            status = self._access_status(event, refresh=False)
            if not status.get("allowed", True):
                return self._permission_denied_message(event), 0
            limit = self._daily_image_limit()
            if status.get("unlimited") or limit <= 0:
                return "", 0
            user_id = status.get("user_id") or self._get_event_user_id(event)
            stats = self._normalize_usage_stats(self._usage_stats)
            self._usage_stats = stats
            record = stats.get("users", {}).get(user_id, {})
            used = self._to_nonnegative_int(record.get("count", 0))
            bonus = self._to_nonnegative_int(record.get("bonus", 0))
            effective_limit = limit + bonus
            reserved = self._to_nonnegative_int(self._quota_reservations.get(user_id, 0))
            if used + reserved + requested_count > effective_limit:
                remaining = max(0, effective_limit - used - reserved)
                limit_text = f"{effective_limit} 张"
                if bonus:
                    limit_text = f"{effective_limit} 张（基础 {limit} + 签到 {bonus}）"
                return (
                    f"{MessageEmoji.WARNING} 今日生图额度不足：你已使用 {used}/{limit_text}，"
                    f"本次需要 {requested_count} 张，剩余 {remaining} 张。",
                    0,
                )
            self._quota_reservations[user_id] = reserved + requested_count
            return "", requested_count

    def _release_image_quota(self, event: AstrMessageEvent, reserved_count: int) -> None:
        if reserved_count <= 0:
            return
        user_id = self._access_status(event, refresh=False).get("user_id") or self._get_event_user_id(event)
        with self._usage_lock:
            current = self._to_nonnegative_int(self._quota_reservations.get(user_id, 0))
            remaining = max(0, current - reserved_count)
            if remaining:
                self._quota_reservations[user_id] = remaining
            else:
                self._quota_reservations.pop(user_id, None)

    def _finalize_image_quota(
        self,
        event: AstrMessageEvent,
        reserved_count: int,
        actual_count: int,
    ) -> None:
        user_id = self._access_status(event, refresh=False).get("user_id") or self._get_event_user_id(event)
        with self._usage_lock:
            current = self._to_nonnegative_int(self._quota_reservations.get(user_id, 0))
            remaining = max(0, current - max(0, reserved_count))
            if remaining:
                self._quota_reservations[user_id] = remaining
            else:
                self._quota_reservations.pop(user_id, None)
            self._record_generated_images_locked(event, actual_count)

    def _complete_image_quota(
        self,
        event: AstrMessageEvent,
        reserved_count: int,
        actual_count: int,
    ) -> None:
        if reserved_count:
            self._finalize_image_quota(event, reserved_count, actual_count)
        else:
            self._record_generated_images(event, actual_count)

    def _image_quota_error_message(self, event: AstrMessageEvent, requested_count: int = 1) -> str:
        quota = self._image_quota_state(event)
        if not quota.get("allowed", True):
            return self._permission_denied_message(event)
        if quota.get("unlimited") or quota.get("base_limit", 0) <= 0:
            return ""

        requested_count = max(1, self._to_nonnegative_int(requested_count, 1))
        used = quota.get("used", 0)
        base_limit = quota.get("base_limit", 0)
        bonus = quota.get("bonus", 0)
        effective_limit = quota.get("effective_limit", base_limit)
        remaining = max(0, effective_limit - used - quota.get("reserved", 0))
        if requested_count <= remaining:
            return ""

        limit_text = f"{effective_limit} 张"
        if bonus:
            limit_text = f"{effective_limit} 张（基础 {base_limit} + 签到 {bonus}）"
        return (
            f"{MessageEmoji.WARNING} 今日生图额度不足：你已使用 {used}/{limit_text}，"
            f"本次需要 {requested_count} 张，剩余 {remaining} 张。"
        )

    def _record_generated_images(self, event: AstrMessageEvent, count: int = 1) -> None:
        count = self._to_nonnegative_int(count)
        if count <= 0:
            return

        with self._usage_lock:
            self._record_generated_images_locked(event, count)

    def _record_generated_images_locked(self, event: AstrMessageEvent, count: int = 1) -> None:
        stats = self._normalize_usage_stats(self._usage_stats)
        self._usage_stats = stats
        status = self._access_status(event, refresh=False)
        user_id = status.get("user_id") or self._get_event_user_id(event)
        users = stats.setdefault("users", {})
        record = users.setdefault(
            user_id,
            {"user_id": user_id, "count": 0, "last_at": 0, "bonus": 0, "checkin_at": 0},
        )
        record["user_id"] = user_id
        record["count"] = self._to_nonnegative_int(record.get("count", 0)) + count
        record["bonus"] = self._to_nonnegative_int(record.get("bonus", 0))
        record["checkin_at"] = self._to_nonnegative_int(record.get("checkin_at", 0))
        record["last_at"] = int(time.time())
        record["access_level"] = str(status.get("level") or "limited")
        group_id = status.get("group_id") or self._get_event_group_id(event)
        if group_id:
            record["group_id"] = group_id
        display_name = self._get_event_user_label(event).strip()
        if display_name and display_name != user_id:
            record["display_name"] = display_name
        stats["total"] = sum(self._to_nonnegative_int(item.get("count", 0)) for item in users.values())
        self._persist_usage_stats()

    def _has_permission(self, event: AstrMessageEvent) -> bool:
        return bool(self._access_status(event).get("allowed", True))

    def _get_event_text(self, event: AstrMessageEvent) -> str:
        text = getattr(event, "message_str", "") or getattr(getattr(event, "message_obj", None), "message_str", "")
        if text:
            return str(text).strip()

        message = getattr(getattr(event, "message_obj", None), "message", []) or []
        plain_text = "".join(getattr(comp, "text", "") for comp in message if isinstance(comp, Plain)).strip()
        if plain_text:
            return plain_text
        return str(getattr(event, "message_obj", "") or "").strip()

    def _extract_command_message(self, event: AstrMessageEvent, command: str, fallback: str = "") -> str:
        return self._extract_command_message_any(event, (command,), fallback)

    def _extract_command_message_any(
        self,
        event: AstrMessageEvent,
        commands: Iterable[str],
        fallback: str = "",
    ) -> str:
        text = self._get_event_text(event)
        if not text:
            return fallback.strip()
        command_text = self._command_text_without_prefix(text, allow_bare=True)
        for command in sorted((str(item or "").strip() for item in commands), key=len, reverse=True):
            if not command:
                continue
            pattern = rf"^{re.escape(command)}(?:\s+(.*))?$"
            match = re.match(pattern, command_text, flags=re.S)
            if match:
                return (match.group(1) or "").strip()
        return fallback.strip()

    def _create_image_component(self, image_url: str) -> Image:
        if image_url.startswith("data:image"):
            image_bytes, content_type = split_data_url(image_url)
            save_dir = os.path.join(self.data_dir, "temp_images")
            file_path = save_image_bytes(image_bytes, save_dir, image_url, "img", 0, content_type)
            self._prune_cache_if_needed("temp_images", protected_paths=[file_path])
            return Image.fromFileSystem(file_path)
        if image_url.startswith("http"):
            return Image.fromURL(image_url)
        return Image.fromFileSystem(os.path.abspath(image_url))

    def _is_gif_result(self, result: Any) -> bool:
        image_url = self._get_image_result_url(result)
        return (
            getattr(result, "output_format", "") == "gif"
            or guess_image_content_type(image_url, fallback="") == "image/gif"
        )

    def _write_gif_file(self, path: str, image_bytes: bytes) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "xb") as image_file:
            image_file.write(image_bytes)

    async def _materialize_gif_result(
        self, result: Any, session: Optional[aiohttp.ClientSession] = None,
        leased_paths: Optional[List[str]] = None,
    ) -> Any:
        """Keep original GIF bytes in a bounded local file, including extensionless URLs."""
        image_url = self._get_image_result_url(result)
        if not image_url:
            return result
        if image_url.startswith("data:"):
            if len(image_url) > (MAX_IMAGE_BYTES * 4 // 3) + 4096:
                raise ValueError("GIF 超过 20MB 大小限制。")
            image_bytes, _ = await asyncio.to_thread(split_data_url, image_url)
        elif image_url.startswith(("http://", "https://")):
            if session is None:
                async with aiohttp.ClientSession() as download_session:
                    return await self._materialize_gif_result(result, download_session, leased_paths)
            image_bytes, _, _ = await self._download_remote_image(
                session, image_url, {"User-Agent": "OmniDraw/3.4"},
            )
        else:
            owned_leases = self._lease_cache_paths([image_url])
            try:
                path = self._validate_local_image_path(image_url, allowed_root=self.data_dir)

                def read_header():
                    with open(path, "rb") as image_file:
                        return image_file.read(6)

                if sniff_image_content_type(await asyncio.to_thread(read_header)) != "image/gif":
                    raise ValueError("节点未返回真实 GIF，已停止发送，未降级为静态图片。")
                if leased_paths is not None:
                    leased_paths.extend(owned_leases)
                    owned_leases = []
                return result
            finally:
                self._release_cache_paths(owned_leases)
        if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
            raise ValueError("GIF 为空或超过 20MB 大小限制。")
        if sniff_image_content_type(image_bytes) != "image/gif":
            raise ValueError("节点未返回真实 GIF，已停止发送，未降级为静态图片。")
        path = os.path.abspath(os.path.join(
            self.data_dir, "temp_images", f"gif_{int(time.time() * 1000)}_0_{uuid.uuid4().hex[:8]}.gif",
        ))
        # Lease before the worker creates the file; a cancelled worker never acquires a late lease.
        owned_leases = self._lease_cache_paths([path])
        try:
            await asyncio.to_thread(self._write_gif_file, path, image_bytes)
            materialized = replace(result, image_url=path) if isinstance(result, ChainRunResult) else path
            if leased_paths is not None:
                leased_paths.extend(owned_leases)
                owned_leases = []
            else:
                self._prune_cache_if_needed("temp_images", protected_paths=[path])
            return materialized
        finally:
            self._release_cache_paths(owned_leases)

    async def _send_gif_result(
        self, event: AstrMessageEvent, result: Any,
        elapsed_seconds: Optional[float] = None, include_metadata: bool = False,
    ) -> None:
        leased_paths = []
        try:
            result = await self._materialize_gif_result(result, leased_paths=leased_paths)
            path = self._get_image_result_url(result)
            components = self._build_image_success_components(result, elapsed_seconds, include_metadata)
            try:
                await event.send(event.chain_result(components))
            except Exception:
                if File is None:
                    raise
                # Retry delivery, never generation: some adapters reject animated images.
                logger.warning("[OmniDraw] GIF 图片发送失败，尝试以原始 GIF 文件发送。")
                await event.send(event.chain_result([File(name=os.path.basename(path), file=path)]))
        finally:
            self._release_cache_paths(leased_paths)

    async def _command_image_delivery(
        self, event: AstrMessageEvent, result: Any, elapsed_seconds: float,
        gif_requested: bool = False,
    ) -> Optional[Any]:
        if gif_requested or self._is_gif_result(result):
            leased_paths = []
            try:
                result = await self._materialize_gif_result(result, leased_paths=leased_paths)
                self._prune_cache_if_needed("temp_images", protected_paths=leased_paths)
                if callable(getattr(event, "send", None)):
                    await self._send_gif_result(event, result, elapsed_seconds, include_metadata=True)
                    return None
            finally:
                self._release_cache_paths(leased_paths)
        return event.chain_result(self._build_image_success_components(result, elapsed_seconds))

    def _format_generation_elapsed(self, elapsed_seconds: Optional[float]) -> str:
        try:
            seconds = max(0.0, float(elapsed_seconds))
        except (TypeError, ValueError):
            seconds = 0.0
        return f"{seconds:.1f}s"

    def _generation_metadata_lines(
        self,
        elapsed_seconds: Optional[float] = None,
        model: str = "",
    ) -> List[str]:
        lines = []
        if getattr(self.plugin_config, "show_generation_time", False) and elapsed_seconds is not None:
            lines.append(f"⏱️ 生图耗时：{self._format_generation_elapsed(elapsed_seconds)}")
        if getattr(self.plugin_config, "show_request_model", False) and str(model or "").strip():
            lines.append(f"🤖 请求模型：{str(model).strip()}")
        return lines

    def _get_image_result_url(self, result: Any) -> str:
        if isinstance(result, ChainRunResult):
            return result.image_url
        return result if isinstance(result, str) else ""

    def _build_image_success_components(
        self,
        result: Any,
        elapsed_seconds: Optional[float] = None,
        include_metadata: bool = True,
    ) -> List[Any]:
        image_url = self._get_image_result_url(result)
        components: List[Any] = []
        if include_metadata and isinstance(result, ChainRunResult):
            display_elapsed = elapsed_seconds if elapsed_seconds is not None else result.elapsed_seconds
            lines = self._generation_metadata_lines(display_elapsed, result.model)
            if lines:
                components.append(Plain("\n".join(lines) + "\n"))
        components.append(self._create_image_component(image_url))
        return components

    def _get_active_provider(self, chain_type: str = "text2img"):
        chain = self.plugin_config.chains.get(chain_type, [])
        if chain_type == "video":
            for provider_id in chain:
                provider = self.plugin_config.get_video_provider(provider_id)
                if provider:
                    return provider
            return self.plugin_config.video_providers[0] if self.plugin_config.video_providers else None

        for provider_id in chain:
            provider = self.plugin_config.get_provider(provider_id)
            if provider:
                return provider
        return self.plugin_config.providers[0] if self.plugin_config.providers else None

    def _set_chain_config(self, chain_key: str, provider_id: str) -> bool:
        with self._config_lock:
            self._refresh_from_native_config_if_changed()
            provider = (
                self.plugin_config.get_video_provider(provider_id) if chain_key == "video"
                else self.plugin_config.get_provider(provider_id)
            )
            if not provider:
                return False
            section = "optimizer_config" if chain_key == "optimizer" else "router_config"
            self._save_page_config({section: {f"chain_{chain_key}": provider_id}})
            return True

    def _set_provider_model(self, chain_key: str, provider_id: str, selected_model: str) -> None:
        with self._config_lock:
            provider_key = "video_providers" if chain_key == "video" else "providers"
            providers = copy.deepcopy(self.raw_config.get(provider_key, []))
            for provider in providers:
                if isinstance(provider, dict) and str(provider.get("id", provider.get("节点ID", ""))) == provider_id:
                    provider["model"] = selected_model
                    if selected_model not in provider.get("available_models", []):
                        provider.setdefault("available_models", []).insert(0, selected_model)
                    self._save_page_config({provider_key: providers})
                    return

    def _switch_model_config(self, chain_key: str, target: str, model_idx: str) -> str:
        with self._config_lock:
            self._refresh_from_native_config_if_changed()
            provider = self._get_active_provider(chain_key)
            if not provider:
                return f"{MessageEmoji.WARNING} 当前 {target} 链路没有可用节点。"
            models = provider.available_models
            if not models:
                return f"{MessageEmoji.WARNING} 当前节点 ({provider.id}) 未配置可选模型。"
            if not model_idx:
                msg = f"🎛️ 节点 {provider.id} 的可用模型:\n"
                for index, model_name in enumerate(models):
                    marker = "👉" if model_name == provider.model else "  "
                    msg += f"{marker} [{index}] {model_name}\n"
                return msg + f"\n回复 /切换模型 {target} [序号或名称] 进行选择"
            selected_model = ""
            try:
                index = int(model_idx)
                if 0 <= index < len(models):
                    selected_model = models[index]
            except ValueError:
                selected_model = next((model_name for model_name in models if model_name == model_idx), "")
            if not selected_model:
                return f"{MessageEmoji.WARNING} 模型序号或名称无效。"
            self._set_provider_model(chain_key, provider.id, selected_model)
            return f"{MessageEmoji.SUCCESS} 已将 {target} 节点 ({provider.id}) 默认模型切换为: {selected_model}"

    def _find_persona_profile(self, selector: str) -> Optional[Any]:
        selector = str(selector or "").strip()
        if not selector:
            return None

        try:
            index = int(selector)
            if 1 <= index <= len(self.plugin_config.personas):
                return self.plugin_config.personas[index - 1]
            if index == 0 and self.plugin_config.personas:
                return self.plugin_config.personas[0]
        except ValueError:
            pass

        selector_lower = selector.lower()
        for persona in self.plugin_config.personas:
            if persona.id.lower() == selector_lower or persona.name.lower() == selector_lower:
                return persona
        for persona in self.plugin_config.personas:
            if selector_lower in persona.name.lower():
                return persona
        return None

    def _set_active_persona(self, selector: str) -> Optional[Tuple[str, int]]:
        with self._config_lock:
            self._refresh_from_native_config_if_changed()
            persona = self._find_persona_profile(selector)
            if not persona:
                return None
            self._save_page_config({"persona_config": {"active_persona_id": persona.id}})
            return self.plugin_config.persona_name, len(self.plugin_config.persona_ref_images)

    def _parse_extra_params(self, extra_params: str) -> Dict[str, Any]:
        if not extra_params:
            return {}
        _, parsed = self.cmd_parser.parse(extra_params)
        return self._sanitize_generation_kwargs(parsed)

    def _sanitize_generation_kwargs(self, kwargs: Any) -> Dict[str, Any]:
        if not isinstance(kwargs, dict):
            return {}

        kwargs = normalize_gif_options(kwargs)
        sanitized = {}
        for raw_key, value in kwargs.items():
            key = str(raw_key or "").strip()
            if not key:
                continue
            if key.lower() in RESERVED_GENERATION_PARAM_KEYS:
                logger.warning(f"[OmniDraw] 已忽略不允许透传的生成参数: {key}")
                continue
            sanitized[key] = value
        return sanitized

    def _image_request_options(
        self, extra_params: str, aspect_ratio: str, size: str,
        use_gif: bool = False, frame_count: int = 9, frame_duration_ms: int = 200,
    ) -> Dict[str, Any]:
        options = {}
        if aspect_ratio:
            options["aspect_ratio"] = aspect_ratio
        if size:
            options["size"] = size
        _, extra = self.cmd_parser.parse(extra_params or "")
        options.update(extra)
        if self._plugin_bool(use_gif, default=False):
            # Parse before sanitizing so GIF-incompatible reserved options cannot vanish silently.
            options.update(output_format="gif", frame_count=frame_count, frame_duration_ms=frame_duration_ms)
        return self._sanitize_generation_kwargs(options)

    def _format_reply_message(self, template: str, default: str, **values: Any) -> str:
        raw_template = str(template or "").strip() or default

        class _SafeValues(dict):
            def __missing__(self, key: str) -> str:
                return "{" + key + "}"

        safe_values = _SafeValues({key: str(value) for key, value in values.items()})
        try:
            formatted = raw_template.format_map(safe_values)
        except Exception:
            formatted = raw_template
        return formatted.strip() or default

    def _format_pending_message(self, template: str, default: str, **values: Any) -> str:
        return self._format_reply_message(template, default, **values)

    def _preview_default_params(self, session: Any, chain_name: str, kwargs: Any) -> Dict[str, Any]:
        """生成前预演节点默认注入的档位；仅用于提示消息，失败不影响出图。"""
        try:
            preview = getattr(ChainManager(self.plugin_config, session), "preview_provider_defaults", None)
            if not callable(preview):
                return {}
            return dict(preview(chain_name, kwargs) or {})
        except Exception:
            logger.warning("[OmniDraw] 预演节点默认参数失败，已忽略。", exc_info=True)
            return {}

    @staticmethod
    def _format_param_count_line(total: Any, default_params: Any) -> str:
        """「附加参数」计数行：后台节点默认注入的档位同样算作附加参数。"""
        line = "⚙️ 附加参数：%s 个" % total
        defaults = default_params if isinstance(default_params, dict) else {}
        if defaults:
            line += "（默认 %s）" % len(defaults)
        return line

    def _preset_items(self) -> List[tuple]:
        presets = getattr(self.plugin_config, "presets", {}) or {}
        return [
            (str(name).strip(), str(prompt or "").strip())
            for name, prompt in presets.items()
            if str(name).strip()
        ]

    def _normalize_preset_selector(self, selector: str) -> str:
        selector = str(selector or "").strip()
        if len(selector) >= 2:
            bracket_pairs = {"[": "]", "【": "】", "「": "」", "《": "》"}
            closing = bracket_pairs.get(selector[0])
            if closing and selector.endswith(closing):
                return selector[1:-1].strip()
        return selector

    def _find_preset_name(self, selector: str) -> str:
        selector = self._normalize_preset_selector(selector)
        if not selector:
            return ""
        if selector in (getattr(self.plugin_config, "presets", {}) or {}):
            return selector

        selector_lower = selector.lower()
        for name, _ in self._preset_items():
            if name.lower() == selector_lower:
                return name
        return ""

    def _build_preset_list_message(self) -> str:
        preset_names = [name for name, _ in self._preset_items()]
        if not preset_names:
            return f"{MessageEmoji.INFO} 当前没有配置极速宏预设。"

        lines = ["✨ 预设列表"]
        lines.extend(f"{index}. {name}" for index, name in enumerate(preset_names, start=1))
        return "\n".join(lines)

    def _build_preset_detail_message(self, selector: str) -> str:
        preset_name = self._find_preset_name(selector)
        if not preset_name:
            return f"{MessageEmoji.WARNING} 找不到预设: {selector}\n可发送 /查看预设 查看所有预设名。"

        preset_prompt = (getattr(self.plugin_config, "presets", {}) or {}).get(preset_name, "")
        return f"✨ 预设详情\n名称：{preset_name}\n提示词：{preset_prompt}"

    def _build_preset_view_message(self, selector: str = "") -> str:
        selector = str(selector or "").strip()
        if selector:
            return self._build_preset_detail_message(selector)
        return self._build_preset_list_message()

    def _build_fast_preset_list_message(self) -> str:
        return self._build_preset_list_message()

    def _extract_compact_command_payload(self, text: str, command: str, allow_bare: bool = False) -> str:
        return self._extract_compact_command_payload_any(text, (command,), allow_bare=allow_bare)

    def _extract_compact_command_payload_any(
        self,
        text: str,
        commands: Iterable[str],
        allow_bare: bool = False,
    ) -> str:
        command_text = self._command_text_without_prefix(text, allow_bare=allow_bare)
        for command in sorted((str(item or "").strip() for item in commands), key=len, reverse=True):
            if not command or not command_text.startswith(command):
                continue
            payload = command_text[len(command):]
            if not payload or payload[0].isspace():
                continue
            return payload.strip()
        return ""

    def _parse_preset_trigger(self, text: str, allow_bare: bool = False) -> Tuple[str, str]:
        command_text = self._command_text_without_prefix(text, allow_bare=allow_bare)
        if not command_text:
            return "", ""

        command_text_lower = command_text.lower()
        for preset_name, _ in sorted(self._preset_items(), key=lambda item: len(item[0]), reverse=True):
            preset_name_lower = preset_name.lower()
            if command_text_lower == preset_name_lower:
                return preset_name, ""
            if (
                command_text_lower.startswith(preset_name_lower)
                and len(command_text) > len(preset_name)
                and command_text[len(preset_name)].isspace()
            ):
                return preset_name, command_text[len(preset_name):].strip()
        return "", ""

    def _match_preset_trigger(self, text: str, allow_bare: bool = False) -> str:
        preset_name, _ = self._parse_preset_trigger(text, allow_bare=allow_bare)
        return preset_name

    def _build_preset_generation_prompt(self, preset_prompt: str, extra_rules: str = "") -> str:
        preset_prompt = str(preset_prompt or "").strip()
        extra_rules = str(extra_rules or "").strip()
        if not extra_rules:
            return preset_prompt
        if not preset_prompt:
            return extra_rules
        return f"{preset_prompt}\nAdditional requirements: {extra_rules}"

    def _parse_preset_add_payload(self, payload: str) -> tuple:
        payload = str(payload or "").strip()
        if not payload:
            return "", ""
        for separator in (":", "："):
            if separator in payload:
                preset_name, preset_prompt = payload.split(separator, 1)
                return preset_name.strip(), preset_prompt.strip()
        parts = payload.split(maxsplit=1)
        if len(parts) < 2:
            return parts[0].strip(), ""
        return parts[0].strip(), parts[1].strip()

    def _validate_preset_name(self, preset_name: str) -> str:
        preset_name = str(preset_name or "").strip()
        if not preset_name:
            return "缺少预设名。"
        if any(char in preset_name for char in (":", "：", "\r", "\n", "\t")):
            return "预设名不能包含冒号、换行或制表符。"
        if any(prefix and preset_name.startswith(prefix) for prefix in self._command_prefixes()):
            return "预设名不需要包含指令前缀。"
        if preset_name in RESERVED_PRESET_NAMES:
            return "预设名不能与万象画卷内置指令同名。"
        return ""

    def _replace_presets(self, presets: Dict[str, str]) -> None:
        normalized = [f"{name}:{prompt}" for name, prompt in presets.items()]
        self._save_page_config({"presets": normalized})

    def _upsert_preset(self, preset_name: str, preset_prompt: str) -> bool:
        with self._config_lock:
            self._refresh_from_native_config_if_changed()
            presets = dict(self._preset_items())
            existed = preset_name in presets
            presets[preset_name] = preset_prompt
            self._replace_presets(presets)
            return existed

    def _delete_preset(self, selector: str) -> str:
        with self._config_lock:
            self._refresh_from_native_config_if_changed()
            preset_name = self._find_preset_name(selector)
            if not preset_name:
                return ""
            presets = dict(self._preset_items())
            presets.pop(preset_name, None)
            self._replace_presets(presets)
            return preset_name

    def _build_command_error_message(self, func_name: str, exc: Exception, error_kind: str = "exception") -> Optional[str]:
        func_name = str(func_name or "")
        raw_error_text = str(exc or "").strip()
        error_text = (
            self._safe_plugin_error_message(exc)
            if raw_error_text
            else ("操作超时，请稍后重试" if error_kind == "timeout" else "操作失败，请联系管理员")
        )
        error_type = type(exc).__name__ if exc is not None else ""

        if func_name in {"cmd_draw", "cmd_gif", "on_message_preset"}:
            command = {"cmd_draw": "画", "cmd_gif": "gif"}.get(func_name, "宏指令")
            return self._format_reply_message(
                self.plugin_config.draw_error_message,
                DEFAULT_DRAW_ERROR_MESSAGE,
                command=command,
                error=error_text,
                error_type=error_type,
                persona_name=getattr(self.plugin_config, "persona_name", ""),
            )

        if func_name == "cmd_selfie":
            return self._format_reply_message(
                self.plugin_config.selfie_error_message,
                DEFAULT_SELFIE_ERROR_MESSAGE,
                command="自拍",
                error=error_text,
                error_type=error_type,
                persona_name=getattr(self.plugin_config, "persona_name", ""),
            )

        return None

    def _as_plugin_image_refs(self, refs: Any) -> List[str]:
        if refs is None:
            return []
        if isinstance(refs, str):
            refs_text = refs.strip()
            if not refs_text:
                return []
            if refs_text.startswith(("[", "{")):
                try:
                    return self._as_plugin_image_refs(json.loads(refs_text))
                except Exception:
                    pass
            if refs_text.startswith("data:image"):
                return [refs_text]
            refs_iterable = re.split(r"[\r\n]+", refs_text)
        elif isinstance(refs, (list, tuple, set)):
            refs_iterable = refs
        else:
            refs_iterable = [refs]

        normalized = []
        for ref in refs_iterable:
            if isinstance(ref, dict):
                ref = (
                    ref.get("image_url")
                    or ref.get("data_url")
                    or ref.get("url")
                    or ref.get("file_path")
                    or ref.get("path")
                    or ""
                )
            ref_text = str(ref or "").strip()
            if ref_text:
                normalized.append(ref_text)
        seen = set()
        return [ref for ref in normalized if not (ref in seen or seen.add(ref))]

    def _validated_plugin_image_refs(self, refs: Any, allow_local_refs: bool = False) -> List[str]:
        normalized = self._as_plugin_image_refs(refs)
        if len(normalized) > MAX_REFERENCE_IMAGES_PER_REQUEST:
            raise ValueError(f"参考图最多允许 {MAX_REFERENCE_IMAGES_PER_REQUEST} 张")

        validated = []
        for ref in normalized:
            lowered = ref.lower()
            if lowered.startswith("data:image") or lowered.startswith(("http://", "https://")):
                validated.append(ref)
                continue
            allowed_root = "" if allow_local_refs else self.data_dir
            validated.append(self._validate_local_image_path(ref, allowed_root=allowed_root))
        return validated

    def _plugin_bool(self, value: Any, default: bool = True) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "y", "on", "启用", "是"}:
            return True
        if text in {"0", "false", "no", "n", "off", "禁用", "否"}:
            return False
        return default

    def _unwrap_tool_event(self, event: Any) -> Any:
        wrapped = getattr(getattr(event, "context", None), "event", None)
        return wrapped if wrapped is not None else event

    def _generation_failure_message(self, generation: Dict[str, Any]) -> str:
        errors = [
            self._safe_plugin_error_message(result)
            for result in generation.get("results", []) if isinstance(result, Exception)
        ]
        return "所有绘图节点请求失败" + (f"：{'；'.join(errors[:3])}" if errors else "")

    def _plugin_generation_mode(self, mode: Any) -> str:
        mode_text = str(mode or "").strip().lower()
        if mode_text in {"selfie", "persona", "persona_selfie", "portrait", "自拍", "人设自拍"}:
            return "selfie"
        return "text2img"

    def _normalize_plugin_prompts(self, prompts: Any, fallback_prompt: str, count: int) -> List[str]:
        fallback_prompt = str(fallback_prompt or "").strip()
        prompt_list = [
            str(prompt or "").strip() or fallback_prompt
            for prompt in (prompts or [])
        ]
        target_count = max(1, int(count or 1))
        if len(prompt_list) < target_count:
            prompt_list.extend([fallback_prompt] * (target_count - len(prompt_list)))
        return prompt_list[:target_count]

    def _safe_plugin_error_message(self, exc: Any) -> str:
        text = str(exc or "").strip() or "未知错误"
        text = re.sub(
            r"(?i)([?&](?:api[_-]?key|key|access[_-]?token|token|secret|password)=)[^&#\s]+",
            r"\1<redacted>",
            text,
        )
        text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}", r"\1<redacted>", text)
        text = re.sub(r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{7,}\b", "<redacted>", text)
        text = re.sub(
            r"(?i)\b(api[\s_-]*key|access[\s_-]*token|token|secret|authorization|password)\b"
            r"\s*[:=]\s*['\"]?[^'\"\s,;})]+",
            lambda match: f"{match.group(1)}=<redacted>",
            text,
        )
        text = re.sub(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+", "<image_data_url>", text)
        if len(text) > PLUGIN_RESULT_ERROR_MAX_LENGTH:
            text = text[: PLUGIN_RESULT_ERROR_MAX_LENGTH - 3].rstrip() + "..."
        return text

    def _serialize_plugin_image_result(
        self,
        result: Any,
        index: int,
        prompt: str = "",
    ) -> Dict[str, Any]:
        image_url = self._get_image_result_url(result)
        source_type = "file"
        url = ""
        data_url = ""
        file_path = ""
        content_type = ""

        if image_url.startswith("data:image"):
            source_type = "data_url"
            data_url = image_url
            try:
                image_bytes, content_type = split_data_url(image_url)
                content_type = sniff_image_content_type(image_bytes, content_type)
                save_dir = os.path.join(self.data_dir, "temp_images")
                file_path = save_image_bytes(image_bytes, save_dir, image_url, "plugin", index, content_type)
                self._prune_cache_if_needed("temp_images", protected_paths=[file_path])
            except Exception as exc:
                logger.warning(f"[OmniDraw] 插件生图结果落盘失败: {exc}")
        elif image_url.startswith("http"):
            source_type = "url"
            url = image_url
            content_type = guess_image_content_type(image_url, fallback="")
        else:
            file_path = os.path.abspath(image_url)
            content_type = mimetypes.guess_type(file_path)[0] or ""
            if content_type == "image/gif":
                self._validate_local_image_path(file_path, allowed_root=self.data_dir)
                with open(file_path, "rb") as gif_file:
                    data_url = "data:image/gif;base64," + base64.b64encode(gif_file.read(MAX_IMAGE_BYTES + 1)).decode("ascii")

        return {
            "index": index,
            "image_url": image_url,
            "source_type": source_type,
            "url": url,
            "file_path": file_path,
            "data_url": data_url,
            "content_type": content_type,
            "output_format": "gif" if content_type == "image/gif" else getattr(result, "output_format", ""),
            "provider_id": getattr(result, "provider_id", ""),
            "model": getattr(result, "model", ""),
            "elapsed_seconds": getattr(result, "elapsed_seconds", None),
            "prompt": prompt,
        }

    async def _run_text2img_generation(
        self,
        event: Optional[AstrMessageEvent],
        prompt: str,
        count: int,
        aspect_ratio: str = "",
        size: str = "",
        extra_params: str = "",
        refs: Any = None,
        use_gif: bool = False,
        frame_count: int = 9,
        frame_duration_ms: int = 200,
        camera: str = "",
    ) -> Dict[str, Any]:
        request_options = self._image_request_options(
            extra_params, aspect_ratio, size, use_gif, frame_count, frame_duration_ms,
        )
        gif_requested = is_gif_request(request_options)
        leased_result_paths = []
        try:
            async with aiohttp.ClientSession() as session:
                raw_refs = (
                    self._as_plugin_image_refs(refs)
                    if refs is not None
                    else (
                        self._get_event_images(event, include_at_avatars=True)
                        if event is not None
                        else []
                    )
                )
                # [patched] 文本生图不锁定人物外貌。
                # 参考图在这里是素材，可能是一只猫、一栋楼、一件衣服，不一定是人物；
                # 无条件锁定会要求"发色/瞳色/服装/体型与参考图一致"，对非人物主体是错位的。
                # 需要锁定人物的是 generate_selfie——那条路径的画面里必定是角色本人。
                # The still-image optimizer enforces a frozen moment, which would erase GIF motion.
                optimized_actions = (
                    [prompt] * count if gif_requested
                    else await self.prompt_optimizer.optimize(prompt, count, session=session)
                )
                optimized_actions = self._normalize_plugin_prompts(optimized_actions, prompt, count)
                safe_refs = await self._process_and_save_images(raw_refs, session=session)
                leased_paths = self._lease_cache_paths(safe_refs)

                kwargs = {"user_refs": safe_refs} if safe_refs else {}
                kwargs.update(request_options)

                try:
                    chain_manager = ChainManager(self.plugin_config, session)
                    tasks = [
                        chain_manager.run_chain_with_metadata("text2img", optimized_action, **kwargs)
                        for optimized_action in optimized_actions
                    ]
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    if gif_requested:
                        results = await asyncio.gather(
                            *(self._materialize_gif_result(result, session, leased_result_paths) for result in results),
                            return_exceptions=True,
                        )
                        self._prune_cache_if_needed("temp_images", protected_paths=leased_result_paths)
                finally:
                    self._release_cache_paths(leased_paths)
        except BaseException:
            self._release_cache_paths(leased_result_paths)
            raise

        return {
            "prompts": optimized_actions,
            "results": results,
            "requested_count": count,
            "raw_refs": raw_refs,
            "safe_refs": safe_refs,
            "mode": "text2img",
            "chain": "text2img",
            "leased_result_paths": leased_result_paths,
        }

    async def _run_selfie_generation(
        self,
        event: Optional[AstrMessageEvent],
        action: str,
        count: int,
        aspect_ratio: str = "",
        size: str = "",
        extra_params: str = "",
        refs: Any = None,
        use_gif: bool = False,
        frame_count: int = 9,
        frame_duration_ms: int = 200,
        camera: str = "",
    ) -> Dict[str, Any]:
        request_options = self._image_request_options(
            extra_params, aspect_ratio, size, use_gif, frame_count, frame_duration_ms,
        )
        gif_requested = is_gif_request(request_options)
        leased_result_paths = []
        try:
            async with aiohttp.ClientSession() as session:
                fallback_action = action or "看着镜头微笑"
                raw_refs = (
                    self._as_plugin_image_refs(refs)
                    if refs is not None
                    else (
                        self._get_event_images(event, include_at_avatars=True)
                        if event is not None
                        else []
                    )
                )
                # [patched] 人设参考图与本次消息里的参考图合并，而不是互相替换
                _persona_refs = list(self.plugin_config.persona_ref_images or [])
                _extra_refs = list(raw_refs or [])
                # 人设图在前、本次消息的图在后。两条来源都要一起截断：
                # 只截合并分支的话，人设图本身超过上限时仍会在
                # _process_and_save_images 里直接抛 ValueError，整次生图失败。
                target_refs = (_persona_refs + _extra_refs)[:MAX_REFERENCE_IMAGES_PER_REQUEST]
                # [patched] 有参考图时告知副脑，避免它另编人物长相
                # [patched] 按"谁在持机"决定构图自由度：
                #   明确让别人/他物持机 → 第三人称视角，放开全身；
                #   其余（含"和朋友一起自拍"这类同框但自己举机）→ 自拍视角，受自拍物理限制。
                _external_camera_hints = (
                    "帮我拍", "帮忙拍", "帮拍", "帮我照", "帮忙照",
                    "让他拍", "让她拍", "让人拍", "让别人拍", "让人帮", "找人拍",
                    "请人拍", "请他拍", "请她拍",
                    "路人帮", "路人拍",
                    "朋友帮", "朋友给", "朋友拍", "同学帮", "同学给", "同学拍",
                    "同伴帮", "同伴给", "同伴拍", "同事帮", "同事给", "同事拍",
                    "家人帮", "家人给", "家人拍",
                    "摄影师", "三脚架", "定时拍", "支架拍", "自拍杆架",
                    # 全身类构图靠自拍拍不出来：镜头举在手臂长度上，拍不全也画不对。
                    # 硬按自拍写，模型会把「举着手机」这个动作画成一条手臂伸进画面，
                    # 结果多出一只手并和裙子穿模。见到这些词一律按支架/他人持机放开全身构图。
                    "全身", "从头到脚", "从头到鞋", "整身入镜", "全身照", "全身竖构图",
                    # [patched] 第三人称 / 旁观视角：以前只认"谁帮我拍"，漏了"第三人称""别人视角"
                    # 这类说法，结果被判成自拍，提示词强行要求举手机，出图必然变成自拍。
                    "第三人称", "第三视角", "第三人视角", "别人视角", "旁人视角",
                    "旁观视角", "客观视角", "别人拍", "别人拍的", "旁人拍",
                    "他拍", "被拍", "抓拍", "不是自拍", "不要自拍", "别自拍",
                    "非自拍", "不用自拍", "侧拍", "从侧面拍", "侧面视角",
                    "手机不在", "不在镜头里", "看不到拍摄者", "定时拍摄",
                )
                # 这里只做正向的"持机动作"匹配，不解析否定句。
                # 例如"不要让朋友帮我拍"仍会命中"朋友帮"。中文否定叠加嵌套从句时
                # 关键词无法正确切分，而误判的下场只是构图多了点自由度，不值得引入规则。
                # 只收"持机动作"，不收"同框的人"（朋友/同伴/一起）——
                # 否则"和朋友一起自拍"会被判成别人持机，反而放开成第三人视角。
                _act_text = fallback_action or ""

                # Q版形象分流：开启后用触发词切换参考图，未开启则始终使用默认参考图。
                _chibi_enabled = bool(getattr(self.plugin_config, "enable_chibi", False))
                _chibi_keywords = tuple(getattr(self.plugin_config, "chibi_keywords", ()) or ())
                _chibi_scope = (_act_text + " " + (getattr(event, "message_str", "") or "")).lower()
                _want_chibi = _chibi_enabled and any(
                    str(_kw).lower() in _chibi_scope for _kw in _chibi_keywords if str(_kw).strip()
                )
                if _chibi_enabled:
                    _explicit_chibi_ref = str(getattr(self.plugin_config, "chibi_ref_image", "") or "").strip()
                    if _explicit_chibi_ref:
                        _chibi_refs = [
                            item.strip()
                            for item in re.split(r"[\r\n]+", _explicit_chibi_ref)
                            if item.strip()
                        ]
                    else:
                        def _looks_like_chibi(_p):
                            _stem = os.path.splitext(os.path.basename(str(_p)))[0].lower()
                            return "chibi" in _stem or bool(re.search(r"(^|[-_.])q\d*$", _stem))

                        _chibi_refs = [r for r in _persona_refs if _looks_like_chibi(r)]
                    if _chibi_refs:
                        if _want_chibi:
                            _persona_refs = list(_chibi_refs)
                        else:
                            _persona_refs = [r for r in _persona_refs if r not in _chibi_refs] or list(_persona_refs)
                        target_refs = (_persona_refs + _extra_refs)[:MAX_REFERENCE_IMAGES_PER_REQUEST]
                        logger.info(
                            f"[OmniDraw] Q版形象：{'使用Q版' if _want_chibi else '使用默认'} -> "
                            f"{[os.path.basename(str(r)) for r in _persona_refs]}"
                        )
                # 只要有"别人/他物持机"的信号，就放开全身构图；否则一律按自拍处理。
                # [patched] 除画师写的 action 外，也看主人原话，避免 worker 改写时把
                # 「别人视角」「第三人称」这类关键信息丢掉
                _cam_text = _act_text + " " + (getattr(event, "message_str", "") or "")
                _cam_flag = str(camera or "").strip().lower()
                if _cam_flag in ("external", "third", "third_person", "thirdperson", "third_person_view", "他人", "别人", "他拍", "旁观"):
                    _has_external_camera = True
                elif _cam_flag in ("selfie", "first", "first_person", "firstperson", "自己", "自拍"):
                    _has_external_camera = False
                else:
                    # 模型没表态时，才退回关键词兜底
                    _has_external_camera = any(h in _cam_text for h in _external_camera_hints)
                _is_self_shot = not _has_external_camera
                optimized_actions = [fallback_action] * count if gif_requested else await self.prompt_optimizer.optimize(
                    fallback_action, count, session=session,
                    has_reference=bool(target_refs), selfie=_is_self_shot,
                    external_camera=_has_external_camera,
                )
                optimized_actions = self._normalize_plugin_prompts(optimized_actions, fallback_action, count)
                safe_refs = await self._process_and_save_images(target_refs, session=session)
                leased_paths = self._lease_cache_paths(safe_refs)

                try:
                    chain_to_use = "selfie" if self.plugin_config.chains.get("selfie") else "text2img"
                    chain_manager = ChainManager(self.plugin_config, session)
                    prompts = []
                    tasks = []
                    # safe_refs 是处理后的绝对路径。build_persona_prompt 会另外塞一个
                    # persona_ref（只带人设首图），而 target_refs 的第一段本来就是人设图，
                    # 首图已经在 user_refs 里了，留着 persona_ref 就是同一张图传两次。
                    # 这里按规范化后的路径确认它确实存在才删，处理失败的极端情况仍保留兜底。
                    _safe_ref_set = {os.path.abspath(str(ref)) for ref in safe_refs}
                    for optimized_action in optimized_actions:
                        final_prompt, kwargs = self.persona_manager.build_persona_prompt(optimized_action, chibi=_want_chibi)
                        if safe_refs:
                            kwargs["user_refs"] = safe_refs
                            _persona_first = kwargs.get("persona_ref")
                            if (
                                _persona_first
                                # URL 形态不参与本地路径比较（provider 侧自行处理）
                                and not str(_persona_first).startswith(("http://", "https://"))
                                and os.path.abspath(str(_persona_first)) in _safe_ref_set
                            ):
                                kwargs.pop("persona_ref", None)
                        kwargs.update(request_options)
                        prompts.append(final_prompt)
                        tasks.append(chain_manager.run_chain_with_metadata(chain_to_use, final_prompt, **kwargs))
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    if gif_requested:
                        results = await asyncio.gather(
                            *(self._materialize_gif_result(result, session, leased_result_paths) for result in results),
                            return_exceptions=True,
                        )
                        self._prune_cache_if_needed("temp_images", protected_paths=leased_result_paths)
                finally:
                    self._release_cache_paths(leased_paths)
        except BaseException:
            self._release_cache_paths(leased_result_paths)
            raise

        return {
            "prompts": prompts,
            "results": results,
            "requested_count": count,
            "raw_refs": raw_refs,
            "safe_refs": safe_refs,
            "mode": "selfie",
            "chain": chain_to_use,
            "leased_result_paths": leased_result_paths,
        }

    def _plugin_generation_response(self, generation: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Any]]:
        images = []
        valid_results = []
        errors = []
        prompts = list(generation.get("prompts", []) or [])
        for index, result in enumerate(generation.get("results", []) or [], start=1):
            result_prompt = str(prompts[index - 1]) if index <= len(prompts) else ""
            if isinstance(result, Exception):
                errors.append(self._safe_plugin_error_message(result))
                continue
            if not self._get_image_result_url(result):
                errors.append(f"empty image result at index {index}")
                continue
            valid_results.append(result)
            images.append(self._serialize_plugin_image_result(result, index, result_prompt))

        if not images:
            message = "所有绘图节点请求失败。"
            if errors:
                message = f"{message} {'; '.join(errors)}"
            return {"success": False, "message": message, "images": [], "errors": errors}, []

        response = {
            "success": True,
            "message": f"已成功生成 {len(images)} 张图片。",
            "images": images,
            "count": len(images),
            "requested_count": generation.get("requested_count", len(images)),
            "ref_count": len(generation.get("raw_refs", [])),
            "processed_ref_count": len(generation.get("safe_refs", [])),
            "mode": generation.get("mode", "text2img"),
            "chain": generation.get("chain", generation.get("mode", "text2img")),
        }
        if errors:
            response["errors"] = errors
        return response, valid_results

    async def generate_images_for_plugin(
        self,
        prompt: str,
        count: int = 1,
        aspect_ratio: str = "",
        size: str = "",
        extra_params: str = "",
        refs: Any = None,
        mode: str = "",
        event: Optional[AstrMessageEvent] = None,
        record_usage: bool = False,
        allow_local_refs: bool = False,
        use_gif: bool = False,
        frame_count: int = 9,
        frame_duration_ms: int = 200,
    ) -> Dict[str, Any]:
        """Generate image(s) for another plugin and return serializable image data.

        This method deliberately does not call event.send(). Existing chat commands
        and LLM tools keep their original "generate and send" behavior.
        """
        self._refresh_from_native_config_if_changed()
        prompt = str(prompt or "").strip()
        raw_refs = self._validated_plugin_image_refs(refs, allow_local_refs=allow_local_refs)
        generation_mode = self._plugin_generation_mode(mode)
        if not prompt and not raw_refs and generation_mode != "selfie":
            return {"success": False, "message": "缺少 prompt 或 refs。", "images": []}

        count = self._normalize_count(count)
        reserved_count = 0
        generation = {}
        if event is not None:
            permission_error = self._permission_denied_message(event)
            if permission_error:
                return {"success": False, "message": permission_error, "images": []}
            if record_usage:
                quota_error, reserved_count = self._reserve_image_quota(event, count)
            else:
                quota_error = self._image_quota_error_message(event, count)
            if quota_error:
                return {"success": False, "message": quota_error, "images": []}

        try:
            if generation_mode == "selfie":
                generation = await self._run_selfie_generation(
                    event,
                    prompt,
                    count,
                    aspect_ratio=aspect_ratio,
                    size=size,
                    extra_params=extra_params,
                    refs=raw_refs,
                    use_gif=use_gif,
                    frame_count=frame_count,
                    frame_duration_ms=frame_duration_ms,
                )
            else:
                generation = await self._run_text2img_generation(
                    event,
                    prompt or "根据参考图生成一张自然、清晰、符合原图语义的图片。",
                    count,
                    aspect_ratio=aspect_ratio,
                    size=size,
                    extra_params=extra_params,
                    refs=raw_refs,
                    use_gif=use_gif,
                    frame_count=frame_count,
                    frame_duration_ms=frame_duration_ms,
                )

            response, valid_results = self._plugin_generation_response(generation)
            if not response.get("success"):
                if event is not None and record_usage and reserved_count:
                    self._release_image_quota(event, reserved_count)
                return response

            if event is not None and record_usage:
                if reserved_count:
                    self._finalize_image_quota(event, reserved_count, len(valid_results))
                else:
                    self._record_generated_images(event, len(valid_results))
            return response
        except asyncio.CancelledError:
            if event is not None and record_usage and reserved_count:
                self._release_image_quota(event, reserved_count)
            raise
        except Exception:
            if event is not None and record_usage and reserved_count:
                self._release_image_quota(event, reserved_count)
            raise
        finally:
            if generation.get("leased_result_paths"):
                self._release_cache_paths(generation["leased_result_paths"])

    async def _send_generated_images(
        self,
        event: AstrMessageEvent,
        results: Iterable[Any],
        elapsed_seconds: Optional[float] = None,
        include_metadata: bool = False,
    ) -> int:
        sent = 0
        for result in results:
            if not self._get_image_result_url(result):
                continue
            if self._is_gif_result(result):
                await self._send_gif_result(event, result, elapsed_seconds, include_metadata)
            else:
                await event.send(event.chain_result(
                    self._build_image_success_components(result, elapsed_seconds, include_metadata=include_metadata)
                ))
            sent += 1
            await asyncio.sleep(0.5)
        return sent

    @filter.command("万象帮助")
    @handle_errors
    async def cmd_help(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        prefix = self._display_command_prefix()

        def cmd(name: str) -> str:
            return f"{prefix}{name}" if prefix else name

        msg = (
            f"📖 万象画卷 v{PLUGIN_VERSION}\n"
            f"{cmd('画')} [提示词] [--参数 值]\n"
            f"{cmd('gif')} [动作描述] [--frame_count 9 --frame_duration_ms 200]\n"
            f"{cmd('自拍')} [动作] [--参数 值]\n"
            f"{cmd('视频')} [提示词] [--参数 值]\n"
            f"{cmd('人设')}\n"
            f"{cmd('切换人设')} [序号/ID/名称]\n"
            f"{cmd('切换链路')} [画图/自拍/视频/副脑] [节点ID]\n"
            f"{cmd('切换模型')} [画图/自拍/视频] [序号或名称]\n"
            f"{cmd('签到')}\n"
            f"{cmd('清理缓存')}\n"
            f"{cmd('查看预设')} [预设名]\n"
            f"{cmd('添加预设')} [预设名] [提示词]\n"
            f"{cmd('删除预设')} [预设名]\n"
            f"{cmd('万象帮助')}\n\n"
            "GIF：使用 gpt-image-2.6-sunburst / flare 且开通 GIF 预览权限的 Images 节点。\n"
            "帧数 2–16，帧间隔 20–2000ms，默认 size=auto；自拍可加 --output_format gif。\n\n"
        )
        if self.plugin_config.presets:
            msg += "✨ 预设:\n" + "\n".join([cmd(str(preset)) for preset in self.plugin_config.presets.keys()])
        yield event.plain_result(msg)

    @filter.command("查看预设", prefix_optional=True)
    @handle_errors
    async def cmd_view_presets(
        self,
        event: AstrMessageEvent,
        p1: str = "",
        p2: str = "",
        p3: str = "",
        p4: str = "",
        p5: str = "",
    ) -> AsyncGenerator[Any, None]:
        permission_error = self._permission_denied_message(event)
        if permission_error:
            yield event.plain_result(permission_error)
            return
        fallback = " ".join(str(item) for item in [p1, p2, p3, p4, p5] if item).strip()
        selector = self._extract_command_message_any(event, PRESET_VIEW_COMMANDS + PRESET_LIST_COMMANDS, fallback)
        yield event.plain_result(self._build_preset_view_message(selector))

    @filter.command("极速宏", prefix_optional=True)
    @handle_errors
    async def cmd_fast_preset_list(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        permission_error = self._permission_denied_message(event)
        if permission_error:
            yield event.plain_result(permission_error)
            return
        yield event.plain_result(self._build_fast_preset_list_message())

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("添加预设", prefix_optional=True)
    @handle_errors
    async def cmd_add_preset(
        self,
        event: AstrMessageEvent,
        p1: str = "",
        p2: str = "",
        p3: str = "",
        p4: str = "",
        p5: str = "",
        p6: str = "",
        p7: str = "",
        p8: str = "",
        p9: str = "",
        p10: str = "",
    ) -> AsyncGenerator[Any, None]:
        fallback = " ".join(str(item) for item in [p1, p2, p3, p4, p5, p6, p7, p8, p9, p10] if item).strip()
        payload = self._extract_command_message_any(event, PRESET_ADD_COMMANDS, fallback)
        preset_name, preset_prompt = self._parse_preset_add_payload(payload)
        name_error = self._validate_preset_name(preset_name)
        if name_error:
            yield event.plain_result(f"{MessageEmoji.WARNING} {name_error}\n用法: /添加预设 [预设名] [提示词]")
            return
        if not preset_prompt:
            yield event.plain_result(f"{MessageEmoji.WARNING} 缺少提示词。\n用法: /添加预设 [预设名] [提示词]")
            return

        existed = await self._run_config_operation(self._upsert_preset, preset_name, preset_prompt)
        action = "已更新" if existed else "已添加"
        yield event.plain_result(f"{MessageEmoji.SUCCESS} {action}预设「{preset_name}」。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("删除预设", prefix_optional=True)
    @handle_errors
    async def cmd_delete_preset(
        self,
        event: AstrMessageEvent,
        p1: str = "",
        p2: str = "",
        p3: str = "",
        p4: str = "",
        p5: str = "",
    ) -> AsyncGenerator[Any, None]:
        fallback = " ".join(str(item) for item in [p1, p2, p3, p4, p5] if item).strip()
        selector = self._extract_command_message_any(event, PRESET_DELETE_COMMANDS, fallback)
        if not selector:
            yield event.plain_result(f"{MessageEmoji.WARNING} 缺少预设名。\n用法: /删除预设 [预设名]")
            return

        deleted_name = await self._run_config_operation(self._delete_preset, selector)
        if not deleted_name:
            yield event.plain_result(f"{MessageEmoji.WARNING} 找不到预设: {selector}\n可发送 /查看预设 查看所有预设名。")
            return
        yield event.plain_result(f"{MessageEmoji.SUCCESS} 已删除预设「{deleted_name}」。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("清理缓存")
    @handle_errors
    async def cmd_clear_cache(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        result = await asyncio.to_thread(lambda: self._clear_cache_images(reason="command"))
        yield event.plain_result(
            f"{MessageEmoji.SUCCESS} 缓存清理完成：删除 {result['deleted_count']} 个图片文件，"
            f"释放 {result['human_deleted_size']}。\n"
            "范围：仅 temp_images 与 user_refs 内的图片文件。"
        )

    @filter.command("签到")
    @handle_errors
    async def cmd_checkin(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        status = self._access_status(event)
        if not status.get("allowed", True):
            yield event.plain_result(self._permission_denied_message(event))
            return
        if status.get("unlimited"):
            yield event.plain_result(f"{MessageEmoji.INFO} 你已命中{status.get('reason') or '白名单'}，今日生图不受次数限制，无需签到。")
            return
        if self._daily_image_limit() <= 0:
            yield event.plain_result(f"{MessageEmoji.INFO} 当前未启用每日生图限制，无需签到。")
            return
        if not getattr(self.plugin_config, "enable_checkin", False):
            yield event.plain_result(f"{MessageEmoji.INFO} 当前未启用签到领额度。")
            return

        reply = ""
        with self._usage_lock:
            stats = self._current_usage_stats()
            users = stats.setdefault("users", {})
            user_id = status.get("user_id") or self._get_event_user_id(event)
            record = users.setdefault(user_id, {"user_id": user_id, "count": 0, "last_at": 0, "bonus": 0, "checkin_at": 0})
            used = self._to_nonnegative_int(record.get("count", 0))
            bonus = self._to_nonnegative_int(record.get("bonus", 0))
            checkin_at = self._to_nonnegative_int(record.get("checkin_at", 0))
            base_limit = self._daily_image_limit()
            if checkin_at > 0:
                reply = (
                    f"{MessageEmoji.INFO} 今日已经签到过啦：额外额度 +{bonus} 张，"
                    f"当前已使用 {used}/{base_limit + bonus} 张。"
                )
            else:
                bonus_min = self._to_nonnegative_int(getattr(self.plugin_config, "checkin_bonus_min", 1), 1)
                bonus_max = self._to_nonnegative_int(getattr(self.plugin_config, "checkin_bonus_max", 3), 3)
                if bonus_max < bonus_min:
                    bonus_max = bonus_min
                gained = random.randint(bonus_min, bonus_max) if bonus_max > bonus_min else bonus_min
                record["user_id"] = user_id
                record["count"] = used
                record["bonus"] = bonus + gained
                record["checkin_at"] = int(time.time())
                record["access_level"] = "limited"
                group_id = status.get("group_id") or self._get_event_group_id(event)
                if group_id:
                    record["group_id"] = group_id
                display_name = self._get_event_user_label(event).strip()
                if display_name and display_name != user_id:
                    record["display_name"] = display_name
                stats["total"] = sum(self._to_nonnegative_int(item.get("count", 0)) for item in users.values())
                self._persist_usage_stats()
                reply = (
                    f"{MessageEmoji.SUCCESS} 签到成功，今日额外生图额度 +{gained} 张。"
                    f"当前额度 {used}/{base_limit + bonus + gained} 张。"
                )
        yield event.plain_result(reply)

    @filter.command("人设")
    @handle_errors
    async def cmd_persona_list(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        permission_error = self._permission_denied_message(event)
        if permission_error:
            yield event.plain_result(permission_error)
            return

        msg = "🎭 可用人设:\n"
        for index, persona in enumerate(self.plugin_config.personas, start=1):
            marker = "👉" if persona.id == self.plugin_config.active_persona_id else "  "
            msg += f"{marker} [{index}] {persona.name} ({persona.id}) · 参考图 {len(persona.ref_images)} 张\n"
        msg += "\n使用 /切换人设 [序号/ID/名称] 切换自拍人格与对应参考图组。"
        yield event.plain_result(msg)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("切换人设")
    @handle_errors
    async def cmd_switch_persona(
        self,
        event: AstrMessageEvent,
        p1: str = "",
        p2: str = "",
        p3: str = "",
        p4: str = "",
        p5: str = "",
    ) -> AsyncGenerator[Any, None]:
        permission_error = self._permission_denied_message(event)
        if permission_error:
            yield event.plain_result(permission_error)
            return

        fallback = " ".join(str(item) for item in [p1, p2, p3, p4, p5] if item).strip()
        selector = self._extract_command_message(event, "切换人设", fallback)
        if not selector:
            yield event.plain_result(f"{MessageEmoji.WARNING} 缺少人设。用法: /切换人设 [序号/ID/名称]\n可先发送 /人设 查看列表。")
            return

        selected = await self._run_config_operation(self._set_active_persona, selector)
        if not selected:
            yield event.plain_result(f"{MessageEmoji.WARNING} 找不到人设: {selector}\n可先发送 /人设 查看列表。")
            return

        persona_name, reference_count = selected
        yield event.plain_result(
            f"{MessageEmoji.SUCCESS} 已切换至人设「{persona_name}」，"
            f"自拍将使用该人设的 {reference_count} 张参考图。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("切换链路")
    @handle_errors
    async def cmd_switch_chain(
        self,
        event: AstrMessageEvent,
        target: str = "",
        node_id: str = "",
    ) -> AsyncGenerator[Any, None]:
        permission_error = self._permission_denied_message(event)
        if permission_error:
            yield event.plain_result(permission_error)
            return

        target_map = {"画图": "text2img", "自拍": "selfie", "视频": "video", "副脑": "optimizer"}
        if target not in target_map:
            yield event.plain_result(f"{MessageEmoji.WARNING} 未知目标！支持: 画图/自拍/视频/副脑")
            return
        if not node_id:
            yield event.plain_result(f"{MessageEmoji.WARNING} 缺少节点 ID。用法: /切换链路 [目标] [节点ID]")
            return

        chain_key = target_map[target]
        changed = await self._run_config_operation(self._set_chain_config, chain_key, node_id)
        if not changed:
            yield event.plain_result(f"{MessageEmoji.WARNING} 找不到节点 ID: {node_id}")
            return

        yield event.plain_result(f"{MessageEmoji.SUCCESS} 已将 {target} 链路切换至节点: {node_id}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("切换模型")
    @handle_errors
    async def cmd_switch_model(
        self,
        event: AstrMessageEvent,
        target: str = "",
        model_idx: str = "",
    ) -> AsyncGenerator[Any, None]:
        permission_error = self._permission_denied_message(event)
        if permission_error:
            yield event.plain_result(permission_error)
            return

        target_map = {"画图": "text2img", "自拍": "selfie", "视频": "video"}
        if target and target not in target_map and not model_idx:
            model_idx = target
            target = "画图"
        if not target:
            target = "画图"
        if target not in target_map:
            yield event.plain_result(f"{MessageEmoji.WARNING} 未知目标！支持: 画图/自拍/视频")
            return

        chain_key = target_map[target]
        message = await self._run_config_operation(self._switch_model_config, chain_key, target, model_idx)
        yield event.plain_result(message)

    @filter.event_message_type(EventMessageType.ALL, priority=5)
    async def on_message_preset(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        text = self._get_event_text(event)
        allow_bare_command = self._event_is_at_or_wake_command(event)

        compact_view_selector = self._extract_compact_command_payload_any(
            text,
            PRESET_VIEW_COMMANDS,
            allow_bare=allow_bare_command,
        )
        if compact_view_selector:
            permission_error = self._permission_denied_message(event)
            if permission_error:
                yield event.plain_result(permission_error)
                self._stop_event_if_possible(event)
                return
            yield event.plain_result(self._build_preset_view_message(compact_view_selector))
            self._stop_event_if_possible(event)
            return

        if not self.plugin_config.presets:
            return
        cmd_name, extra_rules = self._parse_preset_trigger(text, allow_bare=allow_bare_command)
        if not cmd_name:
            return
        permission_error = self._permission_denied_message(event)
        if permission_error:
            yield event.plain_result(permission_error)
            self._stop_event_if_possible(event)
            return
        quota_error, reserved_count = self._reserve_image_quota(event, 1)
        if quota_error:
            yield event.plain_result(quota_error)
            self._stop_event_if_possible(event)
            return

        try:
            started_at = time.perf_counter()
            async with aiohttp.ClientSession() as session:
                raw_refs = self._get_event_images(event, include_at_avatars=True, at_after_command=cmd_name)
                preset_prompt = self.plugin_config.presets[cmd_name]
                safe_refs = await self._process_and_save_images(raw_refs, session=session)
                base_prompt, kwargs = self.cmd_parser.parse(preset_prompt)
                extra_prompt, extra_kwargs = self.cmd_parser.parse(extra_rules)
                kwargs.update(extra_kwargs)
                kwargs = self._sanitize_generation_kwargs(kwargs)
                prompt = self._build_preset_generation_prompt(base_prompt, extra_prompt)
                default_params = self._preview_default_params(session, "text2img", kwargs)
                user_param_count = len(kwargs)
                param_count = user_param_count + len(default_params)
                if safe_refs:
                    kwargs["user_refs"] = safe_refs
                leased_paths = self._lease_cache_paths(safe_refs)

                msg = self._format_pending_message(
                    self.plugin_config.draw_pending_message,
                    DEFAULT_DRAW_PENDING_MESSAGE,
                    command=cmd_name,
                    prompt=prompt,
                    ref_count=len(safe_refs),
                    param_count=param_count,
                    user_param_count=user_param_count,
                    default_param_count=len(default_params),
                    persona_name=self.plugin_config.persona_name,
                )
                if self.plugin_config.verbose_report:
                    msg += f"\n📝 宏对应提示词: {prompt}\n{self._format_param_count_line(param_count, default_params)}"
                    if extra_prompt:
                        msg += f"\n➕ 追加规则：{extra_prompt}"
                    msg += f"\n🖼️ 实际参考图：{len(safe_refs)} 张"
                pending_result = await self._send_plain_message(event, msg)
                if pending_result is not None:
                    yield pending_result

                try:
                    chain_manager = ChainManager(self.plugin_config, session)
                    result = await chain_manager.run_chain_with_metadata("text2img", prompt, **kwargs)
                finally:
                    self._release_cache_paths(leased_paths)
            delivery = await self._command_image_delivery(
                event, result, time.perf_counter() - started_at, is_gif_request(kwargs),
            )
            self._complete_image_quota(event, reserved_count, 1)
            if delivery is not None:
                yield delivery
            self._stop_event_if_possible(event)
        except asyncio.CancelledError:
            self._release_image_quota(event, reserved_count)
            raise
        except Exception as exc:
            self._release_image_quota(event, reserved_count)
            yield event.plain_result(
                self._build_command_error_message("on_message_preset", exc)
                or f"💥 绘制失败: {self._safe_plugin_error_message(exc)}"
            )
            self._stop_event_if_possible(event)

    @filter.command("画")
    @handle_errors
    async def cmd_draw(
        self,
        event: AstrMessageEvent,
        p1: str = "",
        p2: str = "",
        p3: str = "",
        p4: str = "",
        p5: str = "",
        p6: str = "",
        p7: str = "",
        p8: str = "",
        p9: str = "",
        p10: str = "",
    ) -> AsyncGenerator[Any, None]:
        fallback = " ".join(str(item) for item in [p1, p2, p3, p4, p5, p6, p7, p8, p9, p10] if item).strip()
        async for result in self._run_draw_command(event, "画", fallback):
            yield result

    @filter.command("gif")
    @handle_errors
    async def cmd_gif(
        self,
        event: AstrMessageEvent,
        p1: str = "",
        p2: str = "",
        p3: str = "",
        p4: str = "",
        p5: str = "",
        p6: str = "",
        p7: str = "",
        p8: str = "",
        p9: str = "",
        p10: str = "",
    ) -> AsyncGenerator[Any, None]:
        # A previously configured /gif macro keeps precedence and is not run twice.
        if self._find_preset_name("gif"):
            return
        fallback = " ".join(str(item) for item in [p1, p2, p3, p4, p5, p6, p7, p8, p9, p10] if item).strip()
        async for result in self._run_draw_command(event, "gif", fallback, use_gif=True):
            yield result

    async def _run_draw_command(
        self, event: AstrMessageEvent, command: str, fallback: str, use_gif: bool = False,
    ) -> AsyncGenerator[Any, None]:
        permission_error = self._permission_denied_message(event)
        if permission_error:
            yield event.plain_result(permission_error)
            return
        quota_error, reserved_count = self._reserve_image_quota(event, 1)
        if quota_error:
            yield event.plain_result(quota_error)
            return

        message = self._extract_command_message(event, command, fallback)
        raw_refs = self._get_event_images(event, include_at_avatars=True, at_after_command=command)
        if not message and not raw_refs:
            self._release_image_quota(event, reserved_count)
            yield event.plain_result(f"{MessageEmoji.WARNING} 请输入提示词或附带参考图。")
            return

        try:
            started_at = time.perf_counter()
            async with aiohttp.ClientSession() as session:
                safe_refs = await self._process_and_save_images(raw_refs, session=session)
                prompt, kwargs = self.cmd_parser.parse(message)
                if use_gif:
                    kwargs["output_format"] = "gif"
                kwargs = self._sanitize_generation_kwargs(kwargs)
                if not prompt and safe_refs:
                    prompt = (
                        "根据参考图生成连贯的 GIF 动图，保持主体一致并呈现自然动作。"
                        if is_gif_request(kwargs) else "根据参考图生成一张自然、清晰、符合原图语义的图片。"
                    )
                default_params = self._preview_default_params(session, "text2img", kwargs)
                user_param_count = len(kwargs)
                param_count = user_param_count + len(default_params)
                if safe_refs:
                    kwargs["user_refs"] = safe_refs
                leased_paths = self._lease_cache_paths(safe_refs)

                msg = self._format_pending_message(
                    self.plugin_config.draw_pending_message,
                    DEFAULT_DRAW_PENDING_MESSAGE,
                    command=command,
                    prompt=prompt,
                    ref_count=len(safe_refs),
                    param_count=param_count,
                    user_param_count=user_param_count,
                    default_param_count=len(default_params),
                    persona_name=self.plugin_config.persona_name,
                )
                if self.plugin_config.verbose_report:
                    msg += f"\n📝 最终提示词: {prompt}\n{self._format_param_count_line(param_count, default_params)}\n🖼️ 实际参考图：{len(safe_refs)} 张"
                pending_result = await self._send_plain_message(event, msg)
                if pending_result is not None:
                    yield pending_result

                try:
                    chain_manager = ChainManager(self.plugin_config, session)
                    result = await chain_manager.run_chain_with_metadata("text2img", prompt, **kwargs)
                finally:
                    self._release_cache_paths(leased_paths)
            delivery = await self._command_image_delivery(
                event, result, time.perf_counter() - started_at, is_gif_request(kwargs),
            )
            self._complete_image_quota(event, reserved_count, 1)
            if delivery is not None:
                yield delivery
        except asyncio.CancelledError:
            self._release_image_quota(event, reserved_count)
            raise
        except Exception:
            self._release_image_quota(event, reserved_count)
            raise

    @filter.command("自拍")
    @handle_errors
    async def cmd_selfie(
        self,
        event: AstrMessageEvent,
        p1: str = "",
        p2: str = "",
        p3: str = "",
        p4: str = "",
        p5: str = "",
        p6: str = "",
        p7: str = "",
        p8: str = "",
        p9: str = "",
        p10: str = "",
    ) -> AsyncGenerator[Any, None]:
        permission_error = self._permission_denied_message(event)
        if permission_error:
            yield event.plain_result(permission_error)
            return
        quota_error, reserved_count = self._reserve_image_quota(event, 1)
        if quota_error:
            yield event.plain_result(quota_error)
            return

        fallback = " ".join(str(item) for item in [p1, p2, p3, p4, p5, p6, p7, p8, p9, p10] if item).strip()
        message = self._extract_command_message(event, "自拍", fallback)
        try:
            user_input, kwargs = self.cmd_parser.parse(message)
            kwargs = self._sanitize_generation_kwargs(kwargs)
            user_input = user_input or "看着镜头微笑"
            started_at = time.perf_counter()
            async with aiohttp.ClientSession() as session:
                optimized_actions = (
                    [user_input] if is_gif_request(kwargs)
                    else await self.prompt_optimizer.optimize(user_input, count=1, session=session)
                )
                final_prompt, extra_kwargs = self.persona_manager.build_persona_prompt(
                    optimized_actions[0] if optimized_actions else user_input
                )
                extra_kwargs.update(kwargs)

                raw_refs = self._get_event_images(event)
                target_refs = raw_refs if raw_refs else self.plugin_config.persona_ref_images
                safe_refs = await self._process_and_save_images(target_refs, session=session)
                if safe_refs:
                    extra_kwargs["user_refs"] = safe_refs
                    if not raw_refs:
                        extra_kwargs.pop("persona_ref", None)
                leased_paths = self._lease_cache_paths(safe_refs)

                chain_to_use = "selfie" if self.plugin_config.chains.get("selfie") else "text2img"
                default_params = self._preview_default_params(session, chain_to_use, extra_kwargs)
                user_param_count = len(kwargs)
                param_count = user_param_count + len(default_params)
                msg = self._format_pending_message(
                    self.plugin_config.selfie_pending_message,
                    DEFAULT_SELFIE_PENDING_MESSAGE,
                    command="自拍",
                    prompt=final_prompt,
                    user_input=user_input,
                    ref_count=len(safe_refs),
                    param_count=param_count,
                    user_param_count=user_param_count,
                    default_param_count=len(default_params),
                    persona_name=self.plugin_config.persona_name,
                )
                if self.plugin_config.verbose_report:
                    msg += f"\n📝 构建提示词: {final_prompt}\n{self._format_param_count_line(param_count, default_params)}\n🖼️ 实际参考图：{len(safe_refs)} 张"
                pending_result = await self._send_plain_message(event, msg)
                if pending_result is not None:
                    yield pending_result

                try:
                    chain_manager = ChainManager(self.plugin_config, session)
                    result = await chain_manager.run_chain_with_metadata(chain_to_use, final_prompt, **extra_kwargs)
                finally:
                    self._release_cache_paths(leased_paths)
            delivery = await self._command_image_delivery(
                event, result, time.perf_counter() - started_at, is_gif_request(kwargs),
            )
            self._complete_image_quota(event, reserved_count, 1)
            if delivery is not None:
                yield delivery
        except asyncio.CancelledError:
            self._release_image_quota(event, reserved_count)
            raise
        except Exception:
            self._release_image_quota(event, reserved_count)
            raise

    @filter.command("视频")
    @handle_errors
    async def cmd_video(
        self,
        event: AstrMessageEvent,
        p1: str = "",
        p2: str = "",
        p3: str = "",
        p4: str = "",
        p5: str = "",
        p6: str = "",
        p7: str = "",
        p8: str = "",
        p9: str = "",
        p10: str = "",
    ) -> AsyncGenerator[Any, None]:
        permission_error = self._permission_denied_message(event)
        if permission_error:
            yield event.plain_result(permission_error)
            return

        fallback = " ".join(str(item) for item in [p1, p2, p3, p4, p5, p6, p7, p8, p9, p10] if item).strip()
        message = self._extract_command_message(event, "视频", fallback)
        raw_refs = self._get_event_images(event)
        if not message and not raw_refs:
            yield event.plain_result(f"{MessageEmoji.WARNING} 请输入视频提示词或附带参考图。")
            return

        safe_refs = []
        if raw_refs:
            needs_session = any(str(ref).startswith("http") for ref in raw_refs)
            if needs_session:
                async with aiohttp.ClientSession() as session:
                    safe_refs = await self._process_and_save_images(raw_refs, session=session)
            else:
                safe_refs = await self._process_and_save_images(raw_refs)
        prompt, kwargs = self.cmd_parser.parse(message)
        kwargs = self._sanitize_generation_kwargs(kwargs)
        if not prompt and safe_refs:
            prompt = "根据参考图生成一段自然、流畅、清晰的视频。"

        msg = f"{MessageEmoji.INFO} 视频任务已提交后台渲染..."
        if self.plugin_config.verbose_report:
            msg += f"\n📝 渲染提示词: {prompt}\n⚙️ 附加参数：{len(kwargs)} 个\n🖼️ 参考图/首尾帧：{len(safe_refs)} 张"
        pending_result = await self._send_plain_message(event, msg)
        if pending_result is not None:
            yield pending_result

        try:
            self._create_background_task(
                self.video_manager.background_task_runner(event, prompt, safe_refs, kwargs),
                kind="video",
                leased_paths=safe_refs,
            )
        except RuntimeError as exc:
            yield event.plain_result(f"{MessageEmoji.WARNING} {exc}")

    @llm_tool(name="generate_selfie")
    async def tool_generate_selfie(
        self,
        event: AstrMessageEvent,
        action: str = "",
        prompt: str = "",
        camera: str = "",
        count: int = 1,
        aspect_ratio: str = "",
        size: str = "",
        extra_params: str = "",
        return_result: bool = False,
        refs: str = "",
        use_gif: bool = False,
        frame_count: int = 9,
        frame_duration_ms: int = 200,
    ) -> str:
        """
        以此 AI 助理的固定人设拍摄自拍或生成角色 GIF 动图。
        【何时用】只有当画面里必须有助理本人出镜（自拍、对镜拍、举着手机拍自己、角色 GIF）时才用这个工具。
        【何时不要用】用户让你「拍一张桌子 / 窗户 / 房间 / 天空 / 街景 / 食物 / 桌上的东西」但画面里不需要你本人时，属于静物或场景照，必须改用 generate_image，不要把自己塞进画面，也不要写成"她举着手机拍某某"。
        用户要求眨眼、挥手等动态自拍或 GIF 时自主设 use_gif=true，并在 action 描述连续动作。
        GIF 需要已配置且有 GIF 预览权限的 gpt-image-2.6-sunburst/flare Images 节点；不可用时报告原因，不伪装静态图。
        Args:
            action (string): 动作、姿态、服装、场景或画面描述。
            prompt (string): action 的兼容别名，只在 action 为空时使用；正常请写 action。
            camera (string): 谁在拿相机。她本人举机对着自己拍填 selfie；别人帮她拍、支架定时拍、第三人称旁观视角填 external；拿不准就留空，插件会按画面描述自己判断。
            count (int): 需要生成的图片数量。默认为 1。
            aspect_ratio (string): [已弃用] 宽高比例，例如 1:1、3:4、9:16、16:9；OpenAI 标准通道会按比例换算为 size，请优先直接传 size。
            size (string): 分辨率或尺寸参数，例如 1024x1024。
            extra_params (string): 附加模型参数透传，格式为 --key value，可同时传多个。
            return_result (bool): 仅供其他插件显式调用时使用。为 true 时不自动下发图片，而是返回 JSON 图片结果。
            refs (string): 仅在 return_result 为 true 时使用。自拍参考图 URL、本地路径或 data URL；多个参考图可用换行分隔，也可传 JSON 数组字符串。
            use_gif (bool): 是否生成原生 GIF，默认 false 保持静态自拍。true 时绕过静态副脑，size 建议留空或 auto，aspect_ratio 留空。
            frame_count (int): use_gif=true 时的帧数，2 至 16，默认 9；count 是 GIF 文件数量而非帧数。
            frame_duration_ms (int): use_gif=true 时每帧间隔毫秒，20 至 2000，默认 200。模型按 10ms 取整。
        """
        action = str(action or "").strip() or str(prompt or "").strip()
        event = self._unwrap_tool_event(event)
        permission_error = self._permission_denied_message(event)
        if permission_error:
            if self._plugin_bool(return_result, default=False):
                return json.dumps({"success": False, "message": permission_error, "images": [], "mode": "selfie"}, ensure_ascii=False)
            return permission_error

        reserved_count = 0
        generation = {}
        try:
            if self._plugin_bool(return_result, default=False):
                explicit_refs = bool(str(refs or "").strip())
                result = await self.generate_images_for_plugin(
                    prompt=action,
                    count=count,
                    aspect_ratio=aspect_ratio,
                    size=size,
                    extra_params=extra_params,
                    refs=refs if explicit_refs else self._get_event_images(event),
                    mode="selfie",
                    event=event,
                    record_usage=True,
                    allow_local_refs=not explicit_refs,
                    use_gif=use_gif,
                    frame_count=frame_count,
                    frame_duration_ms=frame_duration_ms,
                )
                return json.dumps(result, ensure_ascii=False)
            count = self._normalize_count(count)
            quota_error, reserved_count = self._reserve_image_quota(event, count)
            if quota_error:
                return quota_error
            generation = await self._run_selfie_generation(
                event,
                action,
                count,
                aspect_ratio=aspect_ratio,
                size=size,
                extra_params=extra_params,
                use_gif=use_gif,
                frame_count=frame_count,
                frame_duration_ms=frame_duration_ms,
                camera=camera,
            )
            valid_results = [result for result in generation["results"] if self._get_image_result_url(result)]
            if not valid_results:
                raise RuntimeError(self._generation_failure_message(generation))
            sent = await self._send_generated_images(event, valid_results)
            self._complete_image_quota(event, reserved_count, sent)
            return f"系统提示：已成功生成并下发了 {sent} 张图。"
        except asyncio.CancelledError:
            self._release_image_quota(event, reserved_count)
            raise
        except Exception as exc:
            self._release_image_quota(event, reserved_count)
            logger.error(f"[OmniDraw] LLM 自拍工具失败: {exc}", exc_info=True)
            if self._plugin_bool(return_result, default=False):
                return json.dumps({
                    "success": False,
                    "message": f"画图失败 ({self._safe_plugin_error_message(exc)})。",
                    "images": [],
                    "mode": "selfie",
                }, ensure_ascii=False)
            return f"系统提示：画图失败 ({self._safe_plugin_error_message(exc)})。"
        finally:
            if generation.get("leased_result_paths"):
                self._release_cache_paths(generation["leased_result_paths"])

    @llm_tool(name="generate_image")
    async def tool_generate_image(
        self,
        event: AstrMessageEvent,
        prompt: str = "",
        action: str = "",
        count: int = 1,
        aspect_ratio: str = "",
        size: str = "",
        extra_params: str = "",
        return_result: bool = False,
        refs: str = "",
        use_gif: bool = False,
        frame_count: int = 9,
        frame_duration_ms: int = 200,
    ) -> str:
        """
        AI 画图 / GIF 动图工具。当用户要求绘图、改图、动态表情包或 GIF 时调用此工具。
        用户让你「拍一张」某个物品、食物、房间、桌面、窗外风景、街景等、且画面里不需要你本人出镜时，也用它，不要用 generate_selfie。
        用户要 GIF、循环动画或动态表情时自主设 use_gif=true，在 prompt 描述连续动作及循环，不要改用视频工具。
        普通图片保持 use_gif=false。GIF 需要有 GIF 预览权限的 gpt-image-2.6-sunburst/flare Images 节点。
        若 GIF 节点不可用，解释失败原因，不自动改成静态图，也不要反复重新生成。
        Args:
            prompt (string): 图片提示词，描述主体、风格、场景、构图和细节。
            action (string): prompt 的兼容别名，只在 prompt 为空时使用；正常请写 prompt。
            count (int): 图片数量。默认为 1。
            aspect_ratio (string): [已弃用] 宽高比例，例如 1:1、3:4、9:16、16:9；OpenAI 标准通道会按比例换算为 size，请优先直接传 size。
            size (string): 分辨率或尺寸参数，例如 1024x1024。
            extra_params (string): 其他模型参数透传，格式为 --key value，可同时传多个。
            return_result (bool): 仅供其他插件显式调用时使用。为 true 时不自动下发图片，而是返回 JSON 图片结果。
            refs (string): 仅在 return_result 为 true 时使用。参考图 URL、本地路径或 data URL；多个参考图可用换行分隔，也可传 JSON 数组字符串。
            use_gif (bool): 是否生成原生 GIF，默认 false。true 时绕过静态副脑，size 建议留空或 auto，aspect_ratio 留空。
            frame_count (int): use_gif=true 时的帧数，2 至 16，默认 9；count 是 GIF 文件数量而非帧数。
            frame_duration_ms (int): use_gif=true 时每帧间隔毫秒，20 至 2000，默认 200。模型按 10ms 取整。
        """
        prompt = str(prompt or "").strip() or str(action or "").strip()
        event = self._unwrap_tool_event(event)
        permission_error = self._permission_denied_message(event)
        if permission_error:
            if self._plugin_bool(return_result, default=False):
                return json.dumps({"success": False, "message": permission_error, "images": [], "mode": "text2img"}, ensure_ascii=False)
            return permission_error

        reserved_count = 0
        generation = {}
        try:
            if self._plugin_bool(return_result, default=False):
                explicit_refs = bool(str(refs or "").strip())
                result = await self.generate_images_for_plugin(
                    prompt=prompt,
                    count=count,
                    aspect_ratio=aspect_ratio,
                    size=size,
                    extra_params=extra_params,
                    refs=refs if explicit_refs else self._get_event_images(event),
                    event=event,
                    record_usage=True,
                    allow_local_refs=not explicit_refs,
                    use_gif=use_gif,
                    frame_count=frame_count,
                    frame_duration_ms=frame_duration_ms,
                )
                return json.dumps(result, ensure_ascii=False)
            count = self._normalize_count(count)
            quota_error, reserved_count = self._reserve_image_quota(event, count)
            if quota_error:
                return quota_error
            generation = await self._run_text2img_generation(
                event,
                prompt,
                count,
                aspect_ratio=aspect_ratio,
                size=size,
                extra_params=extra_params,
                use_gif=use_gif,
                frame_count=frame_count,
                frame_duration_ms=frame_duration_ms,
            )
            valid_results = [result for result in generation["results"] if self._get_image_result_url(result)]
            if not valid_results:
                raise RuntimeError(self._generation_failure_message(generation))
            sent = await self._send_generated_images(event, valid_results)
            self._complete_image_quota(event, reserved_count, sent)
            return f"系统提示：已成功下发 {sent} 张图。"
        except asyncio.CancelledError:
            self._release_image_quota(event, reserved_count)
            raise
        except Exception as exc:
            self._release_image_quota(event, reserved_count)
            logger.error(f"[OmniDraw] LLM 画图工具失败: {exc}", exc_info=True)
            if self._plugin_bool(return_result, default=False):
                return json.dumps({
                    "success": False,
                    "message": f"画图失败 ({self._safe_plugin_error_message(exc)})。",
                    "images": [],
                    "mode": "text2img",
                }, ensure_ascii=False)
            return f"系统提示：画图失败 ({self._safe_plugin_error_message(exc)})。"
        finally:
            if generation.get("leased_result_paths"):
                self._release_cache_paths(generation["leased_result_paths"])

    @llm_tool(name="generate_video")
    async def tool_generate_video(
        self,
        event: AstrMessageEvent,
        prompt: str,
        count: int = 1,
        aspect_ratio: str = "",
        size: str = "",
        extra_params: str = "",
    ) -> str:
        """
        AI 视频生成工具。当用户要求生成一段视频时调用。
        Args:
            prompt (string): 视频提示词，描述画面、动作、镜头运动、时长感和风格。
            count (int): 视频数量。默认为 1。
            aspect_ratio (string): 宽高比例，例如 9:16、16:9、1:1。
            size (string): 分辨率或尺寸参数，例如 1280x720、1920x1080。
            extra_params (string): 附加参数，透传至底层视频引擎，格式为 --key value。
        """
        permission_error = self._permission_denied_message(event)
        if permission_error:
            return permission_error

        try:
            count = self._normalize_count(count)
            raw_refs = self._get_event_images(event)
            safe_refs = []
            if raw_refs:
                needs_session = any(str(ref).startswith("http") for ref in raw_refs)
                if needs_session:
                    async with aiohttp.ClientSession() as session:
                        safe_refs = await self._process_and_save_images(raw_refs, session=session)
                else:
                    safe_refs = await self._process_and_save_images(raw_refs)
            kwargs = self._parse_extra_params(extra_params)
            if aspect_ratio:
                kwargs["aspect_ratio"] = aspect_ratio
            if size:
                kwargs["size"] = size

            accepted = 0
            for _ in range(count):
                try:
                    self._create_background_task(
                        self.video_manager.background_task_runner(
                            event,
                            prompt,
                            safe_refs,
                            kwargs,
                            include_metadata=False,
                        ),
                        kind="video",
                        leased_paths=safe_refs,
                    )
                    accepted += 1
                except RuntimeError:
                    break
            if not accepted:
                return "系统提示：后台视频任务队列已满，请稍后再试。"
            return f"系统提示：已在后台独立提交了 {accepted} 个视频渲染任务。请告诉用户正在渲染中。"
        except Exception as exc:
            logger.error(f"[OmniDraw] LLM 视频工具失败: {exc}", exc_info=True)
            return f"系统提示：失败 ({self._safe_plugin_error_message(exc)})。"
