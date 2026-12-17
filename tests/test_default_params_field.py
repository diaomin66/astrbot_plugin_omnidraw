"""Issue #74 后续：图像节点的四个默认字段合并成一个 --key value 参数串。

约定：
- 语法与指令里的附加参数完全一致（--key value），逗号、分号、换行都能分隔；
- 调用方显式传入的同名参数优先；
- 除 size 外的参数只对标准生图与自定义端点透传，避免对话 / Gemini 通道 400；
- 旧版 default_size / default_quality / default_background / default_output_format 会折叠进新字段。
"""

import json
import unittest
from pathlib import Path

import test_custom_endpoint as fixtures

ProviderConfig = fixtures.ProviderConfig
ChainManager = fixtures.ChainManager
models_module = fixtures.models_module
parse_default_params = fixtures.chain_manager_module.parse_default_params
convert_openai_image_size_kwargs = fixtures.base_module.convert_openai_image_size_kwargs

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "_conf_schema.json"

LEGACY_FIELDS = ("default_size", "default_quality", "default_background", "default_output_format")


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


def raw_provider(**overrides):
    raw = {
        "id": "node_1",
        "api_type": "openai_image",
        "base_url": "https://api.example.com/v1",
        "api_keys": ["sk-test"],
        "model": "gpt-image-2.6-flare",
    }
    raw.update(overrides)
    return raw


class ParseDefaultParamsTest(unittest.TestCase):
    def test_comma_separated(self):
        self.assertEqual(
            parse_default_params("--size 3840x2160, --quality max"),
            {"size": "3840x2160", "quality": "max"},
        )

    def test_space_newline_and_fullwidth_semicolon(self):
        self.assertEqual(
            parse_default_params("--size 1024x1024\n--quality high；--background transparent"),
            {"size": "1024x1024", "quality": "high", "background": "transparent"},
        )

    def test_empty_string_returns_empty_dict(self):
        self.assertEqual(parse_default_params("   "), {})
        self.assertEqual(parse_default_params(None), {})

    def test_bare_flag_becomes_true(self):
        self.assertEqual(parse_default_params("--hd"), {"hd": True})

    def test_missing_double_dash_prefix_is_tolerated(self):
        self.assertEqual(parse_default_params("size 1024x1024"), {"size": "1024x1024"})


class DefaultParamsInjectionTest(unittest.TestCase):
    def setUp(self):
        self.manager = ChainManager(None, None)

    def apply(self, provider, **kwargs):
        return self.manager._apply_provider_defaults(provider, kwargs)

    def test_params_string_is_injected(self):
        provider = make_provider(
            default_params="--size 1024x1024, --quality high, --background transparent, --output_format png"
        )
        result = self.apply(provider)
        self.assertEqual(result["size"], "1024x1024")
        self.assertEqual(result["quality"], "high")
        self.assertEqual(result["background"], "transparent")
        self.assertEqual(result["output_format"], "png")

    def test_explicit_argument_wins_over_params_string(self):
        provider = make_provider(default_params="--size 1024x1024, --quality high")
        result = self.apply(provider, quality="low")
        self.assertEqual(result["quality"], "low")
        self.assertEqual(result["size"], "1024x1024")

    def test_unknown_parameter_is_passed_through(self):
        provider = make_provider(default_params="--moderation low")
        self.assertEqual(self.apply(provider)["moderation"], "low")

    def test_chat_and_gemini_only_get_size(self):
        for api_type in ("openai_chat", "gemini_official"):
            with self.subTest(api_type=api_type):
                provider = make_provider(
                    api_type=api_type,
                    default_params="--size 640x480, --quality high, --moderation low",
                )
                result = self.apply(provider)
                self.assertEqual(result.get("size"), "640x480")
                self.assertNotIn("quality", result)
                self.assertNotIn("moderation", result)

    def test_gif_request_ignores_params_string(self):
        provider = make_provider(default_params="--size 1024x1024, --quality high")
        result = self.apply(provider, output_format="gif", frame_count=6)
        self.assertEqual(result["size"], "auto")
        self.assertNotIn("quality", result)

    def test_params_string_beats_legacy_fields(self):
        provider = make_provider(default_params="--quality low", default_quality="high")
        self.assertEqual(self.apply(provider)["quality"], "low")

    def test_aspect_ratio_skips_default_size(self):
        """调用方给了比例就不要补默认尺寸，否则换算环节会把比例丢掉。"""
        provider = make_provider(default_params="--size 3840x2160, --quality max")
        result = self.apply(provider, aspect_ratio="9:16")
        self.assertNotIn("size", result)
        self.assertEqual(result["quality"], "max")
        final = convert_openai_image_size_kwargs(result, provider.id)
        self.assertEqual(final["size"], "576x1024")

    def test_explicit_size_still_beats_aspect_ratio(self):
        provider = make_provider(default_params="--size 3840x2160")
        result = self.apply(provider, aspect_ratio="9:16", size="1080x1920")
        self.assertEqual(result["size"], "1080x1920")
        final = convert_openai_image_size_kwargs(result, provider.id)
        self.assertEqual(final["size"], "1080x1920")

    def test_default_size_applies_without_ratio(self):
        provider = make_provider(default_params="--size 3840x2160")
        self.assertEqual(self.apply(provider)["size"], "3840x2160")

    def test_preview_reports_injected_params(self):
        provider = make_provider(default_params="--quality high, --background transparent")

        class _Config:
            chains = {"text2img": [provider.id]}

            @staticmethod
            def get_provider(provider_id):
                return provider

        manager = ChainManager(_Config(), None)
        self.assertEqual(
            manager.preview_provider_defaults("text2img", {}),
            {"quality": "high", "background": "transparent"},
        )
        self.assertEqual(
            manager.preview_provider_defaults("text2img", {"quality": "max"}),
            {"background": "transparent"},
        )


