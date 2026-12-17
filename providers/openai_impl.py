from typing import Any, Dict

from astrbot.api import logger
from ..core.image_options import is_gif_request

from .base import (
    BaseProvider,
    build_image_edits_endpoint,
    build_image_generations_endpoint,
    convert_openai_image_size_kwargs,
    encode_image_bytes_to_data_url,
    summarize_payload_json_for_log,
)


class OpenAIProvider(BaseProvider):
    async def generate_image(self, prompt: str, **kwargs: Any) -> str:
        current_key = self.get_current_key()
        if not current_key:
            raise ValueError("节点未配置 API Key！")

        base_url = self.config.base_url
        ref_images = self.get_reference_images(**kwargs)

        logger.info(f"📝 [标准通道] 最终发送给 API 的核心提示词:\n{prompt}")

        api_kwargs = self.filter_api_kwargs(kwargs)
        api_kwargs = convert_openai_image_size_kwargs(api_kwargs, self.config.id)
        gif_requested = is_gif_request(api_kwargs)
        ref_mode = str(getattr(self.config, "reference_image_mode", "auto") or "auto").strip().lower()
        auth_headers = {"Authorization": "Bearer " + current_key}
        json_headers = {"Content-Type": "application/json", **auth_headers}

        if ref_images and ref_mode == "url_upload":
            url = build_image_generations_endpoint(base_url)
            logger.info(f"✅ 检测到 {len(ref_images)} 张参考图，按 url_upload 模式先上传再提交: {url}")
            image_urls = await self.prepare_reference_image_urls(ref_images, api_key=current_key)
            payload: Dict[str, Any] = {"model": self.config.model, "prompt": prompt, "n": 1}
            payload.update(api_kwargs)
            payload["image_urls"] = image_urls
            logger.info(f"📤 [标准通道] 附带参考图 URL 的请求体摘要: {summarize_payload_json_for_log(payload)}")
            return await self._submit_image_request(
                url, headers=json_headers, base_url=base_url,
                gif_requested=gif_requested, json_payload=payload,
            )

        if ref_images:
            url = build_image_edits_endpoint(
                base_url, force_edits=gif_requested or ref_mode == "multipart"
            )
            logger.info(f"✅ 检测到 {len(ref_images)} 张参考图，正切换至标准改图通道: {url}")
            is_generations_url = url.lower().split("?", 1)[0].endswith("/images/generations")
            max_images = self.effective_max_reference_images(3 if is_generations_url else 14)
            loaded_refs = await self.load_reference_images(ref_images, max_images=max_images)

            if is_generations_url:
                payload = {"model": self.config.model, "prompt": prompt, "n": 1}
                for idx, (image_bytes, mime_type) in enumerate(loaded_refs, start=1):
                    payload["image" if idx == 1 else f"image{idx}"] = encode_image_bytes_to_data_url(
                        image_bytes, mime_type
                    )
                payload.update(api_kwargs)
                logger.info(f"📤 [标准通道] 附带高级参数的请求体摘要: {summarize_payload_json_for_log(payload)}")
                return await self._submit_image_request(
                    url, headers=json_headers, base_url=base_url,
                    gif_requested=gif_requested, json_payload=payload,
                )

            data = self._build_edits_form_data(loaded_refs, prompt, api_kwargs, field_name="image[]")
            return await self._submit_image_request(
                url, headers=auth_headers, base_url=base_url,
                gif_requested=gif_requested, form_data=data,
            )

        url = build_image_generations_endpoint(base_url)
        payload = {"model": self.config.model, "prompt": prompt, "n": 1}
        payload.update(api_kwargs)
        logger.info(f"📤 [标准通道] 附带高级参数的请求体摘要: {summarize_payload_json_for_log(payload)}")
        return await self._submit_image_request(
            url, headers=json_headers, base_url=base_url,
            gif_requested=gif_requested, json_payload=payload,
        )
