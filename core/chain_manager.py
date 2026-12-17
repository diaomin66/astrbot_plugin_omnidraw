"""兜底链路调度器。"""

import time
from dataclasses import dataclass
from typing import Any, Dict

import aiohttp
from astrbot.api import logger
from ..constants import APIType
from ..models import PluginConfig
from ..providers import create_provider
from ..providers.base import AsyncTaskAcceptedError
from .image_options import is_gif_request, normalize_gif_options, provider_supports_gif
from .default_params import parse_default_params


@dataclass(frozen=True)
class ChainRunResult:
    image_url: str
    provider_id: str
    model: str
    elapsed_seconds: float
    output_format: str = ""


class ChainManager:
    def __init__(self, config: PluginConfig, session: aiohttp.ClientSession):
        self.config = config
        self.session = session

    async def run_chain(self, chain_name: str, prompt: str, **kwargs: Any) -> str:
        result = await self.run_chain_with_metadata(chain_name, prompt, **kwargs)
        return result.image_url

    def _effective_request_model(self, default_model: str, kwargs: Any) -> str:
        override = kwargs.get("model") if isinstance(kwargs, dict) else None
        return str(override or default_model or "").strip()

    # 节点级默认档位：配置字段 -> 实际请求参数
    PROVIDER_DEFAULT_PARAMETERS = (
        ("default_quality", "quality"),
        ("default_background", "background"),
        ("default_output_format", "output_format"),
    )
    # 只有标准生图与自定义端点的请求体会接受这些档位；透传给对话/Gemini 通道会被上游
    # 当成未知参数拒绝（gpt-image 系对未知字段直接 400），所以按协议类型收窄。
    PROVIDER_DEFAULT_PARAMETER_API_TYPES = (APIType.OPENAI_IMAGE, APIType.CUSTOM_ENDPOINT)

    def _apply_provider_defaults(self, provider_config: Any, kwargs: Any) -> dict:
        request_kwargs = dict(kwargs or {})
        if is_gif_request(request_kwargs):
            # Static default sizes can exceed the separate GIF frame/pixel budget.
            return normalize_gif_options(request_kwargs)

        # 节点默认参数串（--key value），新增档位不必再改插件。
        defaults = parse_default_params(getattr(provider_config, "default_params", ""))

        def _explicit(key: str) -> bool:
            target = key.casefold()
            return any(
                str(k).casefold() == target and bool(str(v or "").strip())
                for k, v in request_kwargs.items()
            )

        # size 只走这一处：无论是否生效都要从自由参数串里取走，避免后面当成自定义参数再透传一次。
        default_size = str(
            defaults.pop("size", "") or getattr(provider_config, "default_size", "") or ""
        ).strip()
        # 调用方给了 aspect_ratio 时不要补默认 size：否则比例请求会被默认尺寸顶掉，
        # 换算环节看到已有 size 就会丢弃 aspect_ratio，最终出一张方向错误的图。
        if (
            default_size
            and not _explicit("size")
            and not _explicit("resolution")
            and not _explicit("aspect_ratio")
        ):
            request_kwargs["size"] = default_size

        api_type = str(getattr(provider_config, "api_type", "") or "").strip()
        if api_type in self.PROVIDER_DEFAULT_PARAMETER_API_TYPES:
            for field_name, parameter in self.PROVIDER_DEFAULT_PARAMETERS:
                from_params = defaults.pop(parameter, "")
                # 调用方显式传入的参数优先于节点默认值。
                if _explicit(parameter):
                    continue
                default_value = str(from_params or getattr(provider_config, field_name, "") or "").strip()
                if default_value:
                    request_kwargs[parameter] = default_value
            # 其余自定义参数原样透传，节点默认串里写了什么就发什么。
            for key, value in defaults.items():
                if not _explicit(key):
                    request_kwargs[key] = value
        return request_kwargs

    def _default_injected_params(self, provider_config: Any, kwargs: Any) -> Dict[str, str]:
        """该节点会为本次请求补上的默认档位（只含调用方没显式传的键）。"""
        merged = self._apply_provider_defaults(provider_config, kwargs)
        explicit = {
            str(key).casefold()
            for key, value in dict(kwargs or {}).items()
            if str(value or "").strip()
        }
        return {
            str(key): str(value)
            for key, value in merged.items()
            if str(key).casefold() not in explicit and str(value or "").strip()
        }

    def _collect_eligible_providers(
        self,
        chain_name: str,
        *,
        gif_requested: bool,
        log_skips: bool = False,
    ) -> tuple[list[tuple[str, Any]], list[str], bool]:
        raw_chain = self.config.chains.get(chain_name)
        chain = []
        seen = set()
        for provider_id in raw_chain or []:
            provider_id = str(provider_id).strip()
            if provider_id and provider_id not in seen:
                seen.add(provider_id)
                chain.append(provider_id)
        if not chain:
            return [], [], False

        eligible: list[tuple[str, Any]] = []
        skipped_errors: list[str] = []
        for provider_id in chain:
            provider_config = self.config.get_provider(provider_id)
            if not provider_config:
                skipped_errors.append(f"{provider_id}: 节点不存在")
                if log_skips:
                    logger.warning(f"⚠️ 链路 [{chain_name}] 中的节点 [{provider_id}] 不存在。")
                continue
            if gif_requested and not provider_supports_gif(provider_config):
                skipped_errors.append(f"{provider_id}: GIF 需要 gpt-image-2.6-sunburst/flare 的 Images API 节点")
                if log_skips:
                    logger.warning(f"GIF 链路跳过不支持动图的节点 [{provider_id}]，不会降级为静态图。")
                continue
            if (
                (not provider_config.base_url or not provider_config.model)
                and provider_config.api_type != APIType.GEMINI_OFFICIAL
            ):
                skipped_errors.append(f"{provider_id}: 缺少接口地址或模型")
                if log_skips:
                    logger.warning(f"⚠️ 链路 [{chain_name}] 中的节点 [{provider_id}] 缺少接口地址或模型。")
                continue
            if not provider_config.has_api_key:
                skipped_errors.append(f"{provider_id}: 未配置 API Key")
                if log_skips:
                    logger.warning(f"⚠️ 链路 [{chain_name}] 中的节点 [{provider_id}] 未配置 API Key。")
                continue
            eligible.append((provider_id, provider_config))
        return eligible, skipped_errors, True

    def preview_provider_defaults(self, chain_name: str, kwargs: Any) -> Dict[str, str]:
        """预演链路首个可用节点会注入的默认参数，供生成前的提示消息计数。

        规则与 _apply_provider_defaults 一致；若首个节点失败切到备用节点，
        最终生效值可能不同，这里只用于「附加参数」的提前展示。
        """
        kwargs = normalize_gif_options(kwargs)
        eligible, _, _ = self._collect_eligible_providers(
            chain_name, gif_requested=is_gif_request(kwargs), log_skips=False
        )
        if not eligible:
            return {}
        return self._default_injected_params(eligible[0][1], kwargs)

    async def run_chain_with_metadata(self, chain_name: str, prompt: str, **kwargs: Any) -> ChainRunResult:
        kwargs = normalize_gif_options(kwargs)
        gif_requested = is_gif_request(kwargs)
        eligible, skipped_errors, has_chain = self._collect_eligible_providers(
            chain_name, gif_requested=gif_requested, log_skips=True
        )
        if not has_chain:
            raise ValueError(f"未找到链路配置: {chain_name}")

        last_error = None
        start_time = time.perf_counter()

        for provider_id, provider_config in eligible:

            logger.info(f"🚀 [Chain] 正在将任务交由节点 [{provider_id}] 处理...")
            try:
                provider = create_provider(provider_config, self.session)
                request_kwargs = self._apply_provider_defaults(provider_config, kwargs)
                result = await provider.generate_image(prompt, **request_kwargs)
                logger.info(f"✅ [Chain] 节点 [{provider_id}] 创作成功！")
                return ChainRunResult(
                    image_url=result,
                    provider_id=provider_id,
                    model=(
                        provider_config.model if gif_requested
                        else self._effective_request_model(provider_config.model, request_kwargs)
                    ),
                    elapsed_seconds=time.perf_counter() - start_time,
                    output_format="gif" if gif_requested else "",
                )

            except AsyncTaskAcceptedError as e:
                logger.error(
                    f"❌ [Chain] 节点 [{provider_id}] 异步任务已受理 (task_id={e.task_id}) 但未完成，"
                    f"为避免重复提交与计费，不切换备用节点: {e}"
                )
                raise

            except Exception as e:
                # 增强日志捕获
                error_detail = repr(e)
                last_error = error_detail
                logger.error(f"❌ [Chain] 节点 [{provider_id}] 发生异常: {error_detail}", exc_info=True)
                logger.warning("🔄 正在尝试切换到下一个备用节点...")
                continue

        failure_detail = last_error or "；".join(skipped_errors) or "没有可尝试的有效节点"
        raise RuntimeError(f"所有节点均已失败！最后一次报错内容: {failure_detail}")
