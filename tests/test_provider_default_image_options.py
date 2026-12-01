"""Issue #74: 图像节点应支持默认 quality / background / output_format。

语义与 default_size 一致：
- 留空即不传；
- 调用方显式传入的同名参数优先于节点默认值；
- GIF 请求仍走 GIF 参数校验，不叠加静态默认值；
- 只对标准生图与自定义端点注入，避免把未知字段塞给对话 / Gemini 通道导致上游 400。
"""

import json
import unittest
from pathlib import Path

import test_custom_endpoint as fixtures

ProviderConfig = fixtures.ProviderConfig
ChainManager = fixtures.ChainManager
models_module = fixtures.models_module

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "_conf_schema.json"

OPTION_FIELDS = ("default_quality", "default_background", "default_output_format")
OPTION_PARAMETERS = ("quality", "background", "output_format")


def make_provider(**overrides):
    kwargs = {
        "id": "node_1",
        "api_type": "openai_image",
        "base_url": "https://api.example.com/v1",
        "api_keys": ["sk-test"],
        "model": "gpt-image-2.6-flare",
        "timeout": 60.0,
    }
    kwargs.update(overrides)
    return ProviderConfig(**kwargs)


class ApplyProviderDefaultsTest(unittest.TestCase):
    def setUp(self):
        self.manager = ChainManager(None, None)

    def apply(self, provider, **kwargs):
        return self.manager._apply_provider_defaults(provider, kwargs)

    def test_empty_defaults_add_nothing(self):
        result = self.apply(make_provider())
        for parameter in ("size",) + OPTION_PARAMETERS:
            self.assertNotIn(parameter, result)

    def test_defaults_are_injected(self):
        provider = make_provider(
            default_size="1024x1024",
            default_quality="high",
            default_background="transparent",
            default_output_format="png",
        )
        result = self.apply(provider)
        self.assertEqual(result["size"], "1024x1024")
        self.assertEqual(result["quality"], "high")
        self.assertEqual(result["background"], "transparent")
        self.assertEqual(result["output_format"], "png")

    def test_explicit_arguments_win_over_defaults(self):
        provider = make_provider(
            default_size="1024x1024",
            default_quality="high",
            default_background="opaque",
            default_output_format="png",
        )
        result = self.apply(
            provider,
            size="512x512",
            quality="low",
            background="auto",
            output_format="webp",
        )
        self.assertEqual(result["size"], "512x512")
        self.assertEqual(result["quality"], "low")
        self.assertEqual(result["background"], "auto")
        self.assertEqual(result["output_format"], "webp")

    def test_explicit_size_does_not_block_option_defaults(self):
        # 回归：旧实现遇到 size/resolution 就提前 return，会把新档位一起跳过。
        provider = make_provider(default_quality="high", default_background="transparent")
        result = self.apply(provider, size="512x512")
        self.assertEqual(result["size"], "512x512")
        self.assertEqual(result["quality"], "high")
        self.assertEqual(result["background"], "transparent")

    def test_resolution_counts_as_explicit_size(self):
        provider = make_provider(default_size="1024x1024")
        result = self.apply(provider, resolution="2k")
        self.assertNotIn("size", result)

    def test_chat_and_gemini_channels_skip_option_defaults(self):
        for api_type in ("openai_chat", "gemini_official"):
            with self.subTest(api_type=api_type):
                provider = make_provider(
                    api_type=api_type,
                    default_size="1024x1024",
                    default_quality="high",
                    default_background="transparent",
                    default_output_format="png",
                )
                result = self.apply(provider)
                self.assertEqual(result.get("size"), "1024x1024")
                for parameter in OPTION_PARAMETERS:
                    self.assertNotIn(parameter, result)

    def test_custom_endpoint_gets_option_defaults(self):
        provider = make_provider(api_type="custom_endpoint", default_output_format="webp")
        result = self.apply(provider)
        self.assertEqual(result["output_format"], "webp")

    def test_gif_request_ignores_static_defaults(self):
        provider = make_provider(
            default_size="1024x1024",
            default_quality="high",
            default_background="transparent",
            default_output_format="png",
        )
        result = self.apply(provider, output_format="gif", frame_count=6)
        self.assertEqual(result["output_format"], "gif")
        # GIF 路径会自行把尺寸收敛成 auto，节点默认的静态尺寸不能覆盖它。
        self.assertEqual(result["size"], "auto")
        self.assertNotIn("quality", result)
        self.assertNotIn("background", result)


class ProviderConfigParsingTest(unittest.TestCase):
    def test_new_fields_are_parsed(self):
        providers = models_module._normalize_provider_configs(
            {
                "providers": [
                    {
                        "id": "node_1",
                        "api_type": "openai_image",
                        "base_url": "https://api.example.com/v1",
                        "api_keys": ["sk-test"],
                        "model": "gpt-image-2.6-flare",
                        "default_quality": "high",
                        "default_background": "transparent",
                        "default_output_format": "webp",
                    }
                ]
            },
            "providers",
            False,
        )
        self.assertEqual(len(providers), 1)
        provider = providers[0]
        self.assertEqual(provider.default_quality, "high")
        self.assertEqual(provider.default_background, "transparent")
        self.assertEqual(provider.default_output_format, "webp")

    def test_missing_fields_default_to_empty(self):
        providers = models_module._normalize_provider_configs(
            {
                "providers": [
                    {
                        "id": "node_1",
                        "api_type": "openai_image",
                        "base_url": "https://api.example.com/v1",
                        "api_keys": ["sk-test"],
                        "model": "gpt-image-2.6-flare",
                    }
                ]
            },
            "providers",
            False,
        )
        provider = providers[0]
        for field in OPTION_FIELDS:
            self.assertEqual(getattr(provider, field), "")


class SchemaConsistencyTest(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    def test_image_template_exposes_params_field(self):
        # 表单已把四个默认字段合并成单个 --key value 参数串，旧字段不再出现在 schema 里。
        items = self.schema["providers"]["templates"]["image_provider"]["items"]
        self.assertIn("default_params", items)
        for field in ("default_size",) + OPTION_FIELDS:
            with self.subTest(field=field):
                self.assertNotIn(field, items)

    def test_dataclass_has_matching_attributes(self):
        for field in OPTION_FIELDS:
            with self.subTest(field=field):
                self.assertTrue(hasattr(ProviderConfig("n", "openai_image", "", [], "", 60.0), field))


if __name__ == "__main__":
    unittest.main()
