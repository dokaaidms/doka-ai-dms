import asyncio
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

from starlette.requests import Request

_WORKER_DIR = Path(__file__).resolve().parents[1] / "cloudflare_worker"
if str(_WORKER_DIR) not in sys.path:
    sys.path.insert(0, str(_WORKER_DIR))


def _install_worker_runtime_stubs() -> dict[str, object]:
    originals = {}
    js_mod = ModuleType("js")
    js_mod.Object = object
    js_mod.Uint8Array = bytes
    js_mod.crypto = SimpleNamespace()
    js_mod.fetch = lambda *_a, **_kw: None

    pyodide_mod = ModuleType("pyodide")
    pyodide_ffi_mod = ModuleType("pyodide.ffi")
    pyodide_ffi_mod.to_js = lambda v, **_kw: v

    workers_mod = ModuleType("workers")
    workers_mod.asgi = SimpleNamespace(
        app=lambda *a, **kw: None,
        entrypoint=lambda app_arg: app_arg,
    )
    workers_mod.env = SimpleNamespace()

    for name, mod in {
        "js": js_mod,
        "pyodide": pyodide_mod,
        "pyodide.ffi": pyodide_ffi_mod,
        "workers": workers_mod,
    }.items():
        originals[name] = sys.modules.get(name)
        sys.modules[name] = mod
    return originals


_STUBS = _install_worker_runtime_stubs()
try:
    from cloudflare_worker import main as worker_main
finally:
    for _k, _v in _STUBS.items():
        if _v is None:
            sys.modules.pop(_k, None)
        else:
            sys.modules[_k] = _v


class _FakeD1:
    def __init__(self):
        self.rows = []

    async def execute(self, sql: str, params=()):
        s = sql.strip().upper()
        if s.startswith("DELETE FROM DOKA_DOCUMENT_CHUNKS"):
            owner_id, doc_id = params
            self.rows = [r for r in self.rows if not (r["owner_id"] == owner_id and r["document_id"] == doc_id)]
        elif s.startswith("INSERT INTO DOKA_DOCUMENT_CHUNKS"):
            cid, doc_id, owner_id, filename, chunk_idx, content, updated_at = params
            self.rows.append({
                "id": cid,
                "document_id": doc_id,
                "owner_id": owner_id,
                "filename": filename,
                "chunk_index": chunk_idx,
                "content": content,
                "updated_at": updated_at,
            })

    async def all(self, sql: str, params=()):
        owner_id = params[0]
        matches = [r for r in self.rows if r["owner_id"] == owner_id]
        terms = [p.strip("%").lower() for p in params[1:] if isinstance(p, str) and p.startswith("%")]
        if terms:
            matches = [
                r for r in matches
                if any(t in r["content"].lower() or t in r["filename"].lower() for t in terms)
            ]
        return matches


def _fake_request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/api/docs/chat", "headers": [], "app": SimpleNamespace()})


def test_doka_worker_document_chunk_indexing_chat_and_search(monkeypatch):
    fake_d1 = _FakeD1()
    req = _fake_request()
    captured_prompt = {}
    stored_docs = [
        {
            "id": "doc-42",
            "filename": "yangon_lease.pdf",
            "content_type": "application/pdf",
            "size_bytes": 2048,
            "folder_path": "/contracts",
            "status": "active",
            "metadata": {"category": "Legal"},
        }
    ]

    monkeypatch.setattr(worker_main.D1Database, "from_request", lambda _req: fake_d1)
    monkeypatch.setattr(worker_main, "_base", lambda _req: "https://example.supabase.co")
    monkeypatch.setattr(worker_main, "_env", lambda _req, k, d="": d)

    async def fake_fetch(_req, url, method="GET", headers=None, body=None):
        if "doka_documents" in url and method == "GET":
            return 200, stored_docs
        if "doka_documents" in url and method == "PATCH":
            return 200, stored_docs
        return 200, []

    async def fake_audit(*_args, **_kwargs):
        return None

    async def fake_ai(_env_fn, *, system_prompt, user_prompt, max_tokens=900, temperature=0.2):
        captured_prompt["system"] = system_prompt
        captured_prompt["user"] = user_prompt
        return "The penalty clause is 500,000 MMK [yangon_lease.pdf].", "gemini"

    monkeypatch.setattr(worker_main, "_fetch", fake_fetch)
    monkeypatch.setattr(worker_main, "_audit", fake_audit)
    monkeypatch.setattr(worker_main, "call_free_ai_text", fake_ai)
    monkeypatch.setattr(worker_main, "_load_doka_brain_prefix", lambda *_a, **_kw: asyncio.sleep(0, result=""))

    idx_res = asyncio.run(
        worker_main.index_document_text(
            req,
            "doc-42",
            worker_main.DocumentTextIndexRequest(
                text=("Clause 12: Late rent penalty is 500,000 MMK payable within 7 business days. " * 15),
                summary="Yangon warehouse lease penalty terms",
            ),
            user_id="user-1",
        )
    )
    assert idx_res["indexed_chunks"] >= 1

    chat_res = asyncio.run(
        worker_main.docs_chat(
            req,
            worker_main.DocChatRequest(question="What is the late rent penalty clause?"),
            user_id="user-1",
        )
    )
    assert chat_res["chunks_matched"] >= 1
    assert "500,000 MMK" in captured_prompt["user"]
    assert "500,000 MMK" in chat_res["sources"][0]["matched_excerpt"]

    search_res = asyncio.run(
        worker_main.semantic_search_compat(
            req,
            q="late rent penalty 500,000",
            user_id="user-1",
        )
    )
    assert search_res["total"] >= 1
    assert search_res["results"][0]["id"] == "doc-42"
    assert "500,000 MMK" in search_res["results"][0]["snippet"]

    search_res = asyncio.run(worker_main.semantic_search_compat(req, q="penalty clause 500,000", user_id="user-1"))
    assert search_res["indexed_chunk_hits"] >= 1
    assert search_res["results"][0]["id"] == "doc-42"
    assert "500,000 MMK" in search_res["results"][0]["snippet"]
