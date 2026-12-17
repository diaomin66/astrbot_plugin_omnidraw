"""Custom full-endpoint image provider."""

import json
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from astrbot.api import logger
from ..core.image_options import is_gif_request

from .base import (
    BaseProvider,
    encode_image_bytes_to_data_url,
    is_complete_endpoint_url,
    summarize_payload_json_for_log,
    summarize_url_for_log,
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

    async def _encode_reference_images(self, ref_images: List[str], *, max_images: Optional[int] = None) -> List[str]:
        if not ref_images:
            return []
        limit = self.effective_max_reference_images(max_images or 14)
        loaded_refs = await self.load_reference_images(ref_images, max_images=limit)
        return [
            encode_image_bytes_to_data_url(image_bytes, mime_type)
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
        content: List[Dict[str, Any]] = [
            {"type": "image_url", "image_url": {"url": image_url}}
            for image_url in encoded_images
        ]
        content.append({"type": "text", "text": str(prompt or "")})
        payload: Dict[str, Any] = {"model": self.config.model, "messages": [{"role": "user", "content": content}]}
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
        for index, image_url in enumerate(encoded_images):
            payload["image" if index == 0 else f"image{index + 1}"] = image_url
        payload.update(api_kwargs)
        return payload

    async def _post_json(self, endpoint: str, headers: Dict[str, str], payload: Dict[str, Any]) -> str:
        logger.info(f"📤 [自定义通道] 请求完整路径: {summarize_url_for_log(endpoint)}")
        logger.info(f"📤 [自定义通道] 请求体摘要: {summarize_payload_json_for_log(payload)}")
        return await self._submit_image_request(
            endpoint,
            headers=headers,
            base_url=endpoint,
            gif_requested=is_gif_request(payload),
            json_payload=payload,
            allow_implicit_poll=True,
            require_json=False,
            channel_label="自定义",
        )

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
        data = self._build_edits_form_data(
            loaded_refs,
            prompt,
            api_kwargs,
            field_name="image" if len(ref_images) == 1 else "image[]",
        )
        logger.info(f"📤 [自定义通道] 以 multipart 请求完整路径: {summarize_url_for_log(endpoint)}")
        return await self._submit_image_request(
            endpoint,
            headers=headers,
            base_url=endpoint,
            gif_requested=is_gif_request(api_kwargs),
            form_data=data,
            allow_implicit_poll=True,
            require_json=False,
            channel_label="自定义",
        )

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

        if endpoint_path.endswith("/images/edits"):
            if not ref_images:
                raise ValueError("自定义 /images/edits 完整路径需要至少一张参考图。")
            return await self._post_edits_form(endpoint, headers, prompt, ref_images, raw_api_kwargs)

        if ref_images and is_gif_request(raw_api_kwargs):
            raise ValueError("参考图生成 GIF 需要 /images/edits；请为自定义节点填写该完整路径。")

        api_kwargs = {key: self._coerce_json_value(value) for key, value in raw_api_kwargs.items()}
        headers["Content-Type"] = "application/json"

        is_chat_or_responses = endpoint_path.endswith(("/chat/completions", "/responses"))
        if ref_images and ref_mode == "url_upload" and not is_chat_or_responses:
            image_urls = await self.prepare_reference_image_urls(ref_images, api_key=current_key)
            payload: Dict[str, Any] = {"model": self.config.model, "prompt": prompt, "n": 1}
            payload.update(api_kwargs)
            payload["image_urls"] = image_urls
            return await self._post_json(endpoint, headers, payload)

        if ref_images and not is_chat_or_responses:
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