class LegacyFieldMigrationTest(unittest.TestCase):
    def build(self, **overrides):
        config = {"providers": [raw_provider(**overrides)]}
        providers = models_module._normalize_provider_configs(config, "providers", False)
        return providers[0], config

    def test_legacy_fields_fold_into_params_string(self):
        provider, _ = self.build(default_size="1024x1024", default_quality="high", default_output_format="png")
        self.assertEqual(provider.default_params, "--size 1024x1024, --quality high, --output_format png")

    def test_explicit_params_string_wins_over_legacy(self):
        provider, _ = self.build(default_params="--size 512x512", default_size="1024x1024")
        self.assertEqual(provider.default_params, "--size 512x512")

    def test_default_resolution_alias_is_migrated(self):
        provider, _ = self.build(default_resolution="1280x720")
        self.assertEqual(provider.default_params, "--size 1280x720")

    def test_empty_config_yields_empty_string(self):
        provider, _ = self.build()
        self.assertEqual(provider.default_params, "")

    def test_normalized_raw_is_written_back(self):
        _, config = self.build(default_size="1024x1024")
        self.assertEqual(config["providers"][0]["default_params"], "--size 1024x1024")
        self.assertNotIn("default_size", config["providers"][0])

    def test_clearing_default_params_does_not_refill_from_legacy_fields(self):
        provider, config = self.build(
            default_params="",
            default_size="3840x2160",
            default_quality="max",
            default_background="transparent",
            default_output_format="png",
        )
        self.assertEqual(provider.default_params, "")
        self.assertEqual(provider.default_size, "")
        self.assertEqual(provider.default_quality, "")
        self.assertEqual(provider.default_background, "")
        self.assertEqual(provider.default_output_format, "")
        self.assertEqual(config["providers"][0]["default_params"], "")
        for key in ("default_size", "default_quality", "default_background", "default_output_format"):
            self.assertNotIn(key, config["providers"][0])

    def test_updating_default_params_does_not_bleed_legacy_fields_into_request(self):
        provider, _ = self.build(
            default_params="--image_size 8k, --aspect_ratio 16:9",
            default_size="3840x2160",
            default_quality="max",
            default_background="transparent",
            default_output_format="png",
        )
        manager = ChainManager(None, None)
        applied = manager._apply_provider_defaults(provider, {})
        self.assertEqual(applied, {"image_size": "8k", "aspect_ratio": "16:9"})


class SchemaDefaultParamsTest(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    def test_image_template_exposes_params_field(self):
        items = self.schema["providers"]["templates"]["image_provider"]["items"]
        self.assertIn("default_params", items)
        self.assertEqual(items["default_params"]["type"], "text")
        self.assertEqual(items["default_params"]["default"], "")

    def test_image_template_drops_legacy_fields(self):
        items = self.schema["providers"]["templates"]["image_provider"]["items"]
        for field in LEGACY_FIELDS:
            with self.subTest(field=field):
                self.assertNotIn(field, items)

    def test_video_template_keeps_default_size(self):
        items = self.schema["video_providers"]["templates"]["video_provider"]["items"]
        self.assertIn("default_size", items)


if __name__ == "__main__":
    unittest.main()
