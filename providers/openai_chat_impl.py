"""
AstrBot 万象画卷插件 v3.1 - OpenAI Chat 兼容实现
功能：支持高阶多模态参数动态透传 (兼容 Midjourney/Gemini 等走 Chat 通道的代理节点)
"""
import aiohttp
import json
from typing import Any
from astrbot.api import logger

from .base import (
    BaseProvider,
    build_chat_completions_endpoint,
    encode_image_bytes_to_data_url,
    extract_error_message,
    extract_image_url_from_response,
    read_response_text_limited,
    summarize_payload_json_for_log,
    summarize_response_text_for_log,
)


class OpenAIChatProvider(BaseProvider):
    async def generate_image(self, prompt: str, **kwargs: Any) -> str:
        current_key = self.get_current_key()
        if not current_key:
            raise ValueError("节点未配置 API Key！")

        target_refs = self.get_reference_images(**kwargs)
        loaded_refs = await self.load_reference_images(
            target_refs, max_images=self.effective_max_reference_images()
        )

        # 图片必须在文字之前 (Image First)
        user_content = [
            {
                "type": "image_url",
                "image_url": {"url": encode_image_bytes_to_data_url(image_bytes, mime_type)},
            }
            for image_bytes, mime_type in loaded_refs
        ]
        if user_content:
            logger.info(f"✅ [Chat/Vision通道] 成功将 {len(user_content)} 张参考图封装为视觉信号 (Image First)")

        # 只发送用户原始提示词，不额外拼接系统式指令。
        full_prompt = str(prompt or "")
        user_content.append({"type": "text", "text": full_prompt})
        logger.info(f"📝 [Chat/Vision通道] 最终发送给 API 的核心提示词:\n{full_prompt}")

        payload = {
            "model": self.config.model,
            "messages": [{"role": "user", "content": user_content}],
        }

        api_kwargs = self.filter_api_kwargs(kwargs)
        if api_kwargs:
            payload.update(api_kwargs)
            logger.info(f"📤 [Chat/Vision通道] 触发高级参数透传摘要: {summarize_payload_json_for_log(api_kwargs)}")

        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + current_key,
        }
        url = build_chat_completions_endpoint(self.config.base_url)
        timeout_obj = aiohttp.ClientTimeout(total=self._effective_submit_timeout())
        async with self.session.post(url, json=payload, headers=headers, timeout=timeout_obj) as response:
            status = response.status
            response_text = await read_response_text_limited(response)
            if status >= 400:
                logger.error("💥 Chat/Vision通道 API 返回错误摘要: " + summarize_response_text_for_log(response_text, max_string_length=500))
                raise RuntimeError("HTTP " + str(status) + ": " + extract_error_message(response_text))

            try:
                result = json.loads(response_text)
            except Exception:
                raise ValueError(
                    "Chat接口返回结构异常，响应不是 JSON: "
                    + summarize_response_text_for_log(response_text, max_string_length=500)
                )
            image_url = extract_image_url_from_response(result, self.config.base_url)
            if image_url:
                return image_url
            raise ValueError(
                "Chat接口未返回有效图片链接。API返回摘要: "
                + summarize_payload_json_for_log(result, max_string_length=500)
            )
