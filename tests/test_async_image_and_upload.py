"""Tests for async image task polling, no-failover protection, and reference URL upload (ToAPIs)."""

import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_custom_endpoint as fixtures


ProviderConfig = fixtures.ProviderConfig
PluginConfig = fixtures.PluginConfig
ChainManager = fixtures.ChainManager
OpenAIProvider = fixtures.OpenAIProvider
CustomEndpointProvider = fixtures.CustomEndpointProvider
base_module = fixtures.base_module
AsyncTaskAcceptedError = base_module.AsyncTaskAcceptedError

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"png-body" * 16
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"jpg-body" * 16
PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")


class FakeResponse:
    def __init__(self, status=200, payload=None, text=None, headers=None):
        self.status = status
        self._payload = payload
        self._text = text
        self.headers = headers or {}
        self.charset = "utf-8"

    async def text(self):
        if self._text is not None:
            return self._text
        return json.dumps(self._payload, ensure_ascii=False)

    async def read(self):
        return (await self.text()).encode("utf-8")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class ScriptedSession:
    """Records POST/GET calls and returns scripted responses."""

    def __init__(self, post_responses=None, get_responses=None):
        self.post_responses = list(post_responses or [])
        self.get_responses = list(get_responses or [])
        self.post_calls = []
        self.get_calls = []

    def post(self, url, json=None, data=None, headers=None, timeout=None):
        self.post_calls.append(
            {"url": url, "json": json, "data": data, "headers": dict(headers or {}), "timeout": timeout}
        )
        if not self.post_responses:
            raise AssertionError(f"Unexpected POST to {url}")
        resp = self.post_responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def get(self, url, headers=None, timeout=None, allow_redirects=True):
        self.get_calls.append({"url": url, "headers": dict(headers or {}), "timeout": timeout})
        if not self.get_responses:
            raise AssertionError(f"Unexpected GET to {url}")
        resp = self.get_responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


def make_provider(api_type="openai_image", **overrides):
    kwargs = {
        "id": "toapis_node",
        "api_type": api_type,
        "base_url": "https://api.toapis.com/v1" if api_type == "openai_image" else "https://api.toapis.com/v1/images/generations",
        "api_keys": ["sk-toapis-key"],
        "model": "gpt-image-2.6-sunburst",
        "timeout": 60.0,
        "async_image_task": True,
        "reference_image_mode": "url_upload",
    }
    kwargs.update(overrides)
    return ProviderConfig(**kwargs)


