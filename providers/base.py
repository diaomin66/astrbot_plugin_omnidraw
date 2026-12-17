"""图片 Provider 基类。"""
import asyncio
import aiohttp
import base64
import hashlib
import json
import ipaddress
import math
import os
import re
import socket
import threading
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, Iterable, Optional, List, Tuple
from urllib.parse import parse_qsl, quote, urljoin, urlparse, urlunparse
from astrbot.api import logger
from ..constants import MAX_IMAGE_BYTES
from ..models import ProviderConfig
from ..core.image_options import is_gif_request, normalize_gif_options, provider_supports_gif
from ..utils import (
    IMAGE_KIND_TO_EXTENSION,
    IMAGE_MIME_TO_KIND,
    detect_image_kind as _image_kind,
    guess_image_content_type,
)

_VERSION_SEGMENT_RE = re.compile(r"^v\d+(?:beta\d*)?$", re.IGNORECASE)
_IMAGE_INDEX_KEY_RE = re.compile(r"image_?\d+")
_WHITESPACE_RE = re.compile(r"\s+")
_BASE64_COMPACT_RE = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_BASE64_CHARS_RE = re.compile(r"[A-Za-z0-9+/=\s]+")
_MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((data:image[^)]+|https?://[^)\s]+)\)")
_URL_CANDIDATE_RE = re.compile(r"(https?://[^\s\]\)\"']+)")
_IMAGE_URL_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|bmp|avif|tiff?)(?:$|/)")
_IMAGE_REL_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|bmp|avif)(?:[?#].*)?$", re.IGNORECASE)

_KEY_ROTATION_LOCK = threading.Lock()
_KEY_ROTATION_INDEX: Dict[str, int] = {}

_UPLOAD_URL_CACHE_LOCK = threading.Lock()
_UPLOAD_URL_CACHE: Dict[Tuple[str, str, str], Tuple[float, str]] = {}
_UPLOAD_URL_CACHE_TTL_SECONDS = 1800.0
_UPLOAD_URL_CACHE_MAX_ENTRIES = 128

MAX_REFERENCE_IMAGES = 14
MAX_REFERENCE_IMAGE_BYTES = 20 * 1024 * 1024
MAX_REFERENCE_TOTAL_BYTES = 64 * 1024 * 1024
MAX_PROVIDER_RESPONSE_BYTES = 64 * 1024 * 1024

ASYNC_TASK_PENDING_STATUSES = frozenset(
    {"pending", "queued", "submitted", "processing", "running", "in_progress"}
)
ASYNC_TASK_SUCCESS_STATUSES = frozenset({"completed", "succeeded", "success"})
ASYNC_TASK_FAILURE_STATUSES = frozenset(
    {"failed", "fail", "failure", "error", "cancelled", "canceled"}
)
ASYNC_TASK_ENVELOPE_STATUSES = frozenset({"ok", "true", "false"})


class AsyncTaskAcceptedError(RuntimeError):
    """Raised when an upstream async image task was already accepted (task_id issued)
    but polling timed out or failed transiently. ChainManager must NOT failover to another
    provider to avoid duplicate submissions and duplicate billing."""

    def __init__(self, message: str, *, task_id: str = "", provider_id: str = ""):
        super().__init__(message)
        self.task_id = str(task_id or "")
        self.provider_id = str(provider_id or "")

RESERVED_PROVIDER_PARAMETER_KEYS = frozenset(
    {
        "prompt",
        "model",
        "n",
        "stream",
        "messages",
        "input",
        "tools",
        "contents",
        "image",
        "images",
        "image_url",
        "user_ref",
        "user_refs",
        "persona_ref",
        "persona_refs",
    }
)

# 参考图参数由 get_reference_images() 消费，属于插件内部字段。
# 它们同样不能透传给上游，但不该按「误传的保留参数」告警。
REFERENCE_PROVIDER_KWARG_KEYS = frozenset(
    {"user_ref", "user_refs", "persona_ref", "persona_refs"}
)


def normalize_base_url(base_url: str) -> str:
    value = str(base_url or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    return urlunparse(parsed._replace(path=parsed.path.rstrip("/")))


def _append_url_path(value: str, suffix: str) -> str:
    parsed = urlparse(value)
    path = parsed.path.rstrip("/") + "/" + suffix.lstrip("/")
    return urlunparse(parsed._replace(path=path))


def is_complete_endpoint_url(base_url: str) -> bool:
    """Return True only for full URLs that point at a concrete request path."""
    parsed = urlparse(normalize_base_url(base_url))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    path = parsed.path.rstrip("/")
    if not path:
        return False
    segments = [segment for segment in path.split("/") if segment]
    if not segments:
        return False
    if len(segments) == 1 and _VERSION_SEGMENT_RE.fullmatch(segments[0]):
        return False
    if segments[-1].lower() == "api" or _VERSION_SEGMENT_RE.fullmatch(segments[-1]):
        return False
    return True


def _has_endpoint_path(base_url: str, endpoint_suffixes: Iterable[str]) -> bool:
    lowered = urlparse(base_url).path.rstrip("/").lower()
    return any(lowered.endswith(suffix) for suffix in endpoint_suffixes)


def _replace_endpoint_path(base_url: str, endpoint_suffix: str, replacement_suffix: str) -> str:
    parsed = urlparse(base_url)
    path = parsed.path.rstrip("/")
    if path.lower().endswith(endpoint_suffix):
        return urlunparse(parsed._replace(path=path[: -len(endpoint_suffix)] + replacement_suffix))
    return base_url


def strip_known_endpoint_path(base_url: str) -> str:
    base_url = normalize_base_url(base_url)
    parsed = urlparse(base_url)
    path = parsed.path.rstrip("/")
    for suffix in (
        "/chat/completions",
        "/responses",
        "/images/generations",
        "/images/edits",
        "/videos/generations",
    ):
        if path.lower().endswith(suffix):
            return urlunparse(parsed._replace(path=path[: -len(suffix)]))
    return base_url


def response_base_url(base_url: str) -> str:
    api_root = strip_known_endpoint_path(base_url)
    parsed = urlparse(api_root)
    path = parsed.path.rstrip("/")
    if path.lower().endswith("/v1"):
        return urlunparse(parsed._replace(path=path[:-3]))
    return api_root


def resolve_response_url(value: str, base_url: str) -> str:
    image_ref = str(value or "").strip()
    parsed_ref = urlparse(image_ref)
    if parsed_ref.scheme.lower() in {"http", "https"} or image_ref.lower().startswith("data:"):
        return image_ref
    response_root = response_base_url(base_url)
    parsed_root = urlparse(response_root)
    response_dir = urlunparse(parsed_root._replace(path=parsed_root.path.rstrip("/") + "/"))
    return urljoin(response_dir, image_ref)


def build_chat_completions_endpoint(base_url: str) -> str:
    base_url = normalize_base_url(base_url)
    if not base_url:
        return ""
    if _has_endpoint_path(base_url, ["/chat/completions"]):
        return base_url
    base_url = _replace_endpoint_path(base_url, "/responses", "/chat/completions")
    if _has_endpoint_path(base_url, ["/chat/completions"]):
        return base_url
    path = urlparse(base_url).path.rstrip("/").lower()
    suffix = "chat/completions" if path.endswith("/v1") else "v1/chat/completions"
    return _append_url_path(base_url, suffix)


def build_image_generations_endpoint(base_url: str) -> str:
    base_url = normalize_base_url(base_url)
    if not base_url:
        return ""
    if _has_endpoint_path(base_url, ["/images/generations"]):
        return base_url
    base_url = _replace_endpoint_path(base_url, "/images/edits", "/images/generations")
    if _has_endpoint_path(base_url, ["/images/generations"]):
        return base_url
    return _append_url_path(base_url, "images/generations")


def build_image_edits_endpoint(base_url: str, *, force_edits: bool = False) -> str:
    base_url = normalize_base_url(base_url)
    if not base_url:
        return ""
    if force_edits:
        base_url = _replace_endpoint_path(base_url, "/images/generations", "/images/edits")
    if _has_endpoint_path(base_url, ["/images/generations", "/images/edits"]):
        return base_url
    return _append_url_path(base_url, "images/edits")


def build_video_generations_endpoint(base_url: str) -> str:
    base_url = normalize_base_url(base_url)
    if not base_url:
        return ""
    if _has_endpoint_path(base_url, ["/videos/generations"]):
        return base_url
    return _append_url_path(base_url, "videos/generations")


def build_image_uploads_endpoint(base_url: str) -> str:
    api_root = strip_known_endpoint_path(base_url)
    if not api_root:
        return ""
    if _has_endpoint_path(api_root, ["/uploads/images"]):
        return api_root
    return _append_url_path(api_root, "uploads/images")


def mime_type_to_extension(mime_type: str) -> str:
    normalized = str(mime_type or "").split(";", 1)[0].strip().lower()
    kind = IMAGE_MIME_TO_KIND.get(normalized)
    return IMAGE_KIND_TO_EXTENSION.get(kind, ".png") if kind else ".png"


def encode_image_bytes_to_data_url(image_bytes: bytes, mime_type: str) -> str:
    return f"data:{mime_type};base64," + base64.b64encode(image_bytes).decode("ascii")


def extract_async_task_status(payload: Any) -> str:
    """Extract normalized lowercase task status from common async task payloads.

    Prefers status nested inside ``data`` (dict or first list item) over top-level,
    and ignores HTTP envelope values such as ``ok`` / ``true`` / ``false``.
    """
    if not isinstance(payload, dict):
        if isinstance(payload, (list, tuple)) and payload:
            return extract_async_task_status(payload[0])
        return ""

    sources: List[Dict[str, Any]] = []
    data_field = payload.get("data")
    if isinstance(data_field, dict):
        sources.append(data_field)
    elif isinstance(data_field, list) and data_field and isinstance(data_field[0], dict):
        sources.append(data_field[0])
    sources.append(payload)

    for source in sources:
        for key in ("status", "task_status", "state"):
            value = source.get(key)
            if isinstance(value, bool) or not isinstance(value, str):
                continue
            normalized = value.strip().lower()
            if not normalized or normalized in ASYNC_TASK_ENVELOPE_STATUSES:
                continue
            return normalized
    return ""


def extract_async_task_id(payload: Any) -> str:
    """Extract async task id from common submit responses without misreading unrelated ids."""
    if isinstance(payload, dict):
        task_id = payload.get("task_id")
        if isinstance(task_id, (str, int)) and not isinstance(task_id, bool) and str(task_id).strip():
            return str(task_id).strip()

        raw_id = payload.get("id")
        if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool):
            id_text = str(raw_id).strip()
            if id_text:
                status = extract_async_task_status(payload)
                if status in ASYNC_TASK_PENDING_STATUSES or id_text.lower().startswith("tsk_"):
                    return id_text

        for key in ("data", "result", "task"):
            if key in payload:
                nested = extract_async_task_id(payload.get(key))
                if nested:
                    return nested
        return ""

    if isinstance(payload, (list, tuple)):
        for item in payload:
            nested = extract_async_task_id(item)
            if nested:
                return nested
    return ""


def extract_uploaded_image_url(payload: Any, base_url: str) -> str:
    """Extract the public URL returned by POST /v1/uploads/images."""
    if isinstance(payload, dict):
        data_field = payload.get("data")
        if isinstance(data_field, dict):
            for key in ("url", "image_url", "file_url", "uri"):
                value = data_field.get(key)
                if isinstance(value, str) and value.strip():
                    return resolve_response_url(value.strip(), base_url)
        elif isinstance(data_field, list) and data_field:
            nested = extract_uploaded_image_url(data_field[0], base_url)
            if nested:
                return nested
        for key in ("url", "image_url", "file_url", "uri"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return resolve_response_url(value.strip(), base_url)
    return ""


def next_api_key(provider_id: str, api_keys: List[str], scope: str = "") -> str:
    keys = [str(key).strip() for key in api_keys if str(key).strip()]
    if not provider_id or not keys:
        return ""
    scope_text = str(scope or "").strip()
    rotation_scope = f"{provider_id}:{scope_text}" if scope_text else provider_id
    with _KEY_ROTATION_LOCK:
        idx = _KEY_ROTATION_INDEX.get(rotation_scope, 0)
        key = keys[idx % len(keys)]
        _KEY_ROTATION_INDEX[rotation_scope] = (idx + 1) % len(keys)
        return key


def _validated_image_content_type(source: str, advertised_content_type: str = "") -> str:
    advertised = str(advertised_content_type or "").split(";", 1)[0].strip().lower()
    if advertised:
        if not advertised.startswith("image/") or advertised == "image/svg+xml":
            raise RuntimeError(f"参考图响应类型不是受支持的图片: {advertised}")
        return advertised

    guessed = guess_image_content_type(source, fallback="").lower()
    if not guessed or guessed == "image/svg+xml":
        raise RuntimeError("无法确认参考图为受支持的图片类型")
    return guessed


def _image_kind_matches_mime(kind: str, mime_type: str) -> bool:
    expected = IMAGE_MIME_TO_KIND.get(str(mime_type or "").split(";", 1)[0].strip().lower())
    return bool(kind and expected and kind == expected)


def _validate_image_payload(payload: bytes, mime_type: str, source: str) -> bytes:
    if not payload:
        raise RuntimeError("参考图内容为空")
    kind = _image_kind(payload[:32])
    if not kind:
        raise RuntimeError(f"参考图内容不是支持的图片格式: {source}")
    if not _image_kind_matches_mime(kind, mime_type):
        raise RuntimeError(f"参考图内容与声明类型不匹配: {source}")
    return payload


def _validate_remote_reference_url(value: str) -> None:
    parsed = urlparse(str(value or "").strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise RuntimeError("参考图 URL 仅支持 http/https")
    if parsed.username or parsed.password:
        raise RuntimeError("参考图 URL 不允许包含用户凭据")
    try:
        addresses = socket.getaddrinfo(
            parsed.hostname,
            parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise RuntimeError(f"参考图域名解析失败: {exc}") from exc
    resolved = {item[4][0] for item in addresses if item and item[4]}
    if not resolved:
        raise RuntimeError("参考图域名没有可用地址")
    for address in resolved:
        try:
            if not ipaddress.ip_address(address).is_global:
                raise RuntimeError("参考图 URL 不允许访问本机、私网或链路本地地址")
        except ValueError as exc:
            raise RuntimeError("参考图域名解析结果无效") from exc


async def read_response_bytes_limited(response: Any, max_bytes: int = MAX_PROVIDER_RESPONSE_BYTES) -> bytes:
    headers = getattr(response, "headers", None) or {}
    content_length = headers.get("Content-Length") or headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise RuntimeError(f"响应体超过 {max_bytes} 字节上限")
        except ValueError:
            pass

    chunks = []
    total = 0
    content = getattr(response, "content", None)
    iter_chunked = getattr(content, "iter_chunked", None)
    if callable(iter_chunked):
        async for chunk in iter_chunked(64 * 1024):
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError(f"响应体超过 {max_bytes} 字节上限")
            chunks.append(chunk)
        return b"".join(chunks)

    read = getattr(response, "read", None)
    if callable(read):
        payload = await read()
        if len(payload) > max_bytes:
            raise RuntimeError(f"响应体超过 {max_bytes} 字节上限")
        return payload

    text = await response.text()
    payload = text.encode("utf-8")
    if len(payload) > max_bytes:
        raise RuntimeError(f"响应体超过 {max_bytes} 字节上限")
    return payload


async def read_response_text_limited(response: Any, max_bytes: int = MAX_PROVIDER_RESPONSE_BYTES) -> str:
    payload = await read_response_bytes_limited(response, max_bytes=max_bytes)
    encoding = getattr(response, "charset", None) or "utf-8"
    try:
        return payload.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        return payload.decode("utf-8", errors="replace")


def filter_provider_api_kwargs(kwargs: Dict[str, Any], provider_id: str = "") -> Dict[str, Any]:
    filtered: Dict[str, Any] = {}
    blocked = []
    for key, value in kwargs.items():
        key_text = str(key)
        lowered = key_text.casefold()
        if lowered in RESERVED_PROVIDER_PARAMETER_KEYS or _IMAGE_INDEX_KEY_RE.fullmatch(lowered):
            blocked.append(key_text)
            continue
        filtered[key] = value
    if blocked:
        prefix = f"[{provider_id}] " if provider_id else ""
        logger.warning(prefix + "已忽略禁止透传的 Provider 保留参数: " + ", ".join(sorted(blocked)))
    return filtered


def aspect_ratio_to_size(value: Any, *, long_side: int = 1024) -> str:
    """Convert an aspect ratio like "16:9" to a "WxH" size string.

    Long side is 1024 and both sides are rounded to multiples of 16,
    as the issue reporter suggested. Returns "" for unparseable input.
    """
    text = str(value or "").strip().replace("/", ":")
    if ":" in text:
        parts = text.split(":")
        if len(parts) != 2:
            return ""
        try:
            width_ratio = float(parts[0].strip())
            height_ratio = float(parts[1].strip())
        except ValueError:
            return ""
    else:
        try:
            ratio = float(text)
        except ValueError:
            return ""
        width_ratio, height_ratio = ratio, 1.0
    if width_ratio <= 0 or height_ratio <= 0:
        return ""

    def _round16(number: float) -> int:
        return max(16, int(round(number / 16.0)) * 16)

    if width_ratio >= height_ratio:
        return f"{long_side}x{_round16(long_side * height_ratio / width_ratio)}"
    return f"{_round16(long_side * width_ratio / height_ratio)}x{long_side}"


def convert_openai_image_size_kwargs(
    kwargs: Dict[str, Any], provider_id: str = ""
) -> Dict[str, Any]:
    """Drop aspect_ratio for the OpenAI image channel; convert it to size.

    When image_size is explicitly provided (e.g. Gemini / Nano Banana gateways
    that accept image_size + aspect_ratio and reject size alongside image_size),
    keep both untouched instead of synthesizing a conflicting size.
    An explicit, non-"auto" size wins and aspect_ratio is dropped.
    An invalid ratio is dropped (never sent to OpenAI).
    """
    converted = dict(kwargs)
    if any(
        str(key).casefold() == "image_size" and str(value or "").strip()
        for key, value in converted.items()
    ):
        return converted
    ratio = None
    found = False
    for key in list(converted):
        if str(key).casefold() == "aspect_ratio":
            # Pop every case variant: a leftover "Aspect_Ratio" key would
            # still be sent to OpenAI and rejected the same way.
            value = converted.pop(key)
            if not found:
                ratio = value
                found = True
    if not found:
        return converted
    # Normalize any case variant of "size" to the canonical key, so a
    # stray "Size" is not sent to OpenAI alongside the converted value.
    size = ""
    size_found = False
    for key in list(converted):
        if str(key).casefold() == "size":
            value = converted.pop(key)
            if not size_found:
                size = value
                size_found = True
    prefix = f"[{provider_id}] " if provider_id else ""
    if str(size or "").strip() and str(size).strip().lower() != "auto":
        logger.info(prefix + f"已忽略 aspect_ratio，已显式指定 size: {size}")
        converted["size"] = size
        return converted
    size_text = aspect_ratio_to_size(ratio)
    if not size_text:
        logger.warning(prefix + f"aspect_ratio 无效，已忽略: {ratio}")
        if size_found:
            converted["size"] = size
        return converted
    converted["size"] = size_text
    logger.info(prefix + f"aspect_ratio {ratio} 已换算为 size {size_text}")
    return converted


SENSITIVE_LOG_KEY_MARKERS = ("key", "token", "secret", "authorization", "password")
PROMPT_LOG_KEY_MARKERS = ("prompt", "input_text")
TEXT_PROMPT_LOG_KEYS = {"text", "input"}
DATA_IMAGE_URL_RE = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+", re.IGNORECASE)
BEARER_TOKEN_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[\s_-]*key|access[\s_-]*token|client[\s_-]*secret|token|secret|authorization|password)\b"
    r"\s*[:=]\s*['\"]?[^'\"\s,;}]+"
)
PROMPT_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(prompt|negative[\s_-]*prompt|input[\s_-]*text)\b\s*[:=]\s*['\"]?[^'\"\n\r;}]+"
)
OPENAI_STYLE_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{7,}\b")


def extract_error_message(payload: Any) -> str:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return summarize_text_for_log(payload, max_string_length=240)

    if not isinstance(payload, dict):
        if isinstance(payload, (list, tuple)):
            return summarize_payload_json_for_log(payload, max_string_length=240)
        return summarize_text_for_log(str(payload), max_string_length=240)

    error = payload.get("error")
    if isinstance(error, dict):
        for key in ("message", "msg", "detail", "error_msg", "code"):
            value = error.get(key)
            if value:
                if isinstance(value, (dict, list, tuple)):
                    return summarize_payload_json_for_log(value, max_string_length=240)
                return summarize_text_for_log(str(value), max_string_length=240)
        return summarize_payload_json_for_log(error, max_string_length=240)
    if error:
        return summarize_text_for_log(str(error), max_string_length=240)

    for key in ("message", "msg", "detail", "error_msg"):
        if payload.get(key):
            value = payload[key]
            if isinstance(value, (dict, list, tuple)):
                return summarize_payload_json_for_log(value, max_string_length=240)
            return summarize_text_for_log(str(value), max_string_length=240)

    return summarize_payload_json_for_log(payload, max_string_length=240)


def _looks_like_base64_blob(text: str) -> bool:
    compact = _WHITESPACE_RE.sub("", text)
    if len(compact) < 120 or len(compact) % 4:
        return False
    if not _BASE64_COMPACT_RE.fullmatch(compact):
        return False
    try:
        base64.b64decode(compact[:120], validate=True)
        return True
    except Exception:
        return False


def _image_data_url_summary(value: str) -> str:
    header = value.split(",", 1)[0]
    return f"<image_data_url header={header} chars={len(value)}>"


def _is_prompt_log_key(key_hint: str) -> bool:
    key = key_hint.lower()
    return key in TEXT_PROMPT_LOG_KEYS or any(marker in key for marker in PROMPT_LOG_KEY_MARKERS)


def _redact_text_fragments_for_log(text: str) -> str:
    text = DATA_IMAGE_URL_RE.sub(lambda match: _image_data_url_summary(match.group(0)), text)
    text = BEARER_TOKEN_RE.sub(r"\1<redacted>", text)
    text = SECRET_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}=<redacted>", text)
    text = PROMPT_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}=<redacted>", text)
    return OPENAI_STYLE_KEY_RE.sub("<redacted>", text)


def summarize_url_for_log(value: str) -> str:
    parsed = urlparse(str(value or ""))
    if not parsed.scheme or not parsed.netloc:
        return summarize_text_for_log(str(value), key_hint="url")
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    query = ""
    if parsed.query:
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        query = "&".join(f"{key}=<redacted>" for key, _ in pairs) if pairs else "<redacted_query>"
    fragment = "<redacted>" if parsed.fragment else ""
    return urlunparse((parsed.scheme, host, parsed.path, "", query, fragment))


def summarize_text_for_log(value: str, max_string_length: int = 160, key_hint: str = "") -> str:
    text = str(value or "")
    stripped = text.strip()
    lowered = stripped.lower()
    key_lowered = key_hint.lower()
    if lowered.startswith("data:image"):
        return _image_data_url_summary(stripped)
    if _is_prompt_log_key(key_lowered):
        label = "prompt" if "prompt" in key_lowered else key_lowered or "text"
        return f"<{label} chars={len(text)}>"
    if _looks_like_base64_blob(stripped):
        return f"<image_base64 chars={len(stripped)}>"
    redacted_text = _redact_text_fragments_for_log(text)
    if len(redacted_text) <= max_string_length:
        return redacted_text
    return f"{redacted_text[:max_string_length]}...<truncated chars={len(redacted_text)}>"


def summarize_payload_for_log(payload: Any, max_string_length: int = 160, key_hint: str = "") -> Any:
    """Build a compact, secret-safe payload summary for logs."""
    if isinstance(payload, dict):
        summary: Dict[str, Any] = {}
        for key, value in payload.items():
            key_text = str(key)
            if any(marker in key_text.lower() for marker in SENSITIVE_LOG_KEY_MARKERS):
                summary[key_text] = "<redacted>"
            else:
                summary[key_text] = summarize_payload_for_log(value, max_string_length, key_text)
        return summary
    if isinstance(payload, list):
        return [summarize_payload_for_log(item, max_string_length, key_hint) for item in payload]
    if isinstance(payload, tuple):
        return [summarize_payload_for_log(item, max_string_length, key_hint) for item in payload]
    if not isinstance(payload, str):
        return payload
    return summarize_text_for_log(payload, max_string_length, key_hint)


def summarize_payload_json_for_log(payload: Any, max_string_length: int = 160) -> str:
    return json.dumps(
        summarize_payload_for_log(payload, max_string_length=max_string_length),
        ensure_ascii=False,
        default=str,
    )


def summarize_response_text_for_log(value: str, max_string_length: int = 500) -> str:
    try:
        return summarize_payload_json_for_log(json.loads(value), max_string_length=max_string_length)
    except Exception:
        return summarize_text_for_log(value, max_string_length=max_string_length)


def extract_image_url_from_response(
    payload: Any, base_url: str, *, max_inline_bytes: Optional[int] = None,
) -> str:
    """Extract an image URL or data URL from common image/chat/responses shapes."""

    def check_inline_size(value: str) -> None:
        if max_inline_bytes is not None and len(_WHITESPACE_RE.sub("", value)) > 4 * ((max_inline_bytes + 2) // 3):
            raise ValueError(f"返回图片超过 {max_inline_bytes // 1024 // 1024} MiB 上限，请减少帧数或尺寸。")

    def from_text(text: str) -> str:
        text = str(text or "").strip()
        if not text:
            return ""
        if text.startswith("data:image"):
            return text
        if text.startswith("{") or text.startswith("["):
            try:
                nested = json.loads(text)
            except Exception:
                nested = None
            if nested is not None:
                nested_image = walk(nested)
                if nested_image:
                    return nested_image
        markdown_match = _MARKDOWN_IMAGE_RE.search(text)
        if markdown_match:
            return resolve_response_url(markdown_match.group(1), base_url)
        url_match = _URL_CANDIDATE_RE.search(text)
        if url_match:
            candidate = url_match.group(1).rstrip(".,;:!?，。；：！？>")
            parsed = urlparse(candidate)
            path = parsed.path.lower()
            query = parsed.query.lower()
            if (
                text == candidate
                or _IMAGE_URL_EXT_RE.search(path)
                or "format=image" in query
            ):
                return resolve_response_url(candidate, base_url)
        return ""

    def coerce_image_value(value: Any, assume_base64: bool = False) -> str:
        if isinstance(value, str):
            text = value.strip()
            extracted = from_text(text)
            if extracted:
                return extracted
            if assume_base64 and _BASE64_CHARS_RE.fullmatch(text):
                compact = _WHITESPACE_RE.sub("", text)
                check_inline_size(compact)
                try:
                    header = base64.b64decode(compact[:48], validate=False)
                except Exception:
                    return ""
                kind = _image_kind(header)
                if len(text) >= 80 or kind:
                    return f"data:image/{kind or 'png'};base64," + compact
            return ""
        return walk(value)

    def from_inline_data(value: Any) -> str:
        if not isinstance(value, dict):
            return ""
        if "mimeType" not in value and "mime_type" not in value:
            return ""
        data_value = value.get("data")
        if not isinstance(data_value, str):
            return ""
        data = data_value.strip()
        if not data:
            return ""
        mime_type = str(value.get("mimeType") or value.get("mime_type") or "image/png").strip() or "image/png"
        if not mime_type.split(";", 1)[0].lower().startswith("image/"):
            return ""
        compact_data = _WHITESPACE_RE.sub("", data)
        check_inline_size(compact_data)
        try:
            base64.b64decode(compact_data, validate=True)
        except Exception:
            return ""
        return f"data:{mime_type};base64,{compact_data}"

    def from_gemini_candidates(value: Any) -> str:
        if not isinstance(value, dict):
            return ""
        candidates = value.get("candidates")
        if not isinstance(candidates, list):
            return ""
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            content = candidate.get("content") or {}
            parts = content.get("parts") if isinstance(content, dict) else None
            if not isinstance(parts, list):
                continue
            last_inline_image = ""
            for part in parts:
                if not isinstance(part, dict):
                    continue
                for key in ("inlineData", "inline_data"):
                    image = from_inline_data(part.get(key))
                    if image:
                        last_inline_image = image
            if last_inline_image:
                return last_inline_image
        return ""

    def walk(value: Any) -> str:
        if isinstance(value, str):
            return from_text(value)
        if isinstance(value, list):
            for item in value:
                image = walk(item)
                if image:
                    return image
            return ""
        if not isinstance(value, dict):
            return ""

        gemini_image = from_gemini_candidates(value)
        if gemini_image:
            return gemini_image

        for key in ("inlineData", "inline_data"):
            image = from_inline_data(value.get(key))
            if image:
                return image

        if value.get("type") == "image_generation_call" and value.get("result"):
            image = coerce_image_value(value.get("result"), assume_base64=True)
            if image:
                return image

        for key in ("b64_json", "base64", "image_base64", "image_data", "binary_data_base64"):
            if key in value:
                image = coerce_image_value(value.get(key), assume_base64=True)
                if image:
                    return image

        if "image" in value:
            image_value = value.get("image")
            image = coerce_image_value(image_value, assume_base64=True)
            if image:
                return image
            if isinstance(image_value, str):
                text = image_value.strip()
                if _IMAGE_REL_EXT_RE.search(text):
                    return resolve_response_url(text, base_url)

        for key in ("url", "image_url", "uri"):
            if key in value:
                nested = value.get(key)
                if isinstance(nested, dict) and "url" in nested:
                    nested = nested.get("url")
                if isinstance(nested, str) and nested.strip():
                    image = from_text(nested)
                    return image or resolve_response_url(nested, base_url)
                image = coerce_image_value(nested)
                if image:
                    return image

        for key in (
            "data",
            "images",
            "output",
            "output_text",
            "result",
            "results",
            "choices",
            "message",
            "content",
            "text",
            "parts",
            "artifacts",
            "generations",
        ):
            if key in value:
                image = walk(value.get(key))
                if image:
                    return image

        return ""

    return walk(payload)


def validate_gif_result(image_ref: str) -> str:
    """Reject static inline results before fallback ends; URLs are checked on download."""
    if not image_ref.lower().startswith("data:"):
        if urlparse(image_ref).scheme.lower() not in {"http", "https"}:
            raise ValueError("GIF 返回地址必须是 HTTP(S) URL 或 Base64 图片。")
        return image_ref
    header, separator, encoded = image_ref.partition(",")
    if not separator or ";base64" not in header.lower():
        raise ValueError("GIF 返回数据不是有效的 Base64 图片。")
    compact = _WHITESPACE_RE.sub("", encoded)
    if len(compact) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
        raise ValueError("GIF 返回文件超过 20 MiB 上限，请减少帧数或尺寸。")
    try:
        payload = base64.b64decode(compact, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ValueError("GIF 返回数据的 Base64 编码无效。") from exc
    if len(payload) > MAX_IMAGE_BYTES:
        raise ValueError("GIF 返回文件超过 20 MiB 上限，请减少帧数或尺寸。")
    if _image_kind(payload[:32]) != "gif":
        raise ValueError("节点未返回 GIF 数据，拒绝将静态图片当作动图发送。")
    return "data:image/gif;base64," + compact


async def read_reference_image_bytes(
    image_path_or_url: str,
    session: aiohttp.ClientSession,
    *,
    url_validator: Any = None,
    log_prefix: str = "",
) -> Tuple[bytes, str]:
    """Read and validate a reference image from data URL, HTTP(S) URL, or local file."""
    source = str(image_path_or_url or "").strip()
    if not source:
        raise RuntimeError("参考图地址为空")

    if source.lower().startswith("data:"):
        header, separator, encoded = source.partition(",")
        media_type = header[5:].split(";", 1)[0].strip().lower()
        if not separator or ";base64" not in header.lower():
            raise RuntimeError("参考图 Data URL 必须使用 Base64 编码")
        mime_type = _validated_image_content_type(source, media_type)
        compact = _WHITESPACE_RE.sub("", encoded)
        if len(compact) > ((MAX_REFERENCE_IMAGE_BYTES + 2) // 3) * 4 + 4:
            raise RuntimeError(f"单张参考图超过 {MAX_REFERENCE_IMAGE_BYTES} 字节上限")
        try:
            payload = base64.b64decode(compact, validate=True)
        except Exception as exc:
            raise RuntimeError(f"Base64 参考图解析失败: {exc}") from exc
        if len(payload) > MAX_REFERENCE_IMAGE_BYTES:
            raise RuntimeError(f"单张参考图超过 {MAX_REFERENCE_IMAGE_BYTES} 字节上限")
        return _validate_image_payload(payload, mime_type, "data URL"), mime_type

    parsed = urlparse(source)
    if parsed.scheme.lower() in {"http", "https"}:
        if log_prefix:
            logger.info(f"{log_prefix} 正在下载网络参考图并转码...")
        validator = url_validator or _validate_remote_reference_url
        headers = {"User-Agent": "Mozilla/5.0"}
        current_url = source
        for redirect_count in range(4):
            await asyncio.to_thread(validator, current_url)
            async with session.get(
                current_url,
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if 300 <= response.status < 400:
                    location = str(response.headers.get("Location", "") or "").strip()
                    if not location or redirect_count >= 3:
                        raise RuntimeError("参考图重定向次数过多或缺少目标地址")
                    current_url = urljoin(current_url, location)
                    continue
                if response.status != 200:
                    raise RuntimeError(f"参考图下载失败，服务器返回状态码: {response.status}")
                response_headers = getattr(response, "headers", None) or {}
                mime_type = _validated_image_content_type(
                    current_url,
                    response_headers.get("Content-Type", ""),
                )
                payload = await read_response_bytes_limited(response, max_bytes=MAX_REFERENCE_IMAGE_BYTES)
                return _validate_image_payload(payload, mime_type, current_url), mime_type
        raise RuntimeError("参考图重定向次数过多")

    if not os.path.exists(source):
        raise RuntimeError(f"本地参考图不存在: {source}")
    if not os.path.isfile(source):
        raise RuntimeError(f"本地参考图不是普通文件: {source}")
    if os.path.islink(source):
        raise RuntimeError(f"本地参考图不允许使用符号链接: {source}")
    if os.path.getsize(source) > MAX_REFERENCE_IMAGE_BYTES:
        raise RuntimeError(f"单张参考图超过 {MAX_REFERENCE_IMAGE_BYTES} 字节上限")
    mime_type = _validated_image_content_type(source)
    with open(source, "rb") as image_file:
        payload = image_file.read(MAX_REFERENCE_IMAGE_BYTES + 1)
    if len(payload) > MAX_REFERENCE_IMAGE_BYTES:
        raise RuntimeError(f"单张参考图超过 {MAX_REFERENCE_IMAGE_BYTES} 字节上限")
    return _validate_image_payload(payload, mime_type, source), mime_type


class BaseProvider(ABC):
    ASYNC_POLL_INTERVAL_SECONDS = 2.0
    ASYNC_POLL_REQUEST_TIMEOUT_SECONDS = 15.0
    ASYNC_POLL_MAX_CONSECUTIVE_ERRORS = 5
    UPLOAD_REQUEST_TIMEOUT_SECONDS = 30.0

    def __init__(self, config: ProviderConfig, session: aiohttp.ClientSession):
        self.config = config
        self.session = session
        self._api_keys = [str(key).strip() for key in self.config.api_keys if str(key).strip()]

    def effective_max_reference_images(self, default_max: int = MAX_REFERENCE_IMAGES) -> int:
        configured = int(getattr(self.config, "max_reference_images", 0) or 0)
        if configured > 0:
            return min(configured, MAX_REFERENCE_IMAGES)
        return max(1, min(int(default_max), MAX_REFERENCE_IMAGES))

    def _effective_async_poll_timeout(self) -> float:
        configured = float(getattr(self.config, "async_poll_timeout", 0.0) or 0.0)
        base_timeout = float(getattr(self.config, "timeout", 60.0) or 60.0)
        total = configured if configured > 0 else base_timeout
        if not math.isfinite(total) or total <= 0:
            return 60.0
        return total

    def _effective_submit_timeout(self) -> float:
        base_timeout = float(getattr(self.config, "timeout", 60.0) or 60.0)
        if not math.isfinite(base_timeout) or base_timeout <= 0:
            return 60.0
        return max(1.0, base_timeout)

    @staticmethod
    def _parse_retry_after(headers: Any) -> Optional[float]:
        if not headers:
            return None
        value = None
        if isinstance(headers, dict):
            for k, v in headers.items():
                if str(k).lower() == "retry-after":
                    value = v
                    break
        else:
            getter = getattr(headers, "get", None)
            if callable(getter):
                value = getter("Retry-After") or getter("retry-after")
        if value is None:
            return None
        try:
            seconds = float(str(value).strip())
        except (TypeError, ValueError):
            return None
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return min(seconds, 30.0)

    @staticmethod
    def _is_public_http_url(source: str) -> bool:
        parsed = urlparse(str(source or "").strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return False
        try:
            _validate_remote_reference_url(source)
            return True
        except Exception:
            return False

    @staticmethod
    def _upload_cache_key(endpoint: str, api_key: str, image_bytes: bytes) -> Tuple[str, str, str]:
        key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
        content_hash = hashlib.sha256(image_bytes).hexdigest()
        return (endpoint, key_hash, content_hash)

    @classmethod
    def _get_cached_upload_url(
        cls,
        endpoint: str,
        api_key: str,
        image_bytes: bytes,
        *,
        cache_key: Optional[Tuple[str, str, str]] = None,
    ) -> str:
        resolved_key = cache_key or cls._upload_cache_key(endpoint, api_key, image_bytes)
        now = time.monotonic()
        with _UPLOAD_URL_CACHE_LOCK:
            entry = _UPLOAD_URL_CACHE.get(resolved_key)
            if not entry:
                return ""
            expires_at, url = entry
            if now >= expires_at:
                _UPLOAD_URL_CACHE.pop(resolved_key, None)
                return ""
            return url

    @classmethod
    def _set_cached_upload_url(
        cls,
        endpoint: str,
        api_key: str,
        image_bytes: bytes,
        url: str,
        *,
        cache_key: Optional[Tuple[str, str, str]] = None,
    ) -> None:
        resolved_key = cache_key or cls._upload_cache_key(endpoint, api_key, image_bytes)
        now = time.monotonic()
        with _UPLOAD_URL_CACHE_LOCK:
            expired = [k for k, (exp, _) in _UPLOAD_URL_CACHE.items() if now >= exp]
            for k in expired:
                _UPLOAD_URL_CACHE.pop(k, None)
            while len(_UPLOAD_URL_CACHE) >= _UPLOAD_URL_CACHE_MAX_ENTRIES:
                oldest_key = next(iter(_UPLOAD_URL_CACHE))
                _UPLOAD_URL_CACHE.pop(oldest_key, None)
            _UPLOAD_URL_CACHE[resolved_key] = (now + _UPLOAD_URL_CACHE_TTL_SECONDS, url)

    async def upload_reference_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        api_key: str,
        index: int = 1,
    ) -> str:
        upload_url = build_image_uploads_endpoint(self.config.base_url)
        if not upload_url:
            raise ValueError("无法构造参考图上传地址 /uploads/images。")

        cache_key = self._upload_cache_key(upload_url, api_key, image_bytes)
        cached_url = self._get_cached_upload_url(upload_url, api_key, image_bytes, cache_key=cache_key)
        if cached_url:
            logger.info(f"[{self.config.id}] 命中参考图上传缓存（第 {index} 张）")
            return cached_url

        ext = mime_type_to_extension(mime_type)
        form = aiohttp.FormData()
        form.add_field(
            "file",
            image_bytes,
            filename=f"reference_{index}{ext}",
            content_type=mime_type,
        )
        headers = {"Authorization": "Bearer " + api_key}
        upload_timeout = aiohttp.ClientTimeout(
            total=max(1.0, min(self.UPLOAD_REQUEST_TIMEOUT_SECONDS, float(self.config.timeout or 60.0)))
        )
        logger.info(
            f"📤 [{self.config.id}] 正在上传第 {index} 张参考图至 {summarize_url_for_log(upload_url)}"
        )
        async with self.session.post(upload_url, data=form, headers=headers, timeout=upload_timeout) as response:
            text = await read_response_text_limited(response)
            if response.status >= 400:
                logger.error(
                    f"💥 [{self.config.id}] 参考图上传失败: "
                    + summarize_response_text_for_log(text, max_string_length=500)
                )
                raise RuntimeError(f"参考图上传失败 HTTP {response.status}: {extract_error_message(text)}")
            try:
                payload = json.loads(text)
            except Exception as exc:
                raise RuntimeError(
                    "参考图上传接口未返回合法 JSON: " + summarize_response_text_for_log(text)
                ) from exc

        public_url = extract_uploaded_image_url(payload, self.config.base_url)
        if not public_url:
            raise RuntimeError(
                "参考图上传成功但未返回 URL: " + summarize_payload_json_for_log(payload, max_string_length=300)
            )
        self._set_cached_upload_url(upload_url, api_key, image_bytes, public_url, cache_key=cache_key)
        return public_url

    async def prepare_reference_image_urls(
        self,
        ref_images: List[str],
        *,
        api_key: str,
        default_max_images: int = MAX_REFERENCE_IMAGES,
    ) -> List[str]:
        max_images = self.effective_max_reference_images(default_max_images)
        if len(ref_images) > max_images:
            raise ValueError(f"单次请求最多支持 {max_images} 张参考图（当前传入 {len(ref_images)} 张）。")

        urls: List[str] = []
        total_uploaded_bytes = 0
        for index, ref in enumerate(ref_images, start=1):
            source = str(ref or "").strip()
            if not source:
                continue
            parsed = urlparse(source)
            if parsed.scheme.lower() in {"http", "https"} and await asyncio.to_thread(
                self._is_public_http_url, source
            ):
                logger.info(f"[{self.config.id}] 第 {index} 张参考图为公网 URL，直接透传")
                urls.append(source)
                continue

            try:
                image_bytes, mime_type = await self.read_reference_image(source)
            except Exception as exc:
                raise RuntimeError(f"读取第 {index} 张参考图数据失败: {exc}") from exc
            total_uploaded_bytes += len(image_bytes)
            if total_uploaded_bytes > MAX_REFERENCE_TOTAL_BYTES:
                raise RuntimeError(f"参考图总大小超过 {MAX_REFERENCE_TOTAL_BYTES} 字节上限")
            uploaded_url = await self.upload_reference_image(
                image_bytes,
                mime_type,
                api_key=api_key,
                index=index,
            )
            urls.append(uploaded_url)
        return urls

    def should_poll_async_task(self, payload: Any, *, allow_implicit: bool = False) -> Tuple[bool, str]:
        task_id = extract_async_task_id(payload)
        if not task_id:
            return False, ""
        status = extract_async_task_status(payload)
        if status in ASYNC_TASK_FAILURE_STATUSES:
            return False, task_id
        if status in ASYNC_TASK_PENDING_STATUSES:
            return True, task_id
        if getattr(self.config, "async_image_task", False) or allow_implicit:
            return True, task_id
        return False, ""

    @staticmethod
    def _resolve_custom_poll_url(submit_endpoint: str, poll_path: str, encoded_id: str) -> str:
        raw = str(poll_path or "").strip()
        if not raw:
            return ""
        replaced = raw.replace("{task_id}", encoded_id) if "{task_id}" in raw else (raw.rstrip("/") + "/" + encoded_id)
        parsed_custom = urlparse(replaced)
        if parsed_custom.scheme.lower() in {"http", "https"} and parsed_custom.netloc:
            return replaced
        parsed_submit = urlparse(submit_endpoint)
        if replaced.startswith("/"):
            if parsed_submit.scheme and parsed_submit.netloc:
                return f"{parsed_submit.scheme}://{parsed_submit.netloc}{replaced}"
            return replaced
        api_root = strip_known_endpoint_path(submit_endpoint)
        return _append_url_path(api_root or submit_endpoint, replaced)

    @classmethod
    def _build_async_poll_urls(
        cls, submit_endpoint: str, task_id: str, custom_poll_path: str = ""
    ) -> List[str]:
        encoded_id = quote(str(task_id).strip(), safe="")
        custom = cls._resolve_custom_poll_url(submit_endpoint, custom_poll_path, encoded_id)
        if custom:
            return [custom]

        candidates: List[str] = [submit_endpoint.rstrip("/") + "/" + encoded_id]
        api_root = strip_known_endpoint_path(submit_endpoint)
        if api_root:
            candidates.append(_append_url_path(api_root, f"tasks/{encoded_id}"))
        parsed = urlparse(submit_endpoint)
        if parsed.scheme and parsed.netloc:
            candidates.append(f"{parsed.scheme}://{parsed.netloc}/api/tasks/{encoded_id}")

        deduped: List[str] = []
        for candidate in candidates:
            if candidate and candidate not in deduped:
                deduped.append(candidate)
        return deduped

    @staticmethod
    def _extract_async_result_image(
        payload: Any, endpoint: str, *, max_inline_bytes: Optional[int] = None
    ) -> str:
        if isinstance(payload, dict):
            # Prefer explicit result/output containers first so echoed request image_urls are never mistaken for output.
            for key in ("result", "output", "outputs", "artifacts", "generations"):
                if key in payload:
                    found = extract_image_url_from_response(
                        payload.get(key), endpoint, max_inline_bytes=max_inline_bytes
                    )
                    if found:
                        return found
            data_field = payload.get("data")
            if isinstance(data_field, dict):
                for key in ("result", "output", "outputs", "data", "url", "image_url", "b64_json"):
                    if key in data_field:
                        found = extract_image_url_from_response(
                            data_field.get(key), endpoint, max_inline_bytes=max_inline_bytes
                        )
                        if found:
                            return found
            # Strip echoed reference image fields before fallback full walk.
            sanitized = {
                k: v
                for k, v in payload.items()
                if str(k).lower() not in {"image_urls", "reference_images", "input_images", "input"}
            }
            return extract_image_url_from_response(
                sanitized, endpoint, max_inline_bytes=max_inline_bytes
            )
        return extract_image_url_from_response(payload, endpoint, max_inline_bytes=max_inline_bytes)

    async def poll_async_image_task(
        self,
        submit_endpoint: str,
        task_id: str,
        headers: Dict[str, str],
        *,
        gif_requested: bool = False,
    ) -> str:
        custom_poll_path = str(getattr(self.config, "async_poll_path", "") or "").strip()
        poll_urls = self._build_async_poll_urls(submit_endpoint, task_id, custom_poll_path=custom_poll_path)
        poll_url_index = 0
        active_url = poll_urls[poll_url_index]
        poll_headers = {k: v for k, v in headers.items() if str(k).lower() != "content-type"}

        total_timeout = self._effective_async_poll_timeout()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + total_timeout
        poll_interval = max(0.0, float(self.ASYNC_POLL_INTERVAL_SECONDS))
        attempt = 0
        consecutive_errors = 0
        rate_limit_streak = 0
        next_sleep = poll_interval

        logger.info(
            f"⏳ [{self.config.id}] 异步生图任务已受理 task_id={task_id}，开始轮询 "
            f"{summarize_url_for_log(active_url)}（总预算 {total_timeout:.0f}s）"
        )

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            if attempt:
                await asyncio.sleep(min(next_sleep, remaining))
                next_sleep = poll_interval
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
            attempt += 1
            request_timeout = aiohttp.ClientTimeout(
                total=max(1.0, min(self.ASYNC_POLL_REQUEST_TIMEOUT_SECONDS, remaining))
            )
            try:
                async with self.session.get(
                    active_url, headers=poll_headers, timeout=request_timeout
                ) as response:
                    status_code = response.status
                    response_headers = getattr(response, "headers", None)
                    text = await read_response_text_limited(response)

                if status_code == 404 and poll_url_index + 1 < len(poll_urls):
                    poll_url_index += 1
                    active_url = poll_urls[poll_url_index]
                    logger.info(
                        f"🔄 [{self.config.id}] 轮询路径返回 404，回退至备用查询路径: "
                        f"{summarize_url_for_log(active_url)}"
                    )
                    attempt -= 1
                    continue

                if status_code == 429:
                    rate_limit_streak += 1
                    retry_after = self._parse_retry_after(response_headers)
                    if retry_after is not None:
                        next_sleep = max(poll_interval, retry_after)
                    else:
                        next_sleep = min(15.0, poll_interval * (2 ** min(rate_limit_streak - 1, 3)))
                    logger.warning(
                        f"⚠️ [{self.config.id}] 轮询任务 {task_id} 触发限流 HTTP 429 "
                        f"(第 {rate_limit_streak} 次)，{next_sleep:.2f}s 后继续查询，不放弃任务也不重新提交"
                    )
                    continue

                if status_code >= 500:
                    consecutive_errors += 1
                    next_sleep = min(15.0, poll_interval * (2 ** min(consecutive_errors - 1, 2)))
                    logger.warning(
                        f"⚠️ [{self.config.id}] 轮询任务 {task_id} 返回 HTTP {status_code} "
                        f"(连续异常 {consecutive_errors}/{self.ASYNC_POLL_MAX_CONSECUTIVE_ERRORS})，仅重试查询不重新提交"
                    )
                    if consecutive_errors >= self.ASYNC_POLL_MAX_CONSECUTIVE_ERRORS:
                        raise AsyncTaskAcceptedError(
                            f"异步图片任务 {task_id} 轮询连续返回 HTTP {status_code}，任务已受理未自动切换节点。",
                            task_id=task_id,
                            provider_id=self.config.id,
                        )
                    continue

                if status_code >= 400:
                    raise AsyncTaskAcceptedError(
                        f"异步图片任务 {task_id} 查询失败 HTTP {status_code}: {extract_error_message(text)}（任务已受理，未自动切换备用节点）",
                        task_id=task_id,
                        provider_id=self.config.id,
                    )

                try:
                    payload = json.loads(text)
                except Exception:
                    payload = text

                consecutive_errors = 0
                rate_limit_streak = 0
                next_sleep = poll_interval
                task_status = extract_async_task_status(payload)
                logger.info(
                    f"⏳ [{self.config.id}] 轮询图片任务 {task_id}，状态: {task_status or 'unknown'} (第 {attempt} 次)"
                )

                if task_status in ASYNC_TASK_FAILURE_STATUSES:
                    raise RuntimeError(
                        f"异步图片任务 {task_id} 执行失败: {extract_error_message(payload)}"
                    )

                if task_status in ASYNC_TASK_PENDING_STATUSES:
                    continue

                image_url = self._extract_async_result_image(
                    payload,
                    submit_endpoint,
                    max_inline_bytes=MAX_IMAGE_BYTES if gif_requested else None,
                )
                if image_url:
                    return validate_gif_result(image_url) if gif_requested else image_url

                if task_status in ASYNC_TASK_SUCCESS_STATUSES:
                    raise AsyncTaskAcceptedError(
                        f"异步图片任务 {task_id} 已完成但未找到图片数据（未自动切换备用节点）: "
                        + summarize_payload_json_for_log(payload, max_string_length=500),
                        task_id=task_id,
                        provider_id=self.config.id,
                    )
                # Unknown/empty status without image yet: keep polling until deadline.
            except asyncio.CancelledError:
                raise
            except AsyncTaskAcceptedError:
                raise
            except (RuntimeError, ValueError):
                raise
            except Exception as exc:
                consecutive_errors += 1
                next_sleep = min(15.0, poll_interval * (2 ** min(consecutive_errors - 1, 2)))
                logger.warning(
                    f"⚠️ [{self.config.id}] 轮询任务 {task_id} 网络异常 "
                    f"({consecutive_errors}/{self.ASYNC_POLL_MAX_CONSECUTIVE_ERRORS}): {exc}"
                )
                if consecutive_errors >= self.ASYNC_POLL_MAX_CONSECUTIVE_ERRORS:
                    raise AsyncTaskAcceptedError(
                        f"异步图片任务 {task_id} 轮询连续异常（{exc}），任务已受理未自动切换节点。",
                        task_id=task_id,
                        provider_id=self.config.id,
                    ) from exc

        raise AsyncTaskAcceptedError(
            f"异步图片任务 {task_id} 在 {total_timeout:.0f} 秒内未完成（任务已受理，未自动切换备用节点）。",
            task_id=task_id,
            provider_id=self.config.id,
        )

    def _build_edits_form_data(
        self,
        loaded_refs: List[Tuple[bytes, str]],
        prompt: str,
        api_kwargs: Dict[str, Any],
        *,
        field_name: str = "image[]",
    ) -> aiohttp.FormData:
        data = aiohttp.FormData()
        for idx, (image_bytes, mime_type) in enumerate(loaded_refs, start=1):
            ext = mime_type_to_extension(mime_type)
            data.add_field(
                field_name,
                image_bytes,
                filename=f"reference_{idx}{ext}",
                content_type=mime_type,
            )
        data.add_field("prompt", prompt)
        data.add_field("model", self.config.model)
        data.add_field("n", "1")
        for k, v in api_kwargs.items():
            data.add_field(k, str(v))
        return data

    async def _submit_image_request(
        self,
        url: str,
        *,
        headers: Dict[str, str],
        base_url: str,
        gif_requested: bool,
        json_payload: Optional[Dict[str, Any]] = None,
        form_data: Optional[Any] = None,
        allow_implicit_poll: bool = False,
        require_json: bool = True,
        channel_label: str = "",
    ) -> str:
        submit_timeout = aiohttp.ClientTimeout(total=self._effective_submit_timeout())
        try:
            if form_data is not None:
                ctx = self.session.post(url, data=form_data, headers=headers, timeout=submit_timeout)
            else:
                ctx = self.session.post(url, json=json_payload, headers=headers, timeout=submit_timeout)
            async with ctx as response:
                return await self._parse_image_response(
                    response,
                    base_url,
                    submit_url=url,
                    headers=headers,
                    gif_requested=gif_requested,
                    allow_implicit_poll=allow_implicit_poll,
                    require_json=require_json,
                    channel_label=channel_label,
                )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            if getattr(self.config, "async_image_task", False):
                prefix = f"{channel_label}" if channel_label else ""
                raise AsyncTaskAcceptedError(
                    f"{prefix}异步生图提交响应超时（{submit_timeout.total:.0f}s），任务可能已被上游受理，为避免重复提交不自动切换备用节点。",
                    task_id="unknown(submit_timeout)",
                    provider_id=self.config.id,
                ) from exc
            raise

    async def _parse_image_response(
        self,
        response: aiohttp.ClientResponse,
        base_url: str,
        *,
        submit_url: str = "",
        headers: Optional[Dict[str, str]] = None,
        gif_requested: bool = False,
        allow_implicit_poll: bool = False,
        require_json: bool = True,
        channel_label: str = "",
    ) -> str:
        status = response.status
        response_text = await read_response_text_limited(response)
        if status >= 400:
            err_prefix = f"💥 {channel_label} API 返回错误摘要: " if channel_label else "💥 API 返回错误摘要: "
            logger.error(err_prefix + summarize_response_text_for_log(response_text, max_string_length=500))
            raise RuntimeError("HTTP " + str(status) + ": " + extract_error_message(response_text))

        try:
            payload: Any = json.loads(response_text)
        except Exception:
            if require_json:
                raise ValueError(
                    "API 返回结构异常，响应不是 JSON: " + summarize_response_text_for_log(response_text)
                )
            payload = response_text

        task_status = extract_async_task_status(payload)
        if task_status in ASYNC_TASK_FAILURE_STATUSES:
            fail_prefix = f"{channel_label}异步图片任务失败: " if channel_label else "异步图片任务提交后即失败: "
            raise RuntimeError(fail_prefix + extract_error_message(payload))

        poll_endpoint = submit_url or build_image_generations_endpoint(base_url)
        should_poll, task_id = self.should_poll_async_task(payload, allow_implicit=allow_implicit_poll)
        if should_poll and task_status in ASYNC_TASK_PENDING_STATUSES:
            return await self.poll_async_image_task(
                poll_endpoint, task_id, headers or {}, gif_requested=gif_requested
            )

        image_url = extract_image_url_from_response(
            payload, base_url, max_inline_bytes=MAX_IMAGE_BYTES if gif_requested else None
        )
        if image_url:
            return validate_gif_result(image_url) if gif_requested else image_url

        if should_poll:
            return await self.poll_async_image_task(
                poll_endpoint, task_id, headers or {}, gif_requested=gif_requested
            )

        if isinstance(payload, (dict, list, tuple)):
            summary = summarize_payload_json_for_log(payload, max_string_length=500)
        else:
            summary = summarize_text_for_log(str(payload), max_string_length=500)
        missing_prefix = (
            f"{channel_label}接口返回结构异常，未找到图片数据: "
            if channel_label
            else "API 返回结构异常，未找到图片数据: "
        )
        raise ValueError(missing_prefix + summary)

    def get_current_key(self) -> str:
        scope = f"image:{self.config.api_type}:{normalize_base_url(self.config.base_url)}"
        return next_api_key(self.config.id, self._api_keys, scope=scope)

    def filter_api_kwargs(self, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        kwargs = {
            key: value
            for key, value in kwargs.items()
            if str(key).casefold() not in REFERENCE_PROVIDER_KWARG_KEYS
        }
        if is_gif_request(kwargs):
            if not provider_supports_gif(self.config):
                raise ValueError("GIF 需要 gpt-image-2.6-sunburst/flare 的 Images API 节点。")
            kwargs = normalize_gif_options(kwargs)
        return filter_provider_api_kwargs(kwargs, self.config.id)

    async def read_reference_image(self, image_path_or_url: str) -> Tuple[bytes, str]:
        return await read_reference_image_bytes(
            image_path_or_url,
            self.session,
            url_validator=_validate_remote_reference_url,
            log_prefix=f"[{self.config.id}]",
        )

    async def load_reference_images(
        self,
        refs: List[str],
        max_images: int = MAX_REFERENCE_IMAGES,
    ) -> List[Tuple[bytes, str]]:
        if len(refs) > max_images:
            raise ValueError(f"单次请求最多支持 {max_images} 张参考图。")

        loaded = []
        total_bytes = 0
        for index, ref in enumerate(refs, start=1):
            try:
                payload, mime_type = await self.read_reference_image(ref)
            except Exception as exc:
                raise RuntimeError(f"读取第 {index} 张参考图数据失败: {exc}")
            total_bytes += len(payload)
            if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
                raise RuntimeError(f"参考图总大小超过 {MAX_REFERENCE_TOTAL_BYTES} 字节上限")
            loaded.append((payload, mime_type))
        return loaded

    def get_reference_images(self, **kwargs: Any) -> List[str]:
        refs: List[str] = []
        for key in ("user_refs", "persona_refs"):
            value = kwargs.get(key)
            if isinstance(value, (list, tuple)):
                refs.extend(str(item) for item in value if item)

        for key in ("user_ref", "persona_ref"):
            value = kwargs.get(key)
            if value:
                refs.append(str(value))

        seen = set()
        return [ref for ref in refs if not (ref in seen or seen.add(ref))]

    @abstractmethod
    async def generate_image(self, prompt: str, **kwargs: Any) -> str:
        pass
