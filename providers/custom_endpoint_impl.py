"""Custom full-endpoint image provider."""

import asyncio
import base64
import json
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import aiohttp
from astrbot.api import logger
from ..constants import MAX_IMAGE_BYTES
from ..core.image_options import is_gif_request

from .base import (
    ASYNC_TASK_FAILURE_STATUSES,
    ASYNC_TASK_PENDING_STATUSES,
    AsyncTaskAcceptedError,
    BaseProvider,
    extract_async_task_status,
    extract_error_message,
    extract_image_url_from_response,
    is_complete_endpoint_url,
    mime_type_to_extension,
    read_response_text_limited,
    summarize_payload_json_for_log,
    summarize_response_text_for_log,
    summarize_text_for_log,
    summarize_url_for_log,
    validate_gif_result,
)


class CustomEndpointProvider(BaseProvider):
    """Request exactly the configured URL while adapting payloads by endpoint shape."""

    @staticmethod
    def _coerce_json_value(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        try:
            return json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return value

    async def _get_image_bytes(self, image_path_or_url: str) -> bytes:
        image_bytes, _ = await self.read_reference_image(image_path_or_url)
        return image_bytes

    async def _encode_image_to_data_url(self, image_path_or_url: str) -> str:
        image_bytes, mime_type = await self.read_reference_image(image_path_or_url)
        return f"data:{mime_type};base64," + base64.b64encode(image_bytes).decode("utf-8")

    async def _encode_reference_images(self, ref_images: List[str], *, max_images: Optional[int] = None) -> List[str]:
        limit = self.effective_max_reference_images(max_images or 14)
        loaded_refs = await self.load_reference_images(ref_images, max_images=limit)
        return [
            f"data:{mime_type};base64," + base64.b64encode(image_bytes).decode("utf-8")
            for image_bytes, mime_type in loaded_refs
        ]

    def _endpoint(self) -> str:
        endpoint = str(self.config.base_url or "").strip()
        if not is_complete_endpoint_url(endpoint):
            raise ValueError(
                "自定义节点必须填写完整请求路径，例如 "
                "https://api.example.com/v1/images/generations，不能只填域名或 /v1。"
            )
        return endpoint

    def _endpoint_path(self, endpoint: str) -> str:
        return urlparse(endpoint).path.rstrip("/").lower()

    def _build_chat_payload(self, prompt: str, encoded_images: List[str], api_kwargs: Dict[str, Any]) -> Dict[str, Any]:
        content: List[Dict[str, Any]] = []
        for image_url in encoded_images:
            content.append({"type": "image_url", "image_url": {"url": image_url}})
        content.append(
            {
                "type": "text",
                "text": str(prompt or ""),
            }
        )
        payload = {"model": self.config.model, "messages": [{"role": "user", "content": content}]}
        payload.update(api_kwargs)
        return payload

    def _build_responses_payload(
        self,
        prompt: str,
        encoded_images: List[str],
        api_kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        content: List[Dict[str, Any]] = [{"type": "input_text", "text": prompt}]
        for image_url in encoded_images:
            content.append({"type": "input_image", "image_url": image_url})
        payload: Dict[str, Any] = {
            "model": self.config.model,
            "input": [{"role": "user", "content": content}] if encoded_images else prompt,
            "tools": [{"type": "image_generation"}],
        }
        payload.update(api_kwargs)
        return payload

    def _build_image_json_payload(
        self,
        prompt: str,
        encoded_images: List[str],
        api_kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"model": self.config.model, "prompt": prompt, "n": 1}
        for index, image_url in enumerate(encoded_images[:3]):
            payload["image" if index == 0 else f"image{index + 1}"] = image_url
        payload.update(api_kwargs)
        return payload

    async def _post_json(self, endpoint: str, headers: Dict[str, str], payload: Dict[str, Any]) -> str:
        timeout_obj = aiohttp.ClientTimeout(total=self._effective_submit_timeout())
        logger.info(f"📤 [自定义通道] 请求完整路径: {summarize_url_for_log(endpoint)}")
        logger.info(f"📤 [自定义通道] 请求体摘要: {summarize_payload_json_for_log(payload)}")
        try:
            async with self.session.post(endpoint, json=payload, headers=headers, timeout=timeout_obj) as response:
                return await self._parse_response(
                    response, endpoint, headers=headers, gif_requested=is_gif_request(payload)
                )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            if getattr(self.config, "async_image_task", False):
                raise AsyncTaskAcceptedError(
                    f"自定义异步生图提交响应超时（{timeout_obj.total:.0f}s），任务可能已被上游受理，为避免重复提交不自动切换备用节点。",
                    task_id="unknown(submit_timeout)",
                    provider_id=self.config.id,
                ) from exc
            raise

    async def _post_edits_form(
        self,
        endpoint: str,
        headers: Dict[str, str],
        prompt: str,
        ref_images: List[str],
        api_kwargs: Dict[str, Any],
    ) -> str:
        loaded_refs = await self.load_reference_images(
            ref_images, max_images=self.effective_max_reference_images(14)
        )
        data = aiohttp.FormData()
        for index, (image_bytes, mime_type) in enumerate(loaded_refs, start=1):
            ext = mime_type_to_extension(mime_type)
            data.add_field(
                "image" if len(ref_images) == 1 else "image[]",
                image_bytes,
                filename=f"reference_{index}{ext}",
                content_type=mime_type,
            )
        data.add_field("prompt", prompt)
        data.add_field("model", self.config.model)
        data.add_field("n", "1")
        for key, value in api_kwargs.items():
            data.add_field(key, str(value))

        timeout_obj = aiohttp.ClientTimeout(total=self._effective_submit_timeout())
        logger.info(f"📤 [自定义通道] 以 multipart 请求完整路径: {summarize_url_for_log(endpoint)}")
        try:
            async with self.session.post(endpoint, data=data, headers=headers, timeout=timeout_obj) as response:
                return await self._parse_response(
                    response, endpoint, headers=headers, gif_requested=is_gif_request(api_kwargs)
                )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            if getattr(self.config, "async_image_task", False):
                raise AsyncTaskAcceptedError(
                    f"自定义异步生图提交响应超时（{timeout_obj.total:.0f}s），任务可能已被上游受理，为避免重复提交不自动切换备用节点。",
                    task_id="unknown(submit_timeout)",
                    provider_id=self.config.id,
                ) from exc
            raise

    async def _parse_response(
        self,
        response: aiohttp.ClientResponse,
        endpoint: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        gif_requested: bool = False,
    ) -> str:
        text = await read_response_text_limited(response)
        if response.status >= 400:
            logger.error("💥 自定义通道 API 返回错误摘要: " + summarize_response_text_for_log(text, max_string_length=500))
            raise RuntimeError(f"HTTP {response.status}: {extract_error_message(text)}")

        try:
            payload = json.loads(text)
        except Exception:
            payload = text

        task_status = extract_async_task_status(payload)
        if task_status in ASYNC_TASK_FAILURE_STATUSES:
            raise RuntimeError("自定义异步图片任务失败: " + extract_error_message(payload))

        should_poll, task_id = self.should_poll_async_task(payload, allow_implicit=True)
        if should_poll and task_status in ASYNC_TASK_PENDING_STATUSES:
            return await self.poll_async_image_task(
                endpoint, task_id, headers or {}, gif_requested=gif_requested
            )

        image_url = extract_image_url_from_response(
            payload, endpoint, max_inline_bytes=MAX_IMAGE_BYTES if gif_requested else None,
        )
        if image_url:
            return validate_gif_result(image_url) if gif_requested else image_url

        if should_poll:
            return await self.poll_async_image_task(
                endpoint, task_id, headers or {}, gif_requested=gif_requested
            )

        if isinstance(payload, (dict, list, tuple)):
            payload_summary = summarize_payload_json_for_log(payload, max_string_length=500)
        else:
            payload_summary = summarize_text_for_log(str(payload), max_string_length=500)
        raise ValueError("自定义接口返回结构异常，未找到图片数据: " + payload_summary)

    async def generate_image(self, prompt: str, **kwargs: Any) -> str:
        current_key = self.get_current_key()
        if not current_key:
            raise ValueError("节点未配置 API Key！")
        if not self.config.model:
            raise ValueError("自定义节点未配置模型名！")

        endpoint = self._endpoint()
        endpoint_path = self._endpoint_path(endpoint)
        ref_images = self.get_reference_images(**kwargs)
        raw_api_kwargs = self.filter_api_kwargs(kwargs)
        headers = {"Authorization": "Bearer " + current_key}
        ref_mode = str(getattr(self.config, "reference_image_mode", "auto") or "auto").strip().lower()

        logger.info(f"📝 [自定义通道] 最终发送给 API 的核心提示词:\n{prompt}")

        if endpoint_path.endswith("/images/edits") and not ref_images:
            raise ValueError("自定义 /images/edits 完整路径需要至少一张参考图。")
        if endpoint_path.endswith("/images/edits"):
            return await self._post_edits_form(endpoint, headers, prompt, ref_images, raw_api_kwargs)

        if ref_images and is_gif_request(raw_api_kwargs):
            raise ValueError("参考图生成 GIF 需要 /images/edits；请为自定义节点填写该完整路径。")

        api_kwargs = {key: self._coerce_json_value(value) for key, value in raw_api_kwargs.items()}
        headers["Content-Type"] = "application/json"

        if ref_images and ref_mode == "url_upload" and not endpoint_path.endswith(("/chat/completions", "/responses")):
            image_urls = await self.prepare_reference_image_urls(ref_images, api_key=current_key)
            payload: Dict[str, Any] = {"model": self.config.model, "prompt": prompt, "n": 1}
            payload.update(api_kwargs)
            payload["image_urls"] = image_urls
            return await self._post_json(endpoint, headers, payload)

        if ref_images and not endpoint_path.endswith(("/chat/completions", "/responses")):
            max_json_images = self.effective_max_reference_images(3)
            if len(ref_images) > max_json_images:
                raise ValueError(f"自定义图片 JSON 接口最多支持 {max_json_images} 张参考图。")
            encoded_images = await self._encode_reference_images(ref_images, max_images=max_json_images)
        else:
            encoded_images = await self._encode_reference_images(ref_images)

        if endpoint_path.endswith("/chat/completions"):
            payload = self._build_chat_payload(prompt, encoded_images, api_kwargs)
        elif endpoint_path.endswith("/responses"):
            payload = self._build_responses_payload(prompt, encoded_images, api_kwargs)
        else:
            payload = self._build_image_json_payload(prompt, encoded_images, api_kwargs)

        return await self._post_json(endpoint, headers, payload)
