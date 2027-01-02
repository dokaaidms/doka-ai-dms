"""Unit tests for the Cloudflare Worker free-tier AI helper and new edge routes."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from urllib.parse import urlparse

WORKER_DIR = Path(__file__).resolve().parents[1] / "backend" / "cloudflare_worker"
if str(WORKER_DIR) not in sys.path:
    sys.path.insert(0, str(WORKER_DIR))

import free_ai  # noqa: E402


WORKER_SOURCE = (WORKER_DIR / "main.py").read_text(encoding="utf-8")


def test_worker_exposes_authenticated_free_ai_and_collab_routes():
    for marker in (
        '@app.get("/api/ai/usage")',
        '@app.get("/api/docs/chat/status")',
        '@app.post("/api/docs/chat")',
        '@app.post("/api/documents/{document_id}/extract-receipt")',
        '@app.post("/api/tags/auto-tag/{document_id}")',
        '@app.post("/api/tags/batch-tag")',
        '@app.get("/api/audit-trail")',
        '@app.get("/api/audit/logs")',
        '@app.get("/api/admin/stats")',
        '@app.get("/api/search/semantic")',
        '@app.get("/api/documents/{document_id}/comments")',
        '@app.post("/api/documents/{document_id}/comments"',
        '@app.post("/api/documents/share")',
        '@app.get("/api/integrations/google-drive/status")',
        '@app.get("/api/integrations/google-drive/authorize")',
        '@app.get("/api/integrations/google-drive/callback"',
        '@app.get("/api/brain-soul/context")',
        '@app.post("/api/brain-soul/context"',
        "def _is_doka_teach_command(",
        "async def _load_doka_brain_prefix(",
    ):
        assert marker in WORKER_SOURCE


def test_extract_json_object_handles_fences_and_prose():
    fenced = 'Sure!\n```json\n{"vendor": "City Mart", "total_amount": 12500}\n```'
    parsed = free_ai.extract_json_object(fenced)
    assert parsed == {"vendor": "City Mart", "total_amount": 12500}
    assert free_ai.extract_json_object("no json here") is None


def test_call_free_ai_text_prefers_gemini_then_falls_back_to_openrouter():
    env_map = {
        "GEMINI_API_KEY": "test-gem-key",
        "OPENROUTER_API_KEY": "test-or-key",
        "OPENROUTER_MODELS": "nvidia/nemotron-3-ultra-550b-a55b:free",
    }
    seen_urls: list[str] = []

    class FakeResp:
        def __init__(self, status: int, body: dict):
            self.status = status
            self._body = json.dumps(body)

        async def text(self):
            return self._body

    async def fake_fetcher(url: str, _opts):
        seen_urls.append(url)
        host = urlparse(url).hostname
        if host == "generativelanguage.googleapis.com":
            return FakeResp(429, {"error": {"message": "rate limit"}})
        return FakeResp(
            200,
            {"choices": [{"message": {"content": "Verified answer from OpenRouter free."}}]},
        )

    text, provider = asyncio.run(
        free_ai.call_free_ai_text(
            lambda k, d="": env_map.get(k, d),
            system_prompt="Return concise text.",
            user_prompt="Summarize document.",
            fetcher=fake_fetcher,
        )
    )
    assert provider.startswith("openrouter:")
    assert text == "Verified answer from OpenRouter free."
    seen_hosts = {urlparse(u).hostname for u in seen_urls}
    assert "generativelanguage.googleapis.com" in seen_hosts
    assert "openrouter.ai" in seen_hosts


def test_worker_ai_usage_never_exposes_secret_values():
    env_map = {
        "GEMINI_API_KEY": "AIza-SUPER-SECRET-SHOULD-NOT-LEAK",
        "CLOUDFLARE_ACCOUNT_ID": "acct-123",
        "CLOUDFLARE_AI_API_TOKEN": "cf-secret-token-should-not-leak",
    }
    summary = free_ai.get_worker_ai_usage(lambda k, d="": env_map.get(k, d))
    raw = json.dumps(summary)
    assert "AIza-SUPER-SECRET" not in raw
    assert "cf-secret-token" not in raw
    assert summary["active_chain"] == ["gemini", "cloudflare"]
