import asyncio
import aiohttp
import base64
import json
from typing import Any, Dict, Optional

from astrbot.api import logger
from ..constants import MAX_IMAGE_BYTES
from ..core.image_options import is_gif_request

from .base import (
    ASYNC_TASK_FAILURE_STATUSES,
    ASYNC_TASK_PENDING_STATUSES,
    AsyncTaskAcceptedError,
    BaseProvider,
    build_image_edits_endpoint,
    build_image_generations_endpoint,
    convert_openai_image_size_kwargs,
    extract_async_task_status,
    extract_error_message,
    extract_image_url_from_response,
    mime_type_to_extension,
    read_response_text_limited,
    summarize_payload_json_for_log,
    summarize_response_text_for_log,
    validate_gif_result,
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
        submit_timeout = aiohttp.ClientTimeout(total=self._effective_submit_timeout())

        if ref_images and ref_mode == "url_upload":
            url = build_image_generations_endpoint(base_url)
            logger.info(f"✅ 检测到 {len(ref_images)} 张参考图，按 url_upload 模式先上传再提交: {url}")
            image_urls = await self.prepare_reference_image_urls(ref_images, api_key=current_key)
            payload = {
                "model": self.config.model,
                "prompt": prompt,
                "n": 1,
            }
            payload.update(api_kwargs)
            payload["image_urls"] = image_urls
            logger.info(f"📤 [标准通道] 附带参考图 URL 的请求体摘要: {summarize_payload_json_for_log(payload)}")
            headers = {"Content-Type": "application/json", "Authorization": "Bearer " + current_key}
            return await self._submit_and_parse(
                url, headers=headers, submit_timeout=submit_timeout, base_url=base_url,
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
                payload = {
                    "model": self.config.model,
                    "prompt": prompt,
                    "n": 1,
                }
                for idx, (image_bytes, mime_type) in enumerate(loaded_refs, start=1):
                    image_value = f"data:{mime_type};base64," + base64.b64encode(image_bytes).decode("utf-8")
                    payload["image" if idx == 1 else f"image{idx}"] = image_value
                payload.update(api_kwargs)
                log_payload = {k: v for k, v in payload.items() if not str(k).startswith("image")}
                logger.info(f"📤 [标准通道] 附带高级参数的请求体摘要: {summarize_payload_json_for_log(log_payload)}")
                headers = {"Content-Type": "application/json", "Authorization": "Bearer " + current_key}
                return await self._submit_and_parse(
                    url, headers=headers, submit_timeout=submit_timeout, base_url=base_url,
                    gif_requested=gif_requested, json_payload=payload,
                )

            data = aiohttp.FormData()
            for idx, (image_bytes, mime_type) in enumerate(loaded_refs, start=1):
                ext = mime_type_to_extension(mime_type)
                data.add_field(
                    "image[]",
                    image_bytes,
                    filename=f"reference_{idx}{ext}",
                    content_type=mime_type,
                )

            data.add_field('prompt', prompt)
            data.add_field('model', self.config.model)
            data.add_field('n', '1')

            # 高级参数注入表单
            for k, v in api_kwargs.items():
                data.add_field(k, str(v))

            headers = {"Authorization": "Bearer " + current_key}
            return await self._submit_and_parse(
                url, headers=headers, submit_timeout=submit_timeout, base_url=base_url,
                gif_requested=gif_requested, form_data=data,
            )

        else:
            url = build_image_generations_endpoint(base_url)

            # 基础 Payload
            payload = {
                "model": self.config.model,
                "prompt": prompt,
                "n": 1
            }

            # 🚀 完美兼容 gptimage2 / gemini-3.1-image 规范
            # 暴力将所有高级参数塞入 JSON 的最外层，中转 API 会直接识别并调用底层
            payload.update(api_kwargs)

            logger.info(f"📤 [标准通道] 附带高级参数的请求体摘要: {summarize_payload_json_for_log(payload)}")

            headers = {"Content-Type": "application/json", "Authorization": "Bearer " + current_key}

            return await self._submit_and_parse(
                url, headers=headers, submit_timeout=submit_timeout, base_url=base_url,
                gif_requested=gif_requested, json_payload=payload,
            )

    async def _submit_and_parse(
        self,
        url: str,
        *,
        headers: Dict[str, str],
        submit_timeout: aiohttp.ClientTimeout,
        base_url: str,
        gif_requested: bool,
        json_payload: Optional[Dict[str, Any]] = None,
        form_data: Optional[Any] = None,
    ) -> str:
        try:
            if form_data is not None:
                ctx = self.session.post(url, data=form_data, headers=headers, timeout=submit_timeout)
            else:
                ctx = self.session.post(url, json=json_payload, headers=headers, timeout=submit_timeout)
            async with ctx as response:
                return await self._parse_response(
                    response, base_url, submit_url=url, headers=headers, gif_requested=gif_requested
                )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            if getattr(self.config, "async_image_task", False):
                raise AsyncTaskAcceptedError(
                    f"异步生图提交响应超时（{submit_timeout.total:.0f}s），任务可能已被上游受理，为避免重复提交不自动切换备用节点。",
                    task_id="unknown(submit_timeout)",
                    provider_id=self.config.id,
                ) from exc
            raise

    async def _parse_response(
        self,
        response: aiohttp.ClientResponse,
        base_url: str,
        *,
        submit_url: str = "",
        headers: Optional[Dict[str, str]] = None,
        gif_requested: bool = False,
    ) -> str:
        status = response.status
        response_text = await read_response_text_limited(response)
        if status >= 400:
            logger.error("💥 API 返回错误摘要: " + summarize_response_text_for_log(response_text, max_string_length=500))
            error_msg = extract_error_message(response_text)

            raise RuntimeError("HTTP " + str(status) + ": " + error_msg)

        try:
            result = json.loads(response_text)
        except Exception:
            raise ValueError("API 返回结构异常，响应不是 JSON: " + summarize_response_text_for_log(response_text))

        task_status = extract_async_task_status(result)
        if task_status in ASYNC_TASK_FAILURE_STATUSES:
            raise RuntimeError("异步图片任务提交后即失败: " + extract_error_message(result))

        should_poll, task_id = self.should_poll_async_task(result)
        if should_poll and task_status in ASYNC_TASK_PENDING_STATUSES:
            return await self.poll_async_image_task(
                submit_url or build_image_generations_endpoint(base_url),
                task_id,
                headers or {},
                gif_requested=gif_requested,
            )

        image_url = extract_image_url_from_response(
            result, base_url, max_inline_bytes=MAX_IMAGE_BYTES if gif_requested else None,
        )
        if image_url:
            return validate_gif_result(image_url) if gif_requested else image_url

        if should_poll:
            return await self.poll_async_image_task(
                submit_url or build_image_generations_endpoint(base_url),
                task_id,
                headers or {},
                gif_requested=gif_requested,
            )

        raise ValueError(
            "API 返回结构异常，未找到图片数据: "
            + summarize_payload_json_for_log(result, max_string_length=500)
        )