class AsyncImageAndUploadTest(unittest.TestCase):
    def setUp(self):
        base_module._UPLOAD_URL_CACHE.clear()
        self._orig_interval = base_module.BaseProvider.ASYNC_POLL_INTERVAL_SECONDS
        base_module.BaseProvider.ASYNC_POLL_INTERVAL_SECONDS = 0.005

    def tearDown(self):
        base_module.BaseProvider.ASYNC_POLL_INTERVAL_SECONDS = self._orig_interval
        base_module._UPLOAD_URL_CACHE.clear()

    def test_toapis_async_polling_happy_path_with_429_and_echoed_image_urls(self):
        session = ScriptedSession(
            post_responses=[
                FakeResponse(
                    200,
                    {
                        "id": "tsk_img_001",
                        "status": "pending",
                        "image_urls": ["https://cdn.example/input_ref.png"],
                    },
                )
            ],
            get_responses=[
                FakeResponse(
                    200,
                    {
                        "id": "tsk_img_001",
                        "status": "queued",
                        "image_urls": ["https://cdn.example/input_ref.png"],
                    },
                ),
                FakeResponse(429, {"error": {"message": "rate limited"}}),
                FakeResponse(
                    200,
                    {
                        "id": "tsk_img_001",
                        "status": "in_progress",
                        "image_urls": ["https://cdn.example/input_ref.png"],
                    },
                ),
                FakeResponse(200, {"id": "tsk_img_001", "status": "unknown_intermediate"}),
                FakeResponse(
                    200,
                    {
                        "id": "tsk_img_001",
                        "status": "completed",
                        "image_urls": ["https://cdn.example/input_ref.png"],
                        "result": {"data": [{"url": "https://storage.toapis.com/out/final.png"}]},
                    },
                ),
            ],
        )
        provider = OpenAIProvider(make_provider(), session)
        url = asyncio.run(provider.generate_image("a cozy cafe"))
        self.assertEqual(url, "https://storage.toapis.com/out/final.png")
        self.assertEqual(len(session.post_calls), 1)
        self.assertEqual(len(session.get_calls), 5)
        self.assertEqual(session.get_calls[0]["url"], "https://api.toapis.com/v1/images/generations/tsk_img_001")

    def test_async_failed_status_stops_immediately(self):
        session = ScriptedSession(
            post_responses=[FakeResponse(200, {"id": "tsk_img_fail", "status": "queued"})],
            get_responses=[
                FakeResponse(200, {"id": "tsk_img_fail", "status": "failed", "error": {"message": "safety block"}})
            ],
        )
        provider = OpenAIProvider(make_provider(), session)
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(provider.generate_image("blocked"))
        self.assertIn("safety block", str(ctx.exception))
        self.assertEqual(len(session.post_calls), 1)
        self.assertEqual(len(session.get_calls), 1)

    def test_async_timeout_raises_accepted_error_and_blocks_chain_failover(self):
        session = ScriptedSession(
            post_responses=[FakeResponse(200, {"id": "tsk_img_slow", "status": "in_progress"})],
            get_responses=[FakeResponse(200, {"id": "tsk_img_slow", "status": "in_progress"}) for _ in range(50)],
        )
        primary = make_provider(id="primary_toapis", async_poll_timeout=0.05)
        backup = make_provider(id="backup_node", base_url="https://backup.example/v1", async_image_task=False)

        plugin_cfg = type("Cfg", (), {})()
        plugin_cfg.chains = {"draw": ["primary_toapis", "backup_node"]}
        plugin_cfg.get_provider = lambda pid: {"primary_toapis": primary, "backup_node": backup}.get(pid)

        chain = ChainManager(plugin_cfg, session)
        with self.assertRaises(AsyncTaskAcceptedError) as ctx:
            asyncio.run(chain.run_chain_with_metadata("draw", "sunset"))
        self.assertEqual(ctx.exception.task_id, "tsk_img_slow")
        # Must NOT have posted to backup_node!
        self.assertEqual(len(session.post_calls), 1)
        self.assertIn("api.toapis.com", session.post_calls[0]["url"])

    def test_submit_failure_still_allows_chain_failover(self):
        session = ScriptedSession(
            post_responses=[
                FakeResponse(500, {"error": {"message": "upstream down"}}),
                FakeResponse(200, {"data": [{"url": "https://backup.example/ok.png"}]}),
            ]
        )
        primary = make_provider(id="primary_toapis")
        backup = make_provider(
            id="backup_node",
            base_url="https://backup.example/v1",
            async_image_task=False,
            reference_image_mode="auto",
        )
        plugin_cfg = type("Cfg", (), {})()
        plugin_cfg.chains = {"draw": ["primary_toapis", "backup_node"]}
        plugin_cfg.get_provider = lambda pid: {"primary_toapis": primary, "backup_node": backup}.get(pid)

        chain = ChainManager(plugin_cfg, session)
        res = asyncio.run(chain.run_chain_with_metadata("draw", "sunset"))
        self.assertEqual(res.image_url, "https://backup.example/ok.png")
        self.assertEqual(res.provider_id, "backup_node")
        self.assertEqual(len(session.post_calls), 2)

    def test_url_upload_mode_handles_local_data_and_public_urls_with_cache(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            local_jpg = Path(tmpdir) / "ref.jpg"
            local_jpg.write_bytes(JPEG_BYTES)

            session = ScriptedSession(
                post_responses=[
                    FakeResponse(200, {"data": {"url": "https://storage.toapis.com/u/local.jpg"}}),
                    FakeResponse(200, {"data": {"url": "https://storage.toapis.com/u/data.png"}}),
                    FakeResponse(200, {"id": "tsk_img_u1", "status": "queued"}),
                    # Second call reuses upload cache for local_jpg and PNG_DATA_URL!
                    FakeResponse(200, {"id": "tsk_img_u2", "status": "queued"}),
                ],
                get_responses=[
                    FakeResponse(200, {"status": "completed", "result": {"data": [{"url": "https://storage.toapis.com/out/1.png"}]}}),
                    FakeResponse(200, {"status": "completed", "result": {"data": [{"url": "https://storage.toapis.com/out/2.png"}]}}),
                ],
            )
            provider = OpenAIProvider(make_provider(max_reference_images=5), session)
            public_ref = "https://public.example/already_hosted.png"

            with patch.object(base_module.BaseProvider, "_is_public_http_url", side_effect=lambda u: u == public_ref):
                with patch.object(base_module.logger, "warning") as mock_warn:
                    out1 = asyncio.run(
                        provider.generate_image(
                            "portrait",
                            user_refs=[str(local_jpg), PNG_DATA_URL, public_ref],
                        )
                    )
                    out2 = asyncio.run(
                        provider.generate_image(
                            "portrait again",
                            user_refs=[str(local_jpg), PNG_DATA_URL, public_ref],
                        )
                    )

            self.assertEqual(out1, "https://storage.toapis.com/out/1.png")
            self.assertEqual(out2, "https://storage.toapis.com/out/2.png")
            # 2 uploads on first call + 1 submit + 0 uploads on second call + 1 submit = 4 POSTs
            self.assertEqual(len(session.post_calls), 4)
            self.assertEqual(session.post_calls[0]["url"], "https://api.toapis.com/v1/uploads/images")
            self.assertEqual(session.post_calls[1]["url"], "https://api.toapis.com/v1/uploads/images")
            submit_payload = session.post_calls[2]["json"]
            self.assertEqual(
                submit_payload["image_urls"],
                [
                    "https://storage.toapis.com/u/local.jpg",
                    "https://storage.toapis.com/u/data.png",
                    public_ref,
                ],
            )
            self.assertNotIn("user_refs", submit_payload)
            # No warning about user_refs
            for call in mock_warn.call_args_list:
                self.assertNotIn("user_refs", str(call))

    def test_max_reference_images_enforced_per_node(self):
        session = ScriptedSession()
        provider = OpenAIProvider(make_provider(max_reference_images=1), session)
        with self.assertRaises(ValueError) as ctx:
            asyncio.run(provider.generate_image("edit", user_refs=[PNG_DATA_URL, PNG_DATA_URL + " "]))
        self.assertIn("1", str(ctx.exception))

    def test_custom_endpoint_fallback_to_api_tasks_and_json_coercion(self):
        session = ScriptedSession(
            post_responses=[
                FakeResponse(200, {"code": 200, "data": [{"status": "submitted", "task_id": "task_99"}]})
            ],
            get_responses=[
                FakeResponse(404, {"error": "not found"}),
                FakeResponse(404, {"error": "not found"}),
                FakeResponse(200, {"status": "completed", "data": [{"url": "https://relay.example/img.png"}]}),
            ],
        )
        cfg = make_provider(
            api_type="custom_endpoint",
            base_url="https://relay.example/v1/images/generations",
            async_image_task=False,
            reference_image_mode="auto",
        )
        provider = CustomEndpointProvider(cfg, session)
        out = asyncio.run(provider.generate_image("test", watermark="false", steps="20"))
        self.assertEqual(out, "https://relay.example/img.png")
        self.assertIs(session.post_calls[0]["json"]["watermark"], False)
        self.assertEqual(session.post_calls[0]["json"]["steps"], 20)
        self.assertEqual(session.get_calls[0]["url"], "https://relay.example/v1/images/generations/task_99")
        self.assertEqual(session.get_calls[1]["url"], "https://relay.example/v1/tasks/task_99")
        self.assertEqual(session.get_calls[2]["url"], "https://relay.example/api/tasks/task_99")

    def test_polling_4xx_raises_accepted_error_and_blocks_chain_failover(self):
        for status_code in (401, 403, 404):
            with self.subTest(status_code=status_code):
                session = ScriptedSession(
                    post_responses=[FakeResponse(200, {"id": "tsk_img_4xx", "status": "queued"})],
                    get_responses=[
                        FakeResponse(status_code, {"error": {"message": f"http {status_code}"}})
                        for _ in range(5)
                    ],
                )
                primary = make_provider(id="primary_toapis")
                backup = make_provider(
                    id="backup_node",
                    base_url="https://backup.example/v1",
                    async_image_task=False,
                    reference_image_mode="auto",
                )
                plugin_cfg = type("Cfg", (), {})()
                plugin_cfg.chains = {"draw": ["primary_toapis", "backup_node"]}
                plugin_cfg.get_provider = lambda pid: {"primary_toapis": primary, "backup_node": backup}.get(pid)

                chain = ChainManager(plugin_cfg, session)
                with self.assertRaises(AsyncTaskAcceptedError) as ctx:
                    asyncio.run(chain.run_chain_with_metadata("draw", "sunset"))
                self.assertEqual(ctx.exception.task_id, "tsk_img_4xx")
                # Must NOT failover to backup_node!
                self.assertEqual(len(session.post_calls), 1)
                self.assertIn("api.toapis.com", session.post_calls[0]["url"])

    def test_fallback_preserves_proxy_prefix_and_v1(self):
        session = ScriptedSession(
            post_responses=[FakeResponse(200, {"id": "tsk_img_v1", "status": "pending"})],
            get_responses=[
                FakeResponse(404, {"error": "not found"}),
                FakeResponse(200, {"status": "completed", "result": {"data": [{"url": "https://relay.example/out.png"}]}}),
            ],
        )
        cfg = make_provider(
            base_url="https://relay.example/proxy/v1",
            async_image_task=True,
        )
        provider = OpenAIProvider(cfg, session)
        out = asyncio.run(provider.generate_image("proxy test"))
        self.assertEqual(out, "https://relay.example/out.png")
        self.assertEqual(session.get_calls[0]["url"], "https://relay.example/proxy/v1/images/generations/tsk_img_v1")
        self.assertEqual(session.get_calls[1]["url"], "https://relay.example/proxy/v1/tasks/tsk_img_v1")

    def test_explicit_async_poll_path_used_directly_without_guessing(self):
        session = ScriptedSession(
            post_responses=[FakeResponse(200, {"id": "tsk_custom_1", "status": "queued"})],
            get_responses=[
                FakeResponse(200, {"status": "completed", "result": {"data": [{"url": "https://relay.example/direct.png"}]}})
            ],
        )
        cfg = make_provider(
            base_url="https://relay.example/v1",
            async_image_task=True,
            async_poll_path="/v2/jobs/{task_id}/status",
        )
        provider = OpenAIProvider(cfg, session)
        out = asyncio.run(provider.generate_image("explicit path"))
        self.assertEqual(out, "https://relay.example/direct.png")
        self.assertEqual(len(session.get_calls), 1)
        self.assertEqual(session.get_calls[0]["url"], "https://relay.example/v2/jobs/tsk_custom_1/status")

    def test_polling_survives_more_than_five_429_with_retry_after_and_backoff(self):
        session = ScriptedSession(
            post_responses=[FakeResponse(200, {"id": "tsk_img_rl", "status": "queued"})],
            get_responses=[
                FakeResponse(429, {"error": "rate limit"}, headers={"Retry-After": "0.01"}),
                FakeResponse(429, {"error": "rate limit"}),
                FakeResponse(429, {"error": "rate limit"}),
                FakeResponse(429, {"error": "rate limit"}),
                FakeResponse(429, {"error": "rate limit"}),
                FakeResponse(429, {"error": "rate limit"}),
                FakeResponse(429, {"error": "rate limit"}),
                FakeResponse(200, {"status": "completed", "result": {"data": [{"url": "https://relay.example/after_429.png"}]}}),
            ],
        )
        provider = OpenAIProvider(make_provider(), session)
        out = asyncio.run(provider.generate_image("rate limited"))
        self.assertEqual(out, "https://relay.example/after_429.png")
        self.assertEqual(len(session.post_calls), 1)
        self.assertEqual(len(session.get_calls), 8)

    def test_async_submit_timeout_uses_full_node_timeout_and_blocks_chain_failover(self):
        # 1) Async node uses full node timeout (not capped at 30s) and blocks failover on submit timeout
        session = ScriptedSession(
            post_responses=[asyncio.TimeoutError("read timed out")],
        )
        primary = make_provider(id="primary_async", timeout=120.0, async_image_task=True)
        backup = make_provider(id="backup_sync", base_url="https://backup.example/v1", async_image_task=False, reference_image_mode="auto")
        plugin_cfg = type("Cfg", (), {})()
        plugin_cfg.chains = {"draw": ["primary_async", "backup_sync"]}
        plugin_cfg.get_provider = lambda pid: {"primary_async": primary, "backup_sync": backup}.get(pid)

        chain = ChainManager(plugin_cfg, session)
        with self.assertRaises(AsyncTaskAcceptedError):
            asyncio.run(chain.run_chain_with_metadata("draw", "slow submit"))
        self.assertEqual(len(session.post_calls), 1)
        self.assertEqual(session.post_calls[0]["timeout"].total, 120.0)

        # 2) Sync node still fails over on submit timeout
        sync_session = ScriptedSession(
            post_responses=[
                asyncio.TimeoutError("read timed out"),
                FakeResponse(200, {"data": [{"url": "https://backup.example/sync_ok.png"}]}),
            ]
        )
        sync_primary = make_provider(id="primary_sync", timeout=90.0, async_image_task=False, reference_image_mode="auto")
        sync_cfg = type("Cfg", (), {})()
        sync_cfg.chains = {"draw": ["primary_sync", "backup_sync"]}
        sync_cfg.get_provider = lambda pid: {"primary_sync": sync_primary, "backup_sync": backup}.get(pid)
        sync_chain = ChainManager(sync_cfg, sync_session)
        res = asyncio.run(sync_chain.run_chain_with_metadata("draw", "sync timeout"))
        self.assertEqual(res.image_url, "https://backup.example/sync_ok.png")
        self.assertEqual(len(sync_session.post_calls), 2)

    def test_models_parses_nested_advanced_options_and_flat_fallback(self):
        nested = fixtures.models_module._build_provider_config(
            {
                "id": "n1",
                "api_type": "openai_image",
                "base_url": "https://api.example/v1",
                "model": "img-1",
                "advanced_options": {
                    "async_image_task": True,
                    "async_poll_timeout": 180,
                    "reference_image_mode": "url_upload",
                    "max_reference_images": 5,
                },
            },
            is_video=False,
        )
        self.assertTrue(nested.async_image_task)
        self.assertEqual(nested.async_poll_timeout, 180.0)
        self.assertEqual(nested.reference_image_mode, "url_upload")
        self.assertEqual(nested.max_reference_images, 5)

        flat = fixtures.models_module._build_provider_config(
            {
                "id": "n2",
                "api_type": "openai_image",
                "base_url": "https://api.example/v1",
                "model": "img-1",
                "async_image_task": True,
                "reference_image_mode": "multipart",
            },
            is_video=False,
        )
        self.assertTrue(flat.async_image_task)
        self.assertEqual(flat.reference_image_mode, "multipart")


if __name__ == "__main__":
    unittest.main()
