"""Doka Cloud API entrypoint for Cloudflare Python Workers.

This Worker intentionally keeps cloud operations stateless. User identity is
verified by Supabase Auth; document metadata and objects remain in Supabase.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import quote, urlencode
from uuid import uuid4

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from js import Object, Uint8Array, crypto, fetch as js_fetch
from pyodide.ffi import to_js
from workers import asgi, env as worker_env

from storage_contracts_compat import StorageArtifactType, UploadMetadata, owner_object_key
from storage_runtime import build_google_drive_provider, build_storage_router, sign_session, verify_session
from storage_b2 import B2PartReceipt, MultipartUpload
from b2_quota import evaluate_b2_quota
from storage_contracts_compat import SignedUpload, StorageObjectRef
from stream_hash import hash_response_stream
from d1 import D1Database, D1DatabaseError
from free_ai import call_free_ai_text, extract_json_object, get_worker_ai_usage


bearer = HTTPBearer(auto_error=False)
app = FastAPI(title="Doka Cloud API", version="1.0.0", docs_url=None, redoc_url=None, openapi_url=None)
logger = logging.getLogger("doka.telegram")

CSP_POLICY = ("default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
              "form-action 'self'; script-src 'self'; style-src 'self'; "
              "img-src 'self' data: blob: https:; font-src 'self' data:; "
              "connect-src 'self' https: wss:; worker-src 'self' blob:; "
              "manifest-src 'self'; upgrade-insecure-requests; report-uri /api/security/csp-report")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
    # Keep CSP report-only until owner approval and SPA compatibility testing.
    response.headers["Content-Security-Policy-Report-Only"] = CSP_POLICY
    return response


@app.post("/api/security/csp-report")
async def csp_violation_report(request: Request):
    raw = await request.body()
    if len(raw) > 16 * 1024:
        raise HTTPException(status_code=413, detail="CSP report is too large.")
    if not raw:
        return {"accepted": True}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid CSP report.") from exc
    if not isinstance(payload, (dict, list)):
        raise HTTPException(status_code=400, detail="Invalid CSP report.")
    logger.info("csp_violation_report_received", extra={"report_type": type(payload).__name__})
    return {"accepted": True}

# This deployment is intentionally pinned to the single authorized Telegram forum topic.
TELEGRAM_ALLOWED_CHAT_ID = "-1003992125718"
TELEGRAM_ALLOWED_TOPIC_ID = 8


def _telegram_sender_allowed(request, sender_id) -> bool:
    """Fail closed unless the sender is present in the encrypted Worker allowlist."""
    if sender_id is None or isinstance(sender_id, bool):
        return False
    raw_allowlist = _env(request, "TELEGRAM_ALLOWED_USER_IDS").strip()
    allowed = {
        item.strip()
        for item in raw_allowlist.split(",")
        if item.strip().isdigit()
    }
    value = str(sender_id).strip()
    return bool(allowed) and value.isdigit() and value in allowed


def _env(request, name: str, default: str = "") -> str:
    bindings = request.scope.get("env")
    if bindings is not None:
        try:
            value = getattr(bindings, name)
        except Exception:
            try:
                value = bindings[name]
            except Exception:
                value = None
        if value is not None:
            return str(value)
    # Cloudflare Python Workers expose bindings through the imported global env
    # object as well as the ASGI scope. Keep both paths for runtime compatibility.
    if worker_env is not None:
        try:
            value = getattr(worker_env, name)
        except Exception:
            try:
                value = worker_env[name]
            except Exception:
                value = None
        if value is not None:
            return str(value)
    return os.getenv(name, default)


def _telegram_enabled(request: Request) -> bool:
    return _env(request, "TELEGRAM_ENABLED", "false").strip().lower() == "true"


def _telegram_context_allowed(request: Request, chat_id, topic_id) -> bool:
    """Accept only the configured Telegram supergroup forum topic.

    Production rollout is gated on bot token and webhook secret bindings.
    """
    if not _telegram_enabled(request):
        return False
    # Fail closed to the one explicitly authorized group/topic.
    if topic_id is None:
        return False
    try:
        return str(chat_id) == TELEGRAM_ALLOWED_CHAT_ID and int(topic_id) == TELEGRAM_ALLOWED_TOPIC_ID
    except (TypeError, ValueError):
        return False


async def _telegram_response_payload(response) -> dict:
    """Parse Telegram JSON through response.text() for Pyodide/JS interop safety."""
    try:
        raw = str(await response.text())
        payload = json.loads(raw) if raw else {}
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


async def _telegram_bot_identity(request: Request) -> dict:
    """Verify the existing bot token without exposing it or logging Telegram URLs."""
    token = _env(request, "TELEGRAM_BOT_TOKEN").strip()
    if not token:
        return {"verified": False, "http_status": None, "username": None, "error": "token_missing"}
    try:
        response = await js_fetch(
            f"https://api.telegram.org/bot{token}/getMe",
            to_js({"method": "GET"}, dict_converter=Object.fromEntries),
        )
        status = int(response.status)
        payload = await _telegram_response_payload(response)
        result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        verified = status == 200 and payload.get("ok") is True and bool(result.get("username"))
        return {
            "verified": verified,
            "http_status": status,
            "username": result.get("username") if verified else None,
            "error": None if verified else "telegram_api_rejected_token",
        }
    except Exception:
        logger.warning("Telegram getMe diagnostic request failed.")
        return {"verified": False, "http_status": None, "username": None, "error": "request_failed"}


async def _send_telegram_message(request: Request, text: str, reply_markup: dict | None = None) -> bool:
    """Send a message only to the configured group/topic; never trust caller routing."""
    if not _telegram_enabled(request):
        return False
    token = _env(request, "TELEGRAM_BOT_TOKEN").strip()
    if not token:
        logger.info("Telegram notification skipped: bot token configuration is missing.")
        return False

    payload = {
        "chat_id": TELEGRAM_ALLOWED_CHAT_ID,
        "message_thread_id": TELEGRAM_ALLOWED_TOPIC_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    options = {
        "method": "POST",
        "headers": to_js({"Content-Type": "application/json"}, dict_converter=Object.fromEntries),
        "body": json.dumps(payload),
    }
    try:
        response = await js_fetch(
            f"https://api.telegram.org/bot{token}/sendMessage",
            to_js(options, dict_converter=Object.fromEntries),
        )
        if int(response.status) != 200:
            logger.warning("Telegram sendMessage failed with HTTP status %s.", int(response.status))
            return False
        return True
    except Exception:  # noqa: BLE001 - Telegram delivery must not fail a document operation
        logger.warning("Telegram message delivery failed.")
        return False


def _binding(request: Request, name: str):
    """Read a Cloudflare binding without coercing it to text."""
    bindings = request.scope.get("env")
    if bindings is not None:
        try:
            value = getattr(bindings, name)
        except Exception:
            try:
                value = bindings[name]
            except Exception:
                value = None
        if value is not None:
            return value
    if worker_env is not None:
        try:
            value = getattr(worker_env, name)
        except Exception:
            try:
                value = worker_env[name]
            except Exception:
                value = None
        if value is not None:
            return value
    return None

def _js_bytes(data: bytes):
    result = Uint8Array.new(len(data))
    for index, value in enumerate(data):
        result[index] = value
    return result


async def _fetch(
    request,
    url: str,
    *,
    method: str = "GET",
    headers: dict | None = None,
    body=None,
    return_headers: bool = False,
    return_sha256: bool = False,
    max_bytes: int = 50 * 1024 * 1024,
    part_size_bytes: int | None = None,
):
    options = {"method": method, "headers": to_js(headers or {}, dict_converter=Object.fromEntries)}
    if body is not None:
        options["body"] = body
    response = await js_fetch(url, to_js(options, dict_converter=Object.fromEntries))
    if return_sha256:
        # Hash the provider response incrementally so large exports do not need
        # to fit in Worker memory as a single ArrayBuffer. Enforce the configured
        # limit even when the provider omits Content-Length.
        content_length = response.headers.get("content-length")
        if content_length is not None and int(content_length) > max_bytes:
            raise ValueError("Binary response exceeds the configured verification limit")
        reader = response.body.getReader()
        return int(response.status), await hash_response_stream(reader, max_bytes, part_size_bytes)
    if return_headers:
        header_names = ("content-length", "content-type", "etag", "x-amz-meta-sha256", "location")
        result_headers = {}
        for name in header_names:
            value = response.headers.get(name)
            if value is not None:
                result_headers[name] = str(value)
        return int(response.status), result_headers
    raw = str(await response.text())
    try:
        payload = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        payload = raw
    return int(response.status), payload


def _supabase_headers(request, token: str, content_type: str | None = None) -> dict[str, str]:
    headers = {
        "apikey": _env(request, "SUPABASE_PUBLISHABLE_KEY"),
        "Authorization": f"Bearer {token}",
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


async def require_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> str:
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    base = _env(request, "SUPABASE_URL").rstrip("/")
    key = _env(request, "SUPABASE_PUBLISHABLE_KEY")
    if not base or not key:
        raise HTTPException(status_code=503, detail="Supabase Auth is not configured.")
    status, user = await _fetch(
        request,
        f"{base}/auth/v1/user",
        headers={"apikey": key, "Authorization": f"Bearer {credentials.credentials}"},
    )
    if status != 200 or not isinstance(user, dict) or not user.get("id"):
        raise HTTPException(status_code=401, detail="Invalid or expired Supabase session.")
    allowed_email = _env(request, "DOKA_SINGLE_USER_EMAIL").strip().casefold()
    if allowed_email:
        user_email = str(user.get("email") or "").strip().casefold()
        if not user_email or user_email != allowed_email:
            raise HTTPException(status_code=403, detail="This Doka instance is restricted to its configured single user.")
    limiter = _binding(request, "DOKA_RATE_LIMITER")
    if limiter is not None:
        try:
            decision = await limiter.limit({"key": str(user["id"])})
            allowed = bool(
                getattr(
                    decision,
                    "success",
                    decision.get("success") if isinstance(decision, dict) else False,
                )
            )
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Rate limiting is temporarily unavailable.") from exc
        if not allowed:
            raise HTTPException(status_code=429, detail="Rate limit exceeded. Please try again shortly.")

    return str(user["id"])


def _base(request) -> str:
    value = _env(request, "SUPABASE_URL").rstrip("/")
    if not value:
        raise HTTPException(status_code=503, detail="Supabase URL is not configured.")
    return value


def _bucket(request) -> str:
    return _env(request, "SUPABASE_STORAGE_BUCKET", "doka-documents")


def _object_key(user_id: str, digest: str, filename: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", filename.replace("\\", "/").rsplit("/", 1)[-1]).strip("._") or "document"
    return f"users/{user_id}/documents/{digest}/{safe}"


class DocumentUpdate(BaseModel):
    status: str | None = Field(default=None, pattern="^(active|review|quarantined|archived)$")
    metadata: dict | None = None
    filename: str | None = Field(default=None, min_length=1, max_length=255)
    folder_path: str | None = Field(default=None, max_length=512)


class BulkDocumentAction(BaseModel):
    document_ids: list[str] = Field(min_length=1, max_length=100)
    action: Literal["status", "trash"]
    status: Literal["active", "review", "quarantined", "archived"] | None = None


@app.get("/health")
async def health():
    return {"status": "healthy", "edition": "cloudflare-workers", "timestamp": datetime.now(timezone.utc).isoformat()}


@app.post("/api/telegram/webhook")
async def telegram_webhook(request: Request):
    """Receive Telegram commands only from the configured group/topic."""
    if not _telegram_enabled(request):
        return {"ok": True, "status": "disabled"}

    token = _env(request, "TELEGRAM_BOT_TOKEN").strip()
    secret = _env(request, "TELEGRAM_WEBHOOK_SECRET").strip()
    if not token or not secret:
        raise HTTPException(status_code=503, detail="Telegram webhook is not configured.")
    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not supplied_secret or not hmac.compare_digest(supplied_secret, secret):
        raise HTTPException(status_code=401, detail="Invalid Telegram webhook authentication.")

    try:
        update = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid Telegram update.") from exc
    if not isinstance(update, dict):
        raise HTTPException(status_code=400, detail="Invalid Telegram update.")

    message = update.get("message")
    if not isinstance(message, dict):
        return {"ok": True, "status": "ignored"}
    chat = message.get("chat") or {}
    topic_id = message.get("message_thread_id")
    if not _telegram_context_allowed(request, chat.get("id"), topic_id):
        return {"ok": True, "status": "ignored", "reason": "outside_configured_topic"}

    sender = message.get("from")
    sender_id = sender.get("id") if isinstance(sender, dict) else None
    if not _telegram_sender_allowed(request, sender_id):
        return {"ok": True, "status": "ignored", "reason": "unauthorized_sender"}

    text = message.get("text")
    if not isinstance(text, str):
        return {"ok": True, "status": "ignored"}
    normalized_text = text.strip()
    if not normalized_text:
        return {"ok": True, "status": "ignored"}
    command = normalized_text.split(maxsplit=1)[0].split("@", 1)[0].lower()
    reply_markup: dict | None = None
    if command in {"/start", "/help", "/commands"}:
        reply = (
            "📄 <b>Doka-AI-DMS — Commands</b>\n\n"
            "• /status — Worker &amp; configuration readiness\n"
            "• /ask [query] — Document search &amp; AI Q&amp;A\n"
            "• /morning_brief or /digest — Intake briefing status\n"
            "• /documents — List recent cloud documents\n"
            "• /expiry — Check documents awaiting review\n"
            "• /search — Search document chunks (Web App)\n"
            "• /rules — Automation rules (Web App)\n"
            "• /templates — Document templates (Web App)\n"
            "• /ocr — OCR workspace (Web App)\n"
            "• /audit — Audit trail (Web App)\n"
            "• /metrics — System metrics (Web App)\n\n"
            "👇 Click below to open the Web Dashboard:"
        )
        reply_markup = {
            "inline_keyboard": [
                [{"text": "📄 Open Doka Dashboard", "url": "https://doka-ai-dms.vercel.app"}]
            ]
        }
    # Report Telegram readiness without revealing secrets or routing identifiers.
    elif command == "/status":
        supabase_ready = bool(_env(request, "SUPABASE_URL") and _env(request, "SUPABASE_PUBLISHABLE_KEY"))
        bucket_ready = bool(_env(request, "SUPABASE_STORAGE_BUCKET"))
        telegram_enabled = _telegram_enabled(request)
        telegram_token_ready = bool(_env(request, "TELEGRAM_BOT_TOKEN").strip())
        telegram_topic_ready = (
            _env(request, "TELEGRAM_CHAT_ID").strip() == TELEGRAM_ALLOWED_CHAT_ID
            and TELEGRAM_ALLOWED_TOPIC_ID == 8
        )
        telegram_sender_allowlist_ready = bool(_env(request, "TELEGRAM_ALLOWED_USER_IDS").strip())
        telegram_webhook_ready = (
            telegram_enabled
            and telegram_token_ready
            and telegram_topic_ready
            and telegram_sender_allowlist_ready
            and bool(_env(request, "TELEGRAM_WEBHOOK_SECRET").strip())
        )
        telegram_outbound_ready = telegram_enabled and telegram_token_ready and telegram_topic_ready
        bot_identity = await _telegram_bot_identity(request)
        bot_api_status = (
            f"verified (@{bot_identity['username']})"
            if bot_identity["verified"]
            else f"not verified (HTTP {bot_identity['http_status']})"
            if bot_identity["http_status"] is not None
            else "not verified (request failed or token missing)"
        )
        reply = (
            "ℹ️ <b>Doka-DMS live status</b>\n"
            "• Worker: healthy\n"
            f"• Supabase configuration: {'configured' if supabase_ready else 'missing'}\n"
            f"• Storage bucket configuration: {'configured' if bucket_ready else 'missing'}\n"
            f"• Telegram target topic: {'configured' if telegram_topic_ready else 'missing'}\n"
            f"• Telegram sender allowlist: {'configured' if telegram_sender_allowlist_ready else 'missing'}\n"
            f"• Telegram outbound: {'ready' if telegram_outbound_ready else 'not configured'}\n"
            f"• Telegram Bot API: {bot_api_status}\n"
            f"• Telegram inbound webhook: {'ready' if telegram_webhook_ready else 'not configured'}\n"
            "• Live document/OCR database query: not performed"
        )
    elif command in {"/morning_brief", "/digest"}:
        service_key = _env(request, "SUPABASE_SERVICE_ROLE_KEY").strip()
        if not service_key:
            reply = "ℹ️ Morning briefing needs SUPABASE_SERVICE_ROLE_KEY configured on the Worker."
        else:
            trusted_headers = {
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
                "Accept": "application/json",
            }
            status, docs = await _fetch(
                request,
                f"{_base(request)}/rest/v1/doka_documents?select=id,filename,status,folder_path,updated_at&deleted_at=is.null&order=updated_at.desc&limit=10",
                headers=trusted_headers,
            )
            if status >= 300 or not isinstance(docs, list):
                reply = f"⚠️ Could not fetch documents for briefing (HTTP {status})."
            else:
                total = len(docs)
                if total == 0:
                    reply = "📊 <b>Doka-AI-DMS Morning Brief</b>\n\nNo active documents found yet."
                else:
                    lines = [f"📊 <b>Doka-AI-DMS Morning Brief</b>\nRecent active documents: <b>{total}</b>\n"]
                    for d in docs[:5]:
                        fname = html.escape(str(d.get("filename") or "Untitled")[:50])
                        st = html.escape(str(d.get("status") or "ready"))
                        lines.append(f"• {fname} — <i>{st}</i>")
                    reply = "\n".join(lines)
    elif command == "/documents":
        service_key = _env(request, "SUPABASE_SERVICE_ROLE_KEY").strip()
        if not service_key:
            reply = "ℹ️ /documents needs SUPABASE_SERVICE_ROLE_KEY configured on the Worker."
        else:
            trusted_headers = {
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
                "Accept": "application/json",
            }
            status, docs = await _fetch(
                request,
                f"{_base(request)}/rest/v1/doka_documents?select=id,filename,folder_path,status,updated_at&deleted_at=is.null&order=updated_at.desc&limit=10",
                headers=trusted_headers,
            )
            if status >= 300 or not isinstance(docs, list):
                reply = f"⚠️ Could not list documents (HTTP {status})."
            elif not docs:
                reply = "📂 <b>Doka Documents</b>\n\nNo active documents yet."
            else:
                lines = [f"📂 <b>Recent Documents ({len(docs)}):</b>\n"]
                for d in docs[:10]:
                    fname = html.escape(str(d.get("filename") or "Untitled")[:50])
                    folder = html.escape(str(d.get("folder_path") or "/"))
                    st = html.escape(str(d.get("status") or "ready"))
                    lines.append(f"• {fname} ({folder}) — <i>{st}</i>")
                reply = "\n".join(lines)
    elif command == "/expiry":
        service_key = _env(request, "SUPABASE_SERVICE_ROLE_KEY").strip()
        if not service_key:
            reply = "ℹ️ /expiry needs SUPABASE_SERVICE_ROLE_KEY configured on the Worker."
        else:
            trusted_headers = {
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
                "Accept": "application/json",
            }
            status, docs = await _fetch(
                request,
                f"{_base(request)}/rest/v1/doka_documents?select=id,filename,status,updated_at&deleted_at=is.null&order=updated_at.asc&limit=10",
                headers=trusted_headers,
            )
            if status >= 300 or not isinstance(docs, list):
                reply = f"⚠️ Could not check document review queue (HTTP {status})."
            elif not docs:
                reply = "✅ <b>Document Review / Expiry Check</b>\n\nNo active documents require review."
            else:
                lines = [f"⏰ <b>Oldest Documents for Review ({len(docs)}):</b>\n"]
                for d in docs[:6]:
                    fname = html.escape(str(d.get("filename") or "Untitled")[:50])
                    updated = html.escape(str(d.get("updated_at") or "")[:10])
                    lines.append(f"• {fname} — last updated <i>{updated}</i>")
                reply = "\n".join(lines)
    elif command == "/ask":
        query_text = normalized_text.partition(" ")[2].strip()
        if not query_text:
            reply = "Usage: /ask &lt;search term&gt;\nExample: /ask invoice"
        else:
            service_key = _env(request, "SUPABASE_SERVICE_ROLE_KEY").strip()
            if not service_key:
                reply = "ℹ️ Document search needs SUPABASE_SERVICE_ROLE_KEY configured on the Worker."
            else:
                trusted_headers = {
                    "apikey": service_key,
                    "Authorization": f"Bearer {service_key}",
                    "Accept": "application/json",
                }
                pattern = quote(f"*{query_text[:80]}*", safe="*")
                status, docs = await _fetch(
                    request,
                    f"{_base(request)}/rest/v1/doka_documents?select=id,filename,folder_path,status&deleted_at=is.null&filename=ilike.{pattern}&order=updated_at.desc&limit=10",
                    headers=trusted_headers,
                )
                if status >= 300 or not isinstance(docs, list):
                    reply = f"⚠️ Document search failed (HTTP {status})."
                elif not docs:
                    reply = f"🔍 No documents matched <b>{html.escape(query_text[:80])}</b>."
                else:
                    lines = [f"🔍 <b>Matches for {html.escape(query_text[:80])}:</b>\n"]
                    for d in docs[:8]:
                        fname = html.escape(str(d.get("filename") or "Untitled")[:60])
                        folder = html.escape(str(d.get("folder_path") or "/"))
                        lines.append(f"• {fname} ({folder})")
                    reply = "\n".join(lines)
    else:
        return {"ok": True, "status": "ignored"}

    sent = await _send_telegram_message(request, reply, reply_markup=reply_markup)
    return {"ok": sent, "status": "sent" if sent else "delivery_unavailable"}


@app.get("/api/config")
async def public_config(request: Request):
    # Expose configuration readiness only; never return the publishable key.
    return {
        "edition": "cloud-api",
        "auth": "supabase",
        "storage": "supabase",
        "local_workspace_available": False,
        "supabase_auth_configured": bool(_env(request, "SUPABASE_URL") and _env(request, "SUPABASE_PUBLISHABLE_KEY")),
        "storage_bucket_configured": bool(_env(request, "SUPABASE_STORAGE_BUCKET")),
        "single_user_configured": bool(_env(request, "DOKA_SINGLE_USER_EMAIL").strip()),
    }


@app.get("/api/audit")
async def list_audit(
    request: Request,
    user_id: str = Depends(require_user),
    limit: int = Query(default=100, ge=1, le=500),
):
    base = _base(request)
    token = _token_from_request(request)
    query = f"select=id,document_id,action,filename,metadata,created_at&owner_id=eq.{quote(user_id, safe='')}&order=created_at.desc&limit={limit}"
    status, rows = await _fetch(
        request,
        f"{base}/rest/v1/doka_audit_events?{query}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Audit listing failed ({status}).")
    return {"events": rows if isinstance(rows, list) else []}


@app.get("/api/folders")
async def list_document_folders(request: Request, user_id: str = Depends(require_user)):
    query = f"select=folder_path&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null&order=folder_path.asc&limit=500"
    status, rows = await _fetch(
        request, f"{_base(request)}/rest/v1/doka_documents?{query}",
        headers={**_supabase_headers(request, _token_from_request(request)), "Accept": "application/json"},
    )
    if status >= 300 or not isinstance(rows, list):
        raise HTTPException(status_code=503, detail=f"Folder lookup failed ({status}).")
    folders = sorted({str(row.get("folder_path") or "/") for row in rows})
    if "/" not in folders:
        folders.insert(0, "/")
    return {"folders": folders}


@app.post("/api/documents/bulk")
async def bulk_update_documents(request: Request, action: BulkDocumentAction, user_id: str = Depends(require_user)):
    if len(set(action.document_ids)) != len(action.document_ids):
        raise HTTPException(status_code=400, detail="Duplicate document IDs are not allowed.")
    if action.action == "status" and action.status is None:
        raise HTTPException(status_code=400, detail="A status is required for a bulk status update.")
    token = _token_from_request(request)
    payload = {
        "p_document_ids": action.document_ids,
        "p_action": action.action,
        "p_status": action.status,
    }
    status, rows = await _fetch(
        request, f"{_base(request)}/rest/v1/rpc/doka_bulk_update_documents",
        method="POST",
        headers=_supabase_headers(request, token, "application/json"),
        body=json.dumps(payload),
    )
    if status == 404:
        raise HTTPException(status_code=404, detail="One or more documents are unavailable.")
    if status >= 300 or not isinstance(rows, list):
        raise HTTPException(status_code=400, detail=f"Bulk document action failed ({status}).")
    return {"documents": rows, "updated_count": len(rows)}


@app.get("/api/documents")
async def list_documents(
    request: Request,
    user_id: str = Depends(require_user),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    search: str | None = Query(default=None, max_length=200),
    status_filter: str | None = Query(default=None, alias="status", pattern="^(active|review|quarantined|archived)$"),
    trash: bool = Query(default=False),
    folder_path: str | None = Query(default=None, max_length=512),
):
    base = _base(request)
    filters = [
        "select=*",
        f"owner_id=eq.{quote(user_id, safe='')}",
        f"deleted_at={'not.is.null' if trash else 'is.null'}",
        "order=created_at.desc",
        f"limit={limit}",
        f"offset={offset}",
    ]
    if status_filter:
        filters.append(f"status=eq.{quote(status_filter, safe='')}")
    if search and search.strip():
        # URL-encode the user value so PostgREST filter syntax cannot be injected.
        filters.append(f"filename=ilike.*{quote(search.strip(), safe='')}*")
    if folder_path is not None:
        normalized_folder = _normalize_folder_path(folder_path)
        filters.append(f"folder_path=eq.{quote(normalized_folder, safe='')}")
    query = "&".join(filters)
    status, rows = await _fetch(
        request, f"{base}/rest/v1/doka_documents?{query}",
        headers={**_supabase_headers(request, _token_from_request(request)), "Accept": "application/json"},
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Document listing failed ({status}).")
    return {"documents": rows if isinstance(rows, list) else []}


def _normalize_folder_path(value: str) -> str:
    raw = value.strip()
    if not raw or raw == "/":
        return "/"
    if "\x00" in raw or "\\" in raw:
        raise HTTPException(status_code=400, detail="Invalid folder path.")
    segments = [part for part in raw.split("/") if part]
    if not segments or any(part in {".", ".."} for part in segments):
        raise HTTPException(status_code=400, detail="Invalid folder path.")
    return "/" + "/".join(segments)


def _token_from_request(request) -> str:
    value = request.headers.get("authorization", "")
    return value[7:].strip() if value.lower().startswith("bearer ") else ""


def _storage_session_secret(request) -> str:
    secret = _env(request, "DOKA_STORAGE_SESSION_SECRET").strip()
    if not secret:
        # SECRET_KEY is accepted as a deployment convenience; production should
        # still provision a dedicated storage-session secret.
        secret = _env(request, "SECRET_KEY").strip()
    if len(secret) < 32:
        raise HTTPException(status_code=503, detail="Direct storage session signing is not configured.")
    return secret


def _storage_fetcher(request):
    async def fetcher(
        url: str,
        *,
        method: str = "GET",
        headers: dict | None = None,
        body=None,
        return_headers: bool = False,
        return_sha256: bool = False,
        max_bytes: int = 50 * 1024 * 1024,
        part_size_bytes: int | None = None,
    ):
        status, payload = await _fetch(
            request,
            url,
            method=method,
            headers=headers,
            body=body,
            return_headers=return_headers,
            return_sha256=return_sha256,
            max_bytes=max_bytes,
            part_size_bytes=part_size_bytes,
        )
        return status, payload
    return fetcher


def _provider_for(router, provider: str):
    if provider == "supabase":
        return router.supabase
    if provider == "b2":
        if router.b2 is None:
            raise HTTPException(status_code=503, detail="B2 storage is not configured.")
        return router.b2
    if provider == "cloudinary":
        if router.cloudinary is None:
            raise HTTPException(status_code=503, detail="Cloudinary storage is not configured.")
        return router.cloudinary
    raise HTTPException(status_code=400, detail="Unsupported storage provider.")


def _validate_upload_metadata(request: Request, user_id: str, payload: dict) -> UploadMetadata:
    filename = str(payload.get("filename") or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    content_type = str(payload.get("content_type") or "application/octet-stream").split(";", 1)[0].strip().lower()
    size_bytes = int(payload.get("size_bytes") or 0)
    sha256 = str(payload.get("sha256") or "").lower()
    if (
        not filename or filename in {".", ".."} or len(filename) > 255
        or any(ord(character) < 32 or ord(character) == 127 for character in filename)
        or any(character in '<>:"|?*' for character in filename)
    ):
        raise HTTPException(status_code=400, detail="Filename must be a plain file name up to 255 characters.")
    max_bytes = int(_env(request, "DOKA_STORAGE_MAX_OBJECT_BYTES", str(50 * 1024 * 1024)))
    if size_bytes < 1 or size_bytes > max_bytes and size_bytes <= 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Object size is outside the configured limit.")
    if size_bytes > max_bytes:
        # Large objects are permitted only when B2 is configured and the global
        # application limit explicitly exceeds the Supabase 50 MiB boundary.
        if not _env(request, "B2_BUCKET") or size_bytes > 5 * 1024 * 1024 * 1024 * 100:
            raise HTTPException(status_code=413, detail="Object exceeds configured maximum size.")
    if len(content_type) > 255 or "/" not in content_type:
        raise HTTPException(status_code=400, detail="Invalid content type.")
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise HTTPException(status_code=400, detail="sha256 must be a 64-character hexadecimal digest.")
    try:
        artifact_type = StorageArtifactType(str(payload.get("artifact_type") or "source"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Unsupported storage artifact type.") from exc
    metadata = UploadMetadata(filename, content_type, size_bytes, sha256, user_id, artifact_type)
    try:
        metadata.validate()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid request.") from exc
    return metadata

async def _check_b2_quota(request: Request, user_id: str, requested_bytes: int) -> dict:
    quota_raw = _env(request, "B2_QUOTA_BYTES").strip()
    if not quota_raw:
        raise HTTPException(status_code=503, detail="B2 quota guard is not configured.")
    try:
        quota_bytes = int(quota_raw)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="B2 quota guard is invalid.") from exc

    query = (
        f"select=size_bytes&owner_id=eq.{quote(user_id, safe='')}"
        "&storage_provider=eq.b2&deleted_at=is.null&limit=10000"
    )
    status, rows = await _fetch(
        request,
        f"{_base(request)}/rest/v1/doka_documents?{query}",
        headers={**_supabase_headers(request, _token_from_request(request)), "Accept": "application/json"},
    )
    if status >= 300 or not isinstance(rows, list):
        raise HTTPException(status_code=503, detail="Unable to calculate B2 quota usage.")
    if len(rows) >= 10000:
        raise HTTPException(status_code=503, detail="B2 quota usage is too large to verify safely.")
    used_bytes = sum(max(0, int(row.get("size_bytes") or 0)) for row in rows)
    try:
        decision = evaluate_b2_quota(
            used_bytes=used_bytes,
            requested_bytes=requested_bytes,
            quota_bytes=quota_bytes,
            alert_ratio=float(_env(request, "B2_QUOTA_ALERT_RATIO", "0.80")),
            block_ratio=float(_env(request, "B2_QUOTA_BLOCK_RATIO", "0.95")),
        )
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="Service temporarily unavailable. Please try again later.") from exc

    if decision.warning:
        print(f"DOKA_B2_QUOTA {decision.warning} used={used_bytes} requested={requested_bytes} quota={quota_bytes} ratio={decision.usage_ratio:.4f}")
        webhook = _env(request, "B2_QUOTA_ALERT_WEBHOOK").strip()
        if webhook and decision.warning == "b2_quota_warning":
            try:
                await _fetch(
                    request,
                    webhook,
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({
                        "event": decision.warning,
                        "used_bytes": used_bytes,
                        "requested_bytes": requested_bytes,
                        "quota_bytes": quota_bytes,
                        "usage_ratio": decision.usage_ratio,
                    }),
                )
            except Exception:
                logger.debug("Suppressed non-critical exception", exc_info=True)
    if decision.blocked:
        # Google Drive fallback is deliberately not faked. It becomes active only
        # after a real Google Drive OAuth/provider is configured.
        raise HTTPException(
            status_code=507,
            detail="B2 quota is at the 95% safety threshold; new B2 uploads are blocked until capacity is available or Google Drive fallback is configured.",
        )
    return {
        "quota_bytes": decision.quota_bytes,
        "used_bytes": decision.used_bytes,
        "requested_bytes": decision.requested_bytes,
        "projected_bytes": decision.projected_bytes,
        "usage_ratio": decision.usage_ratio,
        "warning": decision.warning,
    }


AUDIT_MAX_ATTEMPTS = 3


async def _audit(request, user_id: str, action: str, document_id: str | None = None, filename: str | None = None, metadata: dict | None = None) -> None:
    """Write security audit events through a service-role-only database RPC.

    The privileged credential is scoped to this Worker and never sent to the
    browser. The database RPC validates the owner/document relationship.
    """
    service_key = _env(request, "SUPABASE_SERVICE_ROLE_KEY").strip()
    if not service_key:
        logger.error(
            "audit_write_failed",
            extra={"action": action, "document_id": document_id, "reason": "service_role_missing"},
        )
        raise HTTPException(status_code=503, detail="Audit service is not configured.")

    payload = {
        "p_owner_id": user_id,
        "p_action": action,
        "p_document_id": document_id,
        "p_filename": filename,
        "p_metadata": metadata or {},
    }
    trusted_headers = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Content-Type": "application/json",
    }
    last_status = None
    last_error = None
    for attempt in range(1, AUDIT_MAX_ATTEMPTS + 1):
        try:
            status, _ = await _fetch(
                request,
                f"{_base(request)}/rest/v1/rpc/doka_record_audit_event",
                method="POST",
                headers=trusted_headers,
                body=json.dumps(payload),
            )
            last_status = status
            if 200 <= status < 300:
                return
            if status == 404:
                # Rollout bridge only: before the forward migration installs the
                # RPC, service_role can still append directly. After migration,
                # the RPC exists and all writes use that narrow function surface.
                legacy_status, _ = await _fetch(
                    request,
                    f"{_base(request)}/rest/v1/doka_audit_events",
                    method="POST",
                    headers={**trusted_headers, "Prefer": "return=minimal"},
                    body=json.dumps({
                        "owner_id": user_id,
                        "action": action,
                        "document_id": document_id,
                        "filename": filename,
                        "metadata": metadata or {},
                    }),
                )
                last_status = legacy_status
                if 200 <= legacy_status < 300:
                    logger.warning("audit_legacy_insert_fallback", extra={"action": action})
                    return
                last_error = f"legacy_http_{legacy_status}"
            else:
                last_error = f"http_{status}"
        except Exception as exc:  # noqa: BLE001 - converted to a fail-closed API error below
            last_error = type(exc).__name__

        logger.warning(
            "audit_write_retry",
            extra={
                "action": action,
                "document_id": document_id,
                "attempt": attempt,
                "max_attempts": AUDIT_MAX_ATTEMPTS,
                "status": last_status,
                "error": last_error,
            },
        )

    logger.error(
        "audit_write_failed",
        extra={
            "action": action,
            "document_id": document_id,
            "attempts": AUDIT_MAX_ATTEMPTS,
            "status": last_status,
            "error": last_error,
        },
    )
    raise HTTPException(status_code=503, detail="Security audit recording failed; operation was not acknowledged.")


@app.post("/api/documents")
async def create_document(request: Request, file: UploadFile = File(...), user_id: str = Depends(require_user)):
    # Bytes must never be proxied through the Worker. Keep the route for clients
    # that have not upgraded yet, but fail closed instead of buffering the file.
    raise HTTPException(status_code=410, detail="Direct upload is required. Create an upload session first.")


class UploadSessionRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=3, max_length=255)
    size_bytes: int = Field(gt=0)
    sha256: str = Field(min_length=64, max_length=64)
    artifact_type: Literal["source", "preview", "thumbnail", "cover"] = "source"
    document_id: str | None = None


class DriveExportCompletionRequest(BaseModel):
    session_id: str = Field(min_length=20, max_length=4096)
    file_id: str = Field(min_length=1, max_length=512)
    size_bytes: int = Field(gt=0)
    sha256: str = Field(min_length=64, max_length=64)


class UploadCompletionRequest(BaseModel):
    session_id: str = Field(min_length=20, max_length=4096)
    size_bytes: int = Field(gt=0)
    sha256: str = Field(min_length=64, max_length=64)
    provider_result: dict = Field(default_factory=dict)


@app.post("/api/storage/multipart/initiate")
async def initiate_storage_multipart(
    request: Request,
    payload: UploadSessionRequest,
    user_id: str = Depends(require_user),
):
    metadata = _validate_upload_metadata(request, user_id, payload.model_dump())
    if metadata.artifact_type is not StorageArtifactType.SOURCE or metadata.size_bytes <= 5 * 1024 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="B2 multipart is reserved for source objects above 5 GiB.")
    router = build_storage_router(request, _token_from_request(request), _storage_fetcher)
    if router.b2 is None:
        raise HTTPException(status_code=503, detail="B2 storage is not configured.")
    await _check_b2_quota(request, user_id, metadata.size_bytes)
    upload = await router.b2.initiateMultipartUpload(metadata)
    signed_payload = {
        "owner_id": user_id,
        "provider": "b2",
        "object_key": upload.object_ref.object_key,
        "sha256": metadata.sha256,
        "filename": metadata.filename,
        "content_type": metadata.content_type,
        "size_bytes": metadata.size_bytes,
        "artifact_type": metadata.artifact_type.value,
        "upload_id": upload.upload_id,
        "part_size_bytes": upload.part_size_bytes,
        "expires_at": upload.expires_at,
        "storage_region": _env(request, "B2_REGION", ""),
    }
    return {
        "session_id": sign_session(_storage_session_secret(request), signed_payload),
        "provider": "b2",
        "object_key": upload.object_ref.object_key,
        "upload_id": upload.upload_id,
        "part_size_bytes": upload.part_size_bytes,
        "expires_at": upload.expires_at,
    }


class MultipartPartRequest(BaseModel):
    session_id: str = Field(min_length=20, max_length=4096)
    part_number: int = Field(ge=1, le=10000)
    checksum: str = Field(min_length=64, max_length=64)
    content_md5: str = Field(min_length=32, max_length=32)


@app.post("/api/storage/multipart/part")
async def sign_storage_multipart_part(
    request: Request,
    payload: MultipartPartRequest,
    user_id: str = Depends(require_user),
):
    try:
        signed = verify_session(_storage_session_secret(request), payload.session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid request.") from exc
    if signed.get("owner_id") != user_id or signed.get("provider") != "b2":
        raise HTTPException(status_code=403, detail="Multipart session is not valid for this user.")
    router = build_storage_router(request, _token_from_request(request), _storage_fetcher)
    if router.b2 is None:
        raise HTTPException(status_code=503, detail="B2 storage is not configured.")
    upload = MultipartUpload(
        upload_id=str(signed["upload_id"]),
        object_ref=StorageObjectRef("b2", str(signed["object_key"]), user_id),
        part_size_bytes=int(signed["part_size_bytes"]),
        expires_at=int(signed["expires_at"]),
        expected_size_bytes=int(signed["size_bytes"]),
        expected_sha256=str(signed["sha256"]).lower(),
        content_type=str(signed["content_type"]),
    )
    receipt = await router.b2.uploadPart(upload, payload.part_number, payload.checksum, payload.content_md5)
    return {
        "part_number": receipt.part_number,
        "checksum": receipt.checksum,
        "content_md5": receipt.content_md5,
        "upload": {
            "method": receipt.signed_request.method,
            "url": receipt.signed_request.url,
            "headers": receipt.signed_request.headers,
            "fields": receipt.signed_request.fields,
        },
    }


class MultipartCompletePart(BaseModel):
    part_number: int = Field(ge=1, le=10000)
    etag: str = Field(min_length=1, max_length=128)
    checksum: str = Field(min_length=64, max_length=64)
    content_md5: str = Field(min_length=32, max_length=32)


class MultipartCompleteRequest(BaseModel):
    session_id: str = Field(min_length=20, max_length=4096)
    parts: list[MultipartCompletePart] = Field(min_length=1, max_length=10000)
    size_bytes: int = Field(gt=0)
    sha256: str = Field(min_length=64, max_length=64)


@app.post("/api/storage/multipart/complete")
async def complete_storage_multipart(
    request: Request,
    payload: MultipartCompleteRequest,
    user_id: str = Depends(require_user),
):
    try:
        signed = verify_session(_storage_session_secret(request), payload.session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid request.") from exc
    if signed.get("owner_id") != user_id or signed.get("provider") != "b2":
        raise HTTPException(status_code=403, detail="Multipart session is not valid for this user.")
    if int(signed.get("size_bytes", 0)) != payload.size_bytes or str(signed.get("sha256", "")).lower() != payload.sha256.lower():
        raise HTTPException(status_code=400, detail="Multipart completion does not match the issued session.")
    router = build_storage_router(request, _token_from_request(request), _storage_fetcher)
    if router.b2 is None:
        raise HTTPException(status_code=503, detail="B2 storage is not configured.")
    upload = MultipartUpload(
        upload_id=str(signed["upload_id"]),
        object_ref=StorageObjectRef("b2", str(signed["object_key"]), user_id),
        part_size_bytes=int(signed["part_size_bytes"]),
        expires_at=int(signed["expires_at"]),
        expected_size_bytes=int(signed["size_bytes"]),
        expected_sha256=str(signed["sha256"]).lower(),
        content_type=str(signed["content_type"]),
    )
    receipts = [
        B2PartReceipt(p.part_number, p.etag, p.checksum.lower(), p.content_md5.lower(), SignedUpload("PUT", "", {}, {}))
        for p in payload.parts
    ]
    try:
        stored = await router.b2.completeMultipartUpload(upload, receipts)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="Multipart upload could not be completed.") from exc
    base = _base(request)
    record = {
        "owner_id": user_id,
        "object_key": stored.object_ref.object_key,
        "filename": str(signed["filename"]),
        "content_type": str(signed["content_type"]),
        "size_bytes": stored.size_bytes,
        "sha256": payload.sha256.lower(),
        "status": "active",
        "metadata": {},
        "storage_provider": "b2",
        "storage_status": "ready",
        "storage_region": str(signed.get("storage_region") or "") or None,
    }
    record = {key: value for key, value in record.items() if value is not None}
    status, rows = await _fetch(
        request, f"{base}/rest/v1/doka_documents", method="POST",
        headers={**_supabase_headers(request, _token_from_request(request), "application/json"), "Prefer":"return=representation"},
        body=json.dumps(record),
    )
    if status >= 300 or not isinstance(rows, list) or not rows:
        try:
            await router.b2.delete(stored.object_ref)
        except Exception:
            logger.debug("Suppressed non-critical exception", exc_info=True)
        raise HTTPException(status_code=503, detail=f"Document metadata creation failed ({status}).")
    await _audit(request, user_id, "upload", str(rows[0].get("id")), rows[0].get("filename"), {
        "size_bytes": stored.size_bytes, "sha256": payload.sha256.lower(), "storage_provider": "b2",
    })
    return {"document": rows[0], "warnings": []}




@app.post("/api/storage/multipart/abort")
async def abort_storage_multipart(
    request: Request,
    payload: dict,
    user_id: str = Depends(require_user),
):
    session_id = str(payload.get("session_id") or "")
    try:
        signed = verify_session(_storage_session_secret(request), session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid request.") from exc
    if signed.get("owner_id") != user_id or signed.get("provider") != "b2":
        raise HTTPException(status_code=403, detail="Multipart session is not valid for this user.")
    router = build_storage_router(request, _token_from_request(request), _storage_fetcher)
    if router.b2 is None:
        raise HTTPException(status_code=503, detail="B2 storage is not configured.")
    upload = MultipartUpload(
        upload_id=str(signed["upload_id"]),
        object_ref=StorageObjectRef("b2", str(signed["object_key"]), user_id),
        part_size_bytes=int(signed["part_size_bytes"]),
        expires_at=int(signed["expires_at"]),
        expected_size_bytes=int(signed["size_bytes"]),
        expected_sha256=str(signed["sha256"]).lower(),
        content_type=str(signed["content_type"]),
    )
    await router.b2.abortMultipartUpload(upload)
    return {"aborted": True}


@app.post("/api/documents/{document_id}/export/google-drive/upload-session")
async def create_google_drive_export_session(
    request: Request,
    document_id: str,
    user_id: str = Depends(require_user),
):
    token = _token_from_request(request)
    query = f"select=id,filename,content_type,size_bytes,sha256,storage_provider,object_key&id=eq.{quote(document_id, safe='')}&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null&limit=1"
    status, rows = await _fetch(
        request, f"{_base(request)}/rest/v1/doka_documents?{query}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Document lookup failed ({status}).")
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=404, detail="Document not found.")
    document = rows[0]
    provider = build_google_drive_provider(request, _storage_fetcher)
    if provider is None:
        raise HTTPException(status_code=503, detail="Google Drive OAuth export is not configured.")
    metadata = UploadMetadata(
        filename=str(document["filename"]),
        content_type=str(document["content_type"]),
        size_bytes=int(document["size_bytes"]),
        sha256=str(document["sha256"]).lower(),
        owner_id=user_id,
    )
    try:
        _, upload, expires_at = await provider.create_upload_session(metadata)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Service temporarily unavailable. Please try again later.") from exc
    source_provider_name = str(document.get("storage_provider") or "supabase")
    source_router = build_storage_router(request, token, _storage_fetcher)
    source_provider = _provider_for(source_router, source_provider_name)
    try:
        download_url = await source_provider.get_signed_download(
            StorageObjectRef(source_provider_name, str(document["object_key"]), user_id),
            expires_seconds=300,
        )
    except (RuntimeError, ValueError, NotImplementedError) as exc:
        raise HTTPException(status_code=503, detail="Source download session could not be created.") from exc
    session_payload = {
        "owner_id": user_id,
        "document_id": document_id,
        "provider": "google_drive",
        "filename": metadata.filename,
        "content_type": metadata.content_type,
        "size_bytes": metadata.size_bytes,
        "sha256": metadata.sha256,
        "expires_at": expires_at,
    }
    return {
        "session_id": sign_session(_storage_session_secret(request), session_payload),
        "provider": "google_drive",
        "expires_at": expires_at,
        "source_document": {"id": document_id, "size_bytes": metadata.size_bytes, "sha256": metadata.sha256, "download_url": download_url},
        "upload": {"method": upload.method, "url": upload.url, "headers": upload.headers, "fields": upload.fields},
    }


@app.post("/api/documents/{document_id}/export/google-drive/complete")
async def complete_google_drive_export(
    request: Request,
    document_id: str,
    payload: DriveExportCompletionRequest,
    user_id: str = Depends(require_user),
):
    token = _token_from_request(request)
    try:
        signed = verify_session(_storage_session_secret(request), payload.session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid request.") from exc
    if signed.get("owner_id") != user_id or signed.get("document_id") != document_id or signed.get("provider") != "google_drive":
        raise HTTPException(status_code=403, detail="Google Drive export session is not valid for this user/document.")
    if int(signed.get("size_bytes", 0)) != payload.size_bytes or str(signed.get("sha256", "")).lower() != payload.sha256.lower():
        raise HTTPException(status_code=400, detail="Google Drive export completion does not match the issued session.")
    provider = build_google_drive_provider(request, _storage_fetcher)
    if provider is None:
        raise HTTPException(status_code=503, detail="Google Drive OAuth export is not configured.")
    try:
        stored = await provider.verify_completion(
            StorageObjectRef("google_drive", f"pending/{user_id}/{payload.sha256.lower()}", user_id),
            payload.file_id,
            expected_size=payload.size_bytes,
            expected_sha256=payload.sha256.lower(),
        )
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="Google Drive export verification failed.") from exc
    status, rows = await _fetch(
        request,
        f"{_base(request)}/rest/v1/doka_documents?id=eq.{quote(document_id, safe='')}&owner_id=eq.{quote(user_id, safe='')}",
        method="PATCH",
        headers={**_supabase_headers(request, token, "application/json"), "Prefer": "return=representation"},
        body=json.dumps({"export_provider": "google_drive", "export_reference": stored.object_ref.object_key, "export_status": "ready"}),
    )
    if status >= 300 or not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=503, detail=f"Google Drive export metadata update failed ({status}).")
    await _audit(request, user_id, "export", document_id, str(signed.get("filename")), {
        "provider": "google_drive", "file_id": payload.file_id, "sha256": payload.sha256.lower(),
    })
    return {"document": rows[0]}


def _drive_redirect_uri(request: Request) -> str:
    configured = _env(request, "GOOGLE_DRIVE_REDIRECT_URI").strip()
    if configured:
        return configured
    return "https://doka-ai-dms.logixaflow.workers.dev/api/integrations/google-drive/callback"


@app.get("/api/integrations/google-drive/status")
async def google_drive_oauth_status(
    request: Request,
    verify: bool = False,
    user_id: str = Depends(require_user),
):
    _ = user_id
    client_id = _env(request, "GOOGLE_DRIVE_CLIENT_ID").strip()
    client_secret = _env(request, "GOOGLE_DRIVE_CLIENT_SECRET").strip()
    refresh_token = _env(request, "GOOGLE_DRIVE_REFRESH_TOKEN").strip()
    redirect_uri = _drive_redirect_uri(request)
    payload: dict = {
        "oauth_client_configured": bool(client_id and client_secret and redirect_uri),
        "refresh_token_configured": bool(refresh_token),
        "folder_id_configured": bool(_env(request, "GOOGLE_DRIVE_FOLDER_ID").strip()),
        "redirect_uri": redirect_uri,
    }
    if verify:
        provider = build_google_drive_provider(request, _storage_fetcher)
        if provider is None:
            payload["token_health"] = {"configured": False, "valid": False, "error": "missing_credentials"}
        else:
            try:
                await provider._access_token()
                payload["token_health"] = {"configured": True, "valid": True, "error": None}
            except RuntimeError:
                payload["token_health"] = {"configured": True, "valid": False, "error": "token_refresh_failed"}
    return payload


@app.get("/api/integrations/google-drive/authorize")
async def google_drive_oauth_authorize(
    request: Request,
    force: bool = False,
    redirect: bool = False,
    user_id: str = Depends(require_user),
):
    client_id = _env(request, "GOOGLE_DRIVE_CLIENT_ID").strip()
    client_secret = _env(request, "GOOGLE_DRIVE_CLIENT_SECRET").strip()
    refresh_token = _env(request, "GOOGLE_DRIVE_REFRESH_TOKEN").strip()
    redirect_uri = _drive_redirect_uri(request)
    if refresh_token and not force:
        return {
            "status": "configured",
            "message": "Google Drive refresh token is already set. Pass ?force=true to re-consent.",
        }
    if not (client_id and client_secret and redirect_uri):
        raise HTTPException(
            status_code=503,
            detail="GOOGLE_DRIVE_CLIENT_ID, GOOGLE_DRIVE_CLIENT_SECRET, and GOOGLE_DRIVE_REDIRECT_URI are required.",
        )
    state = sign_session(
        _storage_session_secret(request),
        {"purpose": "google_drive_oauth", "owner_id": user_id, "expires_at": int(time.time()) + 600},
    )
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "https://www.googleapis.com/auth/drive.file",
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)
    if redirect:
        return RedirectResponse(url=url, status_code=302)
    return {"authorization_url": url, "redirect_uri": redirect_uri}


@app.get("/api/integrations/google-drive/callback", response_class=HTMLResponse)
async def google_drive_oauth_callback(
    request: Request,
    code: str,
    state: str,
):
    try:
        signed = verify_session(_storage_session_secret(request), state)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="OAuth state is invalid or expired.") from exc
    if signed.get("purpose") != "google_drive_oauth":
        raise HTTPException(status_code=400, detail="OAuth state purpose is invalid.")
    client_id = _env(request, "GOOGLE_DRIVE_CLIENT_ID").strip()
    client_secret = _env(request, "GOOGLE_DRIVE_CLIENT_SECRET").strip()
    redirect_uri = _drive_redirect_uri(request)
    if not (client_id and client_secret and redirect_uri):
        raise HTTPException(status_code=503, detail="Google Drive OAuth is not configured.")
    body_form = (
        "code=" + quote(code, safe="")
        + "&client_id=" + quote(client_id, safe="")
        + "&client_secret=" + quote(client_secret, safe="")
        + "&redirect_uri=" + quote(redirect_uri, safe="")
        + "&grant_type=authorization_code"
    )
    status_code, token_payload = await _fetch(
        request,
        "https://oauth2.googleapis.com/token",
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=body_form,
    )
    if status_code >= 300 or not isinstance(token_payload, dict):
        raise HTTPException(status_code=502, detail="Google OAuth token exchange failed.")
    refresh_token = str(token_payload.get("refresh_token") or "").strip()
    if not refresh_token:
        raise HTTPException(
            status_code=502,
            detail="Google did not return a refresh_token; revoke consent and authorize again.",
        )
    html_body = (
        "<h2>Doka AI DMS Google Drive Authorization Complete</h2>"
        "<p>Copy the refresh token below into Cloudflare Worker secret "
        "<code>GOOGLE_DRIVE_REFRESH_TOKEN</code> (and update local <code>02_Doka-AI-DMS_ENV.txt</code>):</p>"
        f"<textarea readonly rows='6' cols='100'>{html.escape(refresh_token)}</textarea>"
    )
    return HTMLResponse(content=html_body, headers={"Cache-Control": "no-store"})


@app.post("/api/storage/upload-session")
async def create_storage_upload_session(
    request: Request,
    payload: UploadSessionRequest,
    user_id: str = Depends(require_user),
):
    metadata = _validate_upload_metadata(request, user_id, payload.model_dump())
    document_id = payload.document_id
    if document_id:
        doc_query = f"select=id,object_key,sha256&id=eq.{quote(document_id, safe='')}&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null&limit=1"
        doc_status, docs = await _fetch(
            request,
            f"{_base(request)}/rest/v1/doka_documents?{doc_query}",
            headers={**_supabase_headers(request, _token_from_request(request)), "Accept": "application/json"},
        )
        if doc_status >= 300:
            raise HTTPException(status_code=503, detail="Unable to validate the target document.")
        if not isinstance(docs, list) or not docs:
            raise HTTPException(status_code=404, detail="Document not found.")
        if str(docs[0].get("object_key") or "") == owner_object_key(metadata):
            raise HTTPException(status_code=409, detail="The uploaded content is identical to the current document.")
    if metadata.artifact_type is StorageArtifactType.SOURCE and metadata.size_bytes > int(_env(request, "DOKA_STORAGE_MAX_OBJECT_BYTES", str(50 * 1024 * 1024))):
        # The configured application limit is the source of truth for B2; a
        # missing/50 MiB default therefore remains safely Supabase-only.
        if not _env(request, "B2_BUCKET").strip():
            raise HTTPException(status_code=503, detail="Large-object storage is not configured.")
    if metadata.artifact_type is StorageArtifactType.SOURCE and metadata.size_bytes > 50 * 1024 * 1024:
        await _check_b2_quota(request, user_id, metadata.size_bytes)

    router = build_storage_router(request, _token_from_request(request), _storage_fetcher)
    try:
        session, decision = await router.create_upload_session(metadata)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid request.") from exc
    except RuntimeError as exc:
        message = str(exc)
        status_code = 503 if message not in {"cloudinary_credit_fallback"} else 200
        raise HTTPException(status_code=status_code, detail=message) from exc

    payload_to_sign = {
        "owner_id": user_id,
        "provider": session.provider,
        "object_key": session.object_ref.object_key,
        "sha256": metadata.sha256,
        "filename": metadata.filename,
        "content_type": metadata.content_type,
        "size_bytes": metadata.size_bytes,
        "artifact_type": metadata.artifact_type.value,
        "document_id": document_id,
        "storage_region": _env(request, "B2_REGION", "") if session.provider == "b2" else "",
        "expires_at": session.expires_at,
    }
    session_token = sign_session(_storage_session_secret(request), payload_to_sign)
    return {
        "session_id": session_token,
        "provider": session.provider,
        "object_key": session.object_ref.object_key,
        "expires_at": session.expires_at,
        "upload": {
            "method": session.upload.method,
            "url": session.upload.url,
            "headers": session.upload.headers,
            "fields": session.upload.fields,
        },
        "warnings": list(decision.warnings or session.warnings),
    }


@app.post("/api/storage/upload-complete")
async def complete_storage_upload(
    request: Request,
    payload: UploadCompletionRequest,
    user_id: str = Depends(require_user),
):
    try:
        signed = verify_session(_storage_session_secret(request), payload.session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid request.") from exc
    if signed.get("owner_id") != user_id:
        raise HTTPException(status_code=403, detail="Upload session belongs to another user.")
    if str(signed.get("sha256", "")).lower() != payload.sha256.lower() or int(signed.get("size_bytes", 0)) != payload.size_bytes:
        raise HTTPException(status_code=400, detail="Upload completion does not match the issued session.")
    metadata = UploadMetadata(
        filename=str(signed["filename"]),
        content_type=str(signed["content_type"]),
        size_bytes=int(signed["size_bytes"]),
        sha256=str(signed["sha256"]).lower(),
        owner_id=user_id,
        artifact_type=StorageArtifactType(str(signed.get("artifact_type", "source"))),
    )
    router = build_storage_router(request, _token_from_request(request), _storage_fetcher)
    provider = _provider_for(router, str(signed["provider"]))
    session = type("CompletedSession", (), {
        "provider": str(signed["provider"]),
        "object_ref": type("ObjectRef", (), {
            "provider": str(signed["provider"]),
            "object_key": str(signed["object_key"]),
            "owner_id": user_id,
        })(),
        "expires_at": int(signed["expires_at"]),
        "upload": type("Signed", (), {"method": "", "url": "", "headers": {}, "fields": {}})(),
        "session_id": payload.session_id,
    })()
    try:
        stored = await provider.complete_upload(session, {
            "size_bytes": payload.size_bytes,
            "sha256": payload.sha256.lower(),
            **payload.provider_result,
        })
    except (RuntimeError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=409, detail="Upload verification failed.") from exc

    if metadata.artifact_type is not StorageArtifactType.SOURCE:
        return {
            "stored": {
                "provider": stored.object_ref.provider,
                "object_key": stored.object_ref.object_key,
                "size_bytes": stored.size_bytes,
                "sha256": stored.sha256,
                "content_type": stored.content_type,
            },
            "warnings": [],
        }

    if signed.get("document_id"):
        rpc_payload = {
            "p_document_id": str(signed["document_id"]),
            "p_object_key": stored.object_ref.object_key,
            "p_filename": metadata.filename,
            "p_content_type": metadata.content_type,
            "p_size_bytes": stored.size_bytes,
            "p_sha256": metadata.sha256,
            "p_storage_provider": stored.object_ref.provider,
            "p_storage_region": str(signed.get("storage_region") or "") or None,
        }
        status, rows = await _fetch(
            request,
            f"{_base(request)}/rest/v1/rpc/doka_replace_document_version_storage",
            method="POST",
            headers=_supabase_headers(request, _token_from_request(request), "application/json"),
            body=json.dumps(rpc_payload),
        )
        if status >= 300 or not isinstance(rows, list) or not rows:
            try:
                await provider.delete(stored.object_ref)
            except Exception:
                logger.debug("Suppressed non-critical exception", exc_info=True)
            raise HTTPException(status_code=503, detail=f"Version metadata update failed ({status}).")
        document = rows[0]
        await _audit(request, user_id, "version_create", str(signed["document_id"]), metadata.filename, {
            "sha256": metadata.sha256,
            "size_bytes": stored.size_bytes,
            "storage_provider": stored.object_ref.provider,
        })
        await _send_telegram_message(
            request,
            "🗂️ <b>Document version uploaded</b>\n"
            f"• File: <code>{html.escape(metadata.filename)}</code>\n"
            f"• Document ID: <code>{html.escape(str(signed['document_id']))}</code>\n"
            f"• Size: {stored.size_bytes} bytes",
        )
        return {"document": document, "warnings": []}

    record = {
        "owner_id": user_id,
        "object_key": stored.object_ref.object_key,
        "filename": metadata.filename,
        "content_type": metadata.content_type,
        "size_bytes": stored.size_bytes,
        "sha256": metadata.sha256,
        "status": "active",
        "metadata": {},
        "storage_provider": stored.object_ref.provider,
        "storage_status": "ready",
        "storage_region": _env(request, "B2_REGION", "") if stored.object_ref.provider == "b2" else None,
    }
    # Do not send nullable optional metadata columns if a deployment is still
    # before the storage metadata migration.
    record = {key: value for key, value in record.items() if value is not None}
    base = _base(request)
    token = _token_from_request(request)
    status, rows = await _fetch(
        request, f"{base}/rest/v1/doka_documents",
        method="POST",
        headers={**_supabase_headers(request, token, "application/json"), "Prefer": "return=representation"},
        body=json.dumps(record),
    )
    if status >= 300 or not isinstance(rows, list) or not rows:
        try:
            await provider.delete(stored.object_ref)
        except Exception:
            logger.debug("Suppressed non-critical exception", exc_info=True)
        raise HTTPException(status_code=503, detail=f"Document metadata creation failed ({status}).")
    await _audit(request, user_id, "upload", str(rows[0].get("id")), rows[0].get("filename"), {
        "size_bytes": stored.size_bytes,
        "sha256": metadata.sha256,
        "storage_provider": stored.object_ref.provider,
    })
    await _send_telegram_message(
        request,
        "📄 <b>Document uploaded</b>\n"
        f"• File: <code>{html.escape(metadata.filename)}</code>\n"
        f"• Document ID: <code>{html.escape(str(rows[0].get('id') or ''))}</code>\n"
        f"• Size: {stored.size_bytes} bytes",
    )
    return {"document": rows[0], "warnings": []}


@app.get("/api/documents/{document_id}/versions")
async def list_document_versions(request: Request, document_id: str, user_id: str = Depends(require_user)):
    base = _base(request)
    token = _token_from_request(request)
    doc_query = f"select=id&id=eq.{quote(document_id, safe='')}&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null&limit=1"
    status, docs = await _fetch(request, f"{base}/rest/v1/doka_documents?{doc_query}", headers={**_supabase_headers(request, token), "Accept": "application/json"})
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Document lookup failed ({status}).")
    if not isinstance(docs, list) or not docs:
        raise HTTPException(status_code=404, detail="Document not found.")
    query = f"select=id,version_no,filename,content_type,size_bytes,sha256,created_at&document_id=eq.{quote(document_id, safe='')}&order=version_no.desc&limit=100"
    status, versions = await _fetch(request, f"{base}/rest/v1/doka_document_versions?{query}", headers={**_supabase_headers(request, token), "Accept": "application/json"})
    if status >= 300 or not isinstance(versions, list):
        raise HTTPException(status_code=503, detail=f"Version history lookup failed ({status}).")
    return {"versions": versions}


@app.post("/api/documents/{document_id}/versions")
async def create_document_version(request: Request, document_id: str, file: UploadFile = File(...), user_id: str = Depends(require_user)):
    raise HTTPException(status_code=410, detail="Direct version upload is required. Create a storage upload session with document_id first.")


@app.post("/api/documents/{document_id}/versions/{version_id}/restore")
async def restore_document_version(request: Request, document_id: str, version_id: str, user_id: str = Depends(require_user)):
    base = _base(request)
    token = _token_from_request(request)
    status, updated = await _fetch(
        request, f"{base}/rest/v1/rpc/doka_restore_document_version",
        method="POST",
        headers=_supabase_headers(request, token, "application/json"),
        body=json.dumps({"p_document_id": document_id, "p_version_id": version_id}),
    )
    if status >= 300:
        if status == 404:
            raise HTTPException(status_code=404, detail="Document or version not found.")
        raise HTTPException(status_code=503, detail=f"Version restore failed ({status}).")
    document = updated[0] if isinstance(updated, list) and updated else updated
    await _audit(request, user_id, "version_restore", document_id, document.get("filename") if isinstance(document, dict) else None, {"version_id": version_id})
    return {"document": document}


@app.get("/api/documents/{document_id}/preview")
async def document_preview(request: Request, document_id: str, user_id: str = Depends(require_user)):
    """Create a short-lived inline URL for safe passive document formats only."""
    base = _base(request)
    token = _token_from_request(request)
    query = f"select=id,object_key,sha256,content_type,filename,storage_provider,storage_status&id=eq.{quote(document_id, safe='')}&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null&storage_status=eq.ready&limit=1"
    status, rows = await _fetch(
        request, f"{base}/rest/v1/doka_documents?{query}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Document lookup failed ({status}).")
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=404, detail="Document not found.")
    target = rows[0]
    content_type = str(target.get("content_type") or "").split(";", 1)[0].strip().lower()
    previewable = {
        "application/pdf", "image/jpeg", "image/png", "image/gif", "image/webp",
        "text/plain", "text/csv",
    }
    if content_type not in previewable:
        raise HTTPException(status_code=415, detail="Preview is not available for this file type.")
    router = build_storage_router(request, token, _storage_fetcher)
    provider = _provider_for(router, str(target.get("storage_provider") or "supabase"))
    try:
        signed = await provider.get_signed_download(
            StorageObjectRef(str(target.get("storage_provider") or "supabase"), str(target["object_key"]), user_id),
            expires_seconds=300,
        )
    except (RuntimeError, ValueError, NotImplementedError) as exc:
        raise HTTPException(status_code=503, detail="Signed preview URL could not be created.") from exc
    await _audit(request, user_id, "preview", str(target.get("id")), target.get("filename"), {"content_type": content_type})
    return {"url": signed, "sha256": target.get("sha256", ""), "expires_seconds": 300}


@app.get("/api/documents/{document_id}/download")
async def document_download(request: Request, document_id: str, user_id: str = Depends(require_user)):
    base = _base(request)
    token = _token_from_request(request)
    query = f"select=id,owner_id,object_key,sha256,storage_provider,storage_status&id=eq.{quote(document_id, safe='')}&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null&storage_status=eq.ready&limit=1"
    status, rows = await _fetch(
        request, f"{base}/rest/v1/doka_documents?{query}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Document lookup failed ({status}).")
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=404, detail="Document not found.")
    target = rows[0]
    provider_name = str(target.get("storage_provider") or "supabase")
    router = build_storage_router(request, token, _storage_fetcher)
    provider = _provider_for(router, provider_name)
    try:
        signed = await provider.get_signed_download(
            StorageObjectRef(provider_name, str(target["object_key"]), user_id),
            expires_seconds=300,
        )
    except (RuntimeError, ValueError, NotImplementedError) as exc:
        raise HTTPException(status_code=503, detail="Signed download URL could not be created.") from exc
    await _audit(request, user_id, "download", str(target.get("id")), None, {"sha256": target.get("sha256", ""), "storage_provider": provider_name})
    return {"url": signed, "sha256": target.get("sha256", ""), "expires_seconds": 300}


@app.patch("/api/documents/{document_id}")
async def update_document(request: Request, document_id: str, update: DocumentUpdate, user_id: str = Depends(require_user)):
    payload = update.model_dump(exclude_none=True)
    if not payload:
        raise HTTPException(status_code=400, detail="No document fields were provided.")
    if "filename" in payload:
        filename = payload["filename"].strip()
        if not filename or filename in {".", ".."} or "/" in filename or "\\" in filename or "\x00" in filename:
            raise HTTPException(status_code=400, detail="Filename must be a plain file name.")
        payload["filename"] = filename
    if "folder_path" in payload:
        payload["folder_path"] = _normalize_folder_path(payload["folder_path"])
    result = await _update_document_fields(request, document_id, user_id, payload)
    if isinstance(payload.get("metadata"), dict):
        meta_text = _extract_searchable_meta_text(payload["metadata"])
        if len(meta_text) >= 20:
            await _upsert_d1_document_text(
                request,
                user_id,
                document_id,
                str(result["document"].get("filename") or document_id),
                meta_text,
            )
    await _audit(request, user_id, "update", document_id, result["document"].get("filename"), {"fields": sorted(payload.keys())})
    return result


async def _update_document_fields(request: Request, document_id: str, user_id: str, payload: dict):
    base = _base(request)
    token = _token_from_request(request)
    query = f"id=eq.{quote(document_id, safe='')}&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null"
    status, rows = await _fetch(
        request, f"{base}/rest/v1/doka_documents?select=*&{query}",
        method="PATCH",
        headers={**_supabase_headers(request, token, "application/json"), "Prefer": "return=representation"},
        body=json.dumps(payload),
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Document update failed ({status}).")
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=404, detail="Document not found.")
    return {"document": rows[0]}


@app.delete("/api/documents/{document_id}")
async def trash_document(request: Request, document_id: str, user_id: str = Depends(require_user)):
    result = await _update_document_fields(
        request, document_id, user_id, {"deleted_at": datetime.now(timezone.utc).isoformat()}
    )
    await _audit(request, user_id, "trash", document_id, result["document"].get("filename"))
    return result


@app.post("/api/documents/{document_id}/restore")
async def restore_document(request: Request, document_id: str, user_id: str = Depends(require_user)):
    base = _base(request)
    token = _token_from_request(request)
    query = f"id=eq.{quote(document_id, safe='')}&owner_id=eq.{quote(user_id, safe='')}&deleted_at=not.is.null"
    status, rows = await _fetch(
        request, f"{base}/rest/v1/doka_documents?select=*&{query}",
        method="PATCH",
        headers={**_supabase_headers(request, token, "application/json"), "Prefer": "return=representation"},
        body=json.dumps({"deleted_at": None}),
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Document restore failed ({status}).")
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=404, detail="Trashed document not found.")
    await _audit(request, user_id, "restore", document_id, rows[0].get("filename"))
    return {"document": rows[0]}


@app.delete("/api/documents/{document_id}/permanent")
async def permanently_delete_document(request: Request, document_id: str, user_id: str = Depends(require_user)):
    """Permanently remove a trashed document and all stored versions."""
    base = _base(request)
    token = _token_from_request(request)
    encoded_id = quote(document_id, safe="")
    owner = quote(user_id, safe="")
    query = f"select=id,object_key,filename,storage_provider&id=eq.{encoded_id}&owner_id=eq.{owner}&deleted_at=not.is.null"
    status, rows = await _fetch(
        request, f"{base}/rest/v1/doka_documents?{query}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Trashed document lookup failed ({status}).")
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=404, detail="Trashed document not found.")
    document = rows[0]

    version_query = f"select=object_key,storage_provider&document_id=eq.{encoded_id}"
    version_status, versions = await _fetch(
        request, f"{base}/rest/v1/doka_document_versions?{version_query}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    if version_status >= 300:
        raise HTTPException(status_code=503, detail=f"Document version lookup failed ({version_status}).")

    objects = {(str(document.get("storage_provider") or "supabase"), str(document["object_key"]))}
    if isinstance(versions, list):
        objects.update(
            (str(row.get("storage_provider") or "supabase"), str(row["object_key"]))
            for row in versions
            if row.get("object_key")
        )

    router = build_storage_router(request, token, _storage_fetcher)
    for provider_name, object_key in sorted(objects):
        if provider_name == "mock":
            raise HTTPException(status_code=503, detail="Stored file cleanup is not available for the configured storage provider.")
        provider = _provider_for(router, provider_name)
        try:
            await provider.delete(StorageObjectRef(provider_name, object_key, user_id))
        except (RuntimeError, ValueError, NotImplementedError) as exc:
            raise HTTPException(
                status_code=503,
                detail="Stored file cleanup failed; document metadata was retained.",
            ) from exc

    delete_query = f"id=eq.{encoded_id}&owner_id=eq.{owner}&deleted_at=not.is.null"
    metadata_status, deleted = await _fetch(
        request, f"{base}/rest/v1/doka_documents?{delete_query}", method="DELETE",
        headers={**_supabase_headers(request, token), "Prefer": "return=representation"},
    )
    if metadata_status >= 300 or not isinstance(deleted, list) or not deleted:
        raise HTTPException(status_code=503, detail=f"Document metadata deletion failed ({metadata_status}); retry cleanup if needed.")

    await _delete_d1_document_chunks(request, user_id, document_id)
    await _audit(
        request, user_id, "permanent_delete", None, document.get("filename"),
        {"document_id": document_id, "deleted_version_objects": len(objects) - 1},
    )
    return {"deleted": True, "document_id": document_id, "objects_deleted": len(objects)}


class DocChatRequest(BaseModel):
    document_ids: list[str] = Field(default_factory=list, max_length=25)
    question: str = Field(min_length=1, max_length=2000)
    context_text: str | None = Field(default=None, max_length=12000)


class DocumentTextIndexRequest(BaseModel):
    text: str = Field(min_length=1, max_length=100000)
    summary: str | None = Field(default=None, max_length=2000)


class BrainTeachContextRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    mode: str = Field(default="auto", pattern=r"^(auto|rule|note)$")
    key: str | None = Field(default=None, max_length=120)
    title: str | None = Field(default=None, max_length=200)


class ReceiptExtractRequest(BaseModel):
    receipt_text: str | None = Field(default=None, max_length=12000)


class BatchTagRequest(BaseModel):
    document_ids: list[str] = Field(min_length=1, max_length=20)


class CommentCreateRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    mentions: list[str] = Field(default_factory=list, max_length=20)
    parent_id: str | None = Field(default=None, max_length=64)


class CommentUpdateRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    mentions: list[str] = Field(default_factory=list, max_length=20)


class ShareCreateRequest(BaseModel):
    document_id: str = Field(min_length=1, max_length=64)
    expires_at: str | None = None
    expires_seconds: int = Field(default=3600, ge=60, le=3600)


async def _ensure_d1_collaboration_tables(db: D1Database) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS doka_doc_comments ("
        "id TEXT PRIMARY KEY, document_id TEXT NOT NULL, owner_id TEXT NOT NULL, "
        "username TEXT NOT NULL, content TEXT NOT NULL, mentions_json TEXT NOT NULL, "
        "parent_id TEXT, created_at TEXT NOT NULL, updated_at TEXT)"
    )
    await db.execute(
        "CREATE TABLE IF NOT EXISTS doka_doc_shares ("
        "id TEXT PRIMARY KEY, document_id TEXT NOT NULL, owner_id TEXT NOT NULL, "
        "url TEXT NOT NULL, expires_at TEXT NOT NULL, created_at TEXT NOT NULL, "
        "access_count INTEGER NOT NULL DEFAULT 0)"
    )


async def _ensure_d1_brain_tables(db: D1Database) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS doka_brain_soul_context ("
        "id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, context_key TEXT NOT NULL, "
        "context_value TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
    )
    await db.execute(
        "CREATE TABLE IF NOT EXISTS doka_brain_notes ("
        "id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, title TEXT NOT NULL, "
        "content TEXT NOT NULL, created_at TEXT NOT NULL)"
    )


async def _ensure_d1_doc_index_table(db: D1Database) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS doka_document_chunks ("
        "id TEXT PRIMARY KEY, document_id TEXT NOT NULL, owner_id TEXT NOT NULL, "
        "filename TEXT NOT NULL, chunk_index INTEGER NOT NULL, content TEXT NOT NULL, "
        "updated_at TEXT NOT NULL)"
    )


def _chunk_doc_text(text: str, *, chunk_size: int = 900, overlap: int = 120, max_chunks: int = 24) -> list[str]:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return []
    chunks: list[str] = []
    step = max(200, chunk_size - overlap)
    start = 0
    while start < len(clean) and len(chunks) < max_chunks:
        piece = clean[start : start + chunk_size].strip()
        if piece:
            chunks.append(piece)
        if start + chunk_size >= len(clean):
            break
        start += step
    return chunks


def _extract_searchable_meta_text(meta: dict | None) -> str:
    if not isinstance(meta, dict) or not meta:
        return ""
    parts: list[str] = []
    for key in ("summary", "text_summary", "ocr_text", "extracted_text", "text", "ocr_text_preview"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    if meta.get("category"):
        parts.append(f"Category: {meta['category']}")
    if isinstance(meta.get("ai_tags"), list) and meta["ai_tags"]:
        parts.append("Tags: " + ", ".join(str(t) for t in meta["ai_tags"][:12]))
    combined = "\n".join(parts).strip()
    if combined:
        return combined[:6000]
    return json.dumps(meta, ensure_ascii=False)[:1500]


async def _upsert_d1_document_text(
    request: Request,
    user_id: str,
    document_id: str,
    filename: str,
    raw_text: str,
) -> int:
    chunks = _chunk_doc_text(raw_text)
    if not chunks:
        return 0
    try:
        db = D1Database.from_request(request)
        await _ensure_d1_doc_index_table(db)
        await db.execute(
            "DELETE FROM doka_document_chunks WHERE owner_id = ? AND document_id = ?",
            (user_id, document_id),
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        for idx, chunk in enumerate(chunks):
            await db.execute(
                "INSERT INTO doka_document_chunks (id, document_id, owner_id, filename, chunk_index, content, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"{document_id}:{idx}", document_id, user_id, filename[:255], idx, chunk, now_iso),
            )
        return len(chunks)
    except Exception:
        return 0


async def _delete_d1_document_chunks(request: Request, user_id: str, document_id: str) -> None:
    try:
        db = D1Database.from_request(request)
        await _ensure_d1_doc_index_table(db)
        await db.execute(
            "DELETE FROM doka_document_chunks WHERE owner_id = ? AND document_id = ?",
            (user_id, document_id),
        )
    except Exception:
        logger.debug("Suppressed non-critical exception", exc_info=True)


async def _search_d1_document_chunks(
    request: Request,
    user_id: str,
    *,
    terms: list[str],
    document_ids: list[str] | None = None,
    limit: int = 12,
) -> list[dict]:
    try:
        db = D1Database.from_request(request)
        await _ensure_d1_doc_index_table(db)
        sql = "SELECT document_id, filename, chunk_index, content, updated_at FROM doka_document_chunks WHERE owner_id = ?"
        params: list[Any] = [user_id]
        clean_ids = [str(i).strip() for i in (document_ids or []) if str(i).strip()][:25]
        if clean_ids:
            placeholders = ", ".join("?" for _ in clean_ids)
            sql += f" AND document_id IN ({placeholders})"
            params.extend(clean_ids)
        clean_terms = [t for t in terms if len(t) >= 2][:6]
        if clean_terms:
            like_clauses = " OR ".join("lower(content) LIKE ? OR lower(filename) LIKE ?" for _ in clean_terms)
            sql += f" AND ({like_clauses})"
            for t in clean_terms:
                pat = f"%{t.lower()}%"
                params.extend([pat, pat])
        sql += " ORDER BY updated_at DESC, chunk_index ASC LIMIT ?"
        params.append(max(1, min(limit * 3, 90)))
        rows = await db.all(sql, tuple(params))
        scored: list[tuple[int, dict]] = []
        for row in rows:
            content_low = f"{row.get('filename', '')} {row.get('content', '')}".lower()
            score = sum(content_low.count(t.lower()) for t in clean_terms) if clean_terms else 1
            scored.append((score, dict(row)))
        scored.sort(key=lambda pair: (pair[0], -int(pair[1].get("chunk_index", 0))), reverse=True)
        return [item for _score, item in scored[:limit]]
    except Exception:
        return []


def _is_doka_teach_command(text: str) -> bool:
    return bool(re.match(r"^(?:/teach|remember(?:\s+that)?|မှတ်ထားပါ|မှတ်ထား)\s*[:：\-]?\s*", (text or "").strip(), re.IGNORECASE))


def _parse_doka_teach(text: str, mode: str = "auto", key: str | None = None, title: str | None = None) -> dict[str, str]:
    cleaned = re.sub(
        r"^(?:/teach|remember(?:\s+that)?|မှတ်ထားပါ|မှတ်ထား)\s*[:：\-]?\s*",
        "",
        (text or "").strip(),
        count=1,
        flags=re.IGNORECASE,
    ).strip() or (text or "").strip()
    explicit_key = (key or "").strip()
    if mode == "note":
        return {"target": "note", "title": (title or "").strip() or cleaned.splitlines()[0][:100], "content": cleaned}
    kv_key: str | None = None
    kv_val: str | None = None
    sep_indices = [i for i in (cleaned.find("="), cleaned.find(":")) if i != -1]
    if sep_indices:
        sep = min(sep_indices)
        candidate_key = cleaned[:sep].strip()
        candidate_val = cleaned[sep + 1 :].strip()
        if (
            2 <= len(candidate_key) <= 40
            and candidate_val
            and all(ch.isalnum() or ch in "_.- " for ch in candidate_key)
        ):
            kv_key = candidate_key
            kv_val = candidate_val
    if explicit_key or mode == "rule" or (kv_key is not None and kv_val is not None):
        raw_k = explicit_key or (kv_key if kv_key is not None else cleaned[:40])
        val = kv_val if (kv_val is not None and not explicit_key) else cleaned
        slug = re.sub(r"[^a-z0-9]+", "_", raw_k.lower()).strip("_") or "user_rule"
        return {"target": "rule", "key": slug[:120], "value": val[:4000]}
    lowered = cleaned.lower()
    if lowered.startswith(("always ", "never ", "prefer ", "respond ", "use ")) or "အမြဲ" in cleaned:
        return {"target": "rule", "key": f"taught_{uuid4().hex[:6]}", "value": cleaned[:4000]}
    return {"target": "note", "title": (title or "").strip() or cleaned.splitlines()[0][:100], "content": cleaned}


async def _teach_doka_brain(
    request: Request,
    user_id: str,
    *,
    text: str,
    mode: str = "auto",
    key: str | None = None,
    title: str | None = None,
) -> dict:
    db = D1Database.from_request(request)
    await _ensure_d1_brain_tables(db)
    parsed = _parse_doka_teach(text, mode=mode, key=key, title=title)
    now_iso = datetime.now(timezone.utc).isoformat()
    if parsed["target"] == "rule":
        existing = await db.all(
            "SELECT id FROM doka_brain_soul_context WHERE owner_id = ? AND context_key = ? LIMIT 1",
            (user_id, parsed["key"]),
        )
        if existing:
            await db.execute(
                "UPDATE doka_brain_soul_context SET context_value = ?, updated_at = ? WHERE id = ?",
                (parsed["value"], now_iso, existing[0]["id"]),
            )
            row_id = existing[0]["id"]
        else:
            row_id = f"soul_{uuid4().hex[:12]}"
            await db.execute(
                "INSERT INTO doka_brain_soul_context (id, owner_id, context_key, context_value, description, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (row_id, user_id, parsed["key"], parsed["value"], "Taught via Smart Ingest Chat", now_iso),
            )
        return {
            "saved_as": "rule",
            "id": row_id,
            "key": parsed["key"],
            "value": parsed["value"],
            "message": f"Saved permanent Doka Brain rule '{parsed['key']}': {parsed['value']}",
        }

    note_id = f"dnote_{uuid4().hex[:12]}"
    await db.execute(
        "INSERT INTO doka_brain_notes (id, owner_id, title, content, created_at) VALUES (?, ?, ?, ?, ?)",
        (note_id, user_id, parsed["title"][:200], parsed["content"][:4000], now_iso),
    )
    return {
        "saved_as": "note",
        "id": note_id,
        "title": parsed["title"],
        "message": f"Saved permanent Doka Brain memory '{parsed['title']}'.",
    }


async def _load_doka_brain_prefix(request: Request, user_id: str, question: str) -> str:
    try:
        db = D1Database.from_request(request)
    except Exception:
        return ""
    try:
        await _ensure_d1_brain_tables(db)
        rules = await db.all(
            "SELECT context_key, context_value FROM doka_brain_soul_context WHERE owner_id = ? ORDER BY updated_at DESC LIMIT 8",
            (user_id,),
        )
        notes = await db.all(
            "SELECT id, title, content FROM doka_brain_notes WHERE owner_id = ? ORDER BY created_at DESC LIMIT 12",
            (user_id,),
        )
    except Exception:
        return ""

    parts: list[str] = []
    if rules:
        parts.append("=== DOKA BRAIN SOUL RULES ===")
        for r in rules:
            parts.append(f"- {r.get('context_key')}: {str(r.get('context_value') or '')[:240]}")
    if notes:
        q_terms = [t for t in (question or "").lower().split() if len(t) >= 2][:6]
        matched = []
        for n in notes:
            blob = f"{n.get('title', '')} {n.get('content', '')}".lower()
            score = sum(1 for t in q_terms if t in blob) if q_terms else 1
            matched.append((score, n))
        matched.sort(key=lambda pair: pair[0], reverse=True)
        parts.append("=== SAVED BRAIN MEMORIES ===")
        for _, n in matched[:4]:
            parts.append(f"- [{n.get('id')}] {n.get('title')}: {str(n.get('content') or '')[:300]}")
    return ("\n".join(parts))[:1200]


async def _get_owned_doc(request: Request, document_id: str, user_id: str) -> dict:
    base = _base(request)
    token = _token_from_request(request)
    query = (
        f"select=id,owner_id,filename,content_type,size_bytes,folder_path,status,metadata,object_key,storage_provider,storage_status"
        f"&id=eq.{quote(document_id, safe='')}&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null&limit=1"
    )
    status, rows = await _fetch(
        request,
        f"{base}/rest/v1/doka_documents?{query}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Document lookup failed ({status}).")
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=404, detail="Document not found.")
    return rows[0]


@app.get("/api/ai/usage")
async def worker_ai_usage(request: Request, user_id: str = Depends(require_user)):
    _ = user_id
    return get_worker_ai_usage(lambda k, d="": _env(request, k, d))


@app.get("/api/docs/chat/status")
async def docs_chat_status(request: Request, user_id: str = Depends(require_user)):
    _ = user_id
    usage = get_worker_ai_usage(lambda k, d="": _env(request, k, d))
    return {
        "available": bool(usage["active_chain"]),
        "chat_available": bool(usage["active_chain"]),
        "active_chain": usage["active_chain"],
        "edition": "cloud-api-free",
    }


@app.get("/api/brain-soul/context")
async def get_brain_soul_context(request: Request, user_id: str = Depends(require_user)):
    db = D1Database.from_request(request)
    await _ensure_d1_brain_tables(db)
    rules = await db.all(
        "SELECT id, context_key, context_value, description, updated_at FROM doka_brain_soul_context WHERE owner_id = ? ORDER BY updated_at DESC LIMIT 20",
        (user_id,),
    )
    notes = await db.all(
        "SELECT id, title, content, created_at FROM doka_brain_notes WHERE owner_id = ? ORDER BY created_at DESC LIMIT 20",
        (user_id,),
    )
    return {
        "rules": [
            {
                "id": r.get("id"),
                "key": r.get("context_key"),
                "value": r.get("context_value"),
                "description": r.get("description"),
                "updated_at": r.get("updated_at"),
            }
            for r in rules
        ],
        "notes": notes,
        "total": len(rules) + len(notes),
    }


@app.post("/api/brain-soul/context", status_code=201)
async def upsert_brain_soul_context(
    request: Request,
    payload: BrainTeachContextRequest,
    user_id: str = Depends(require_user),
):
    return await _teach_doka_brain(
        request,
        user_id,
        text=payload.text,
        mode=payload.mode,
        key=payload.key,
        title=payload.title,
    )


@app.post("/api/documents/{document_id}/index-text")
async def index_document_text(
    request: Request,
    document_id: str,
    payload: DocumentTextIndexRequest,
    user_id: str = Depends(require_user),
):
    doc = await _get_owned_doc(request, document_id, user_id)
    filename = str(doc.get("filename") or document_id)
    raw_text = f"{payload.summary.strip()}\n{payload.text.strip()}".strip() if payload.summary else payload.text.strip()
    chunk_count = await _upsert_d1_document_text(request, user_id, document_id, filename, raw_text)
    meta = dict(doc.get("metadata") or {}) if isinstance(doc.get("metadata"), dict) else {}
    meta["ocr_text_preview"] = re.sub(r"\s+", " ", raw_text)[:1200]
    meta["indexed_chunks"] = chunk_count
    if payload.summary:
        meta["summary"] = payload.summary.strip()[:500]
    await _update_document_fields(request, document_id, user_id, {"metadata": meta})
    await _audit(request, user_id, "index_text", document_id, filename, {"chunks": chunk_count, "chars": len(raw_text)})
    return {"document_id": document_id, "filename": filename, "indexed_chunks": chunk_count, "chars": len(raw_text)}


@app.post("/api/docs/chat")
async def docs_chat(request: Request, payload: DocChatRequest, user_id: str = Depends(require_user)):
    if _is_doka_teach_command(payload.question):
        taught = await _teach_doka_brain(request, user_id, text=payload.question)
        return {
            "answer": taught["message"],
            "sources": [],
            "provider": "brain-teach",
            "method": "brain-teach",
            "taught": taught,
        }

    base = _base(request)
    token = _token_from_request(request)
    query = (
        f"select=id,filename,content_type,size_bytes,folder_path,status,metadata"
        f"&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null&order=created_at.desc&limit=100"
    )
    status, rows = await _fetch(
        request,
        f"{base}/rest/v1/doka_documents?{query}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    docs = rows if status < 300 and isinstance(rows, list) else []
    q_terms = [t for t in payload.question.lower().split() if len(t) >= 2][:8]
    matched_chunks = await _search_d1_document_chunks(
        request,
        user_id,
        terms=q_terms,
        document_ids=payload.document_ids or None,
        limit=12,
    )
    chunks_by_doc: dict[str, list[dict]] = {}
    for ch in matched_chunks:
        chunks_by_doc.setdefault(str(ch.get("document_id")), []).append(ch)

    if payload.document_ids:
        wanted = set(payload.document_ids)
        docs = [d for d in docs if str(d.get("id")) in wanted] or docs[:12]
    elif q_terms:
        docs = sorted(
            docs,
            key=lambda d: (
                len(chunks_by_doc.get(str(d.get("id")), [])) * 3
                + sum(
                    1
                    for t in q_terms
                    if t in f"{d.get('filename', '')} {d.get('folder_path', '')} {_extract_searchable_meta_text(d.get('metadata'))}".lower()
                )
            ),
            reverse=True,
        )[:12]
    else:
        docs = docs[:12]

    doc_lines = []
    sources = []
    seen_doc_ids: set[str] = set()
    for d in docs:
        doc_id = str(d.get("id"))
        seen_doc_ids.add(doc_id)
        meta = d.get("metadata") if isinstance(d.get("metadata"), dict) else {}
        doc_chunks = chunks_by_doc.get(doc_id, [])
        chunk_text = "\n  Excerpt: ".join(str(c.get("content") or "")[:900] for c in doc_chunks[:3])
        meta_text = _extract_searchable_meta_text(meta)[:1200]
        summary = (
            f"id={doc_id} | file={d.get('filename')} | folder={d.get('folder_path','/')} "
            f"| type={d.get('content_type')} | status={d.get('status')} "
            f"| extracted_info={chunk_text or meta_text}"
        )
        doc_lines.append(summary)
        sources.append({
            "id": d.get("id"),
            "filename": d.get("filename"),
            "folder_path": d.get("folder_path", "/"),
            "chunk_index": doc_chunks[0].get("chunk_index") if doc_chunks else None,
            "matched_excerpt": str(doc_chunks[0].get("content") or "")[:240] if doc_chunks else meta_text[:240],
        })

    for ch in matched_chunks:
        cid = str(ch.get("document_id"))
        if cid not in seen_doc_ids:
            seen_doc_ids.add(cid)
            excerpt = str(ch.get("content") or "")
            doc_lines.append(f"id={cid} | file={ch.get('filename')} | indexed_chunk={excerpt[:900]}")
            sources.append({
                "id": cid,
                "filename": ch.get("filename"),
                "folder_path": "/",
                "chunk_index": ch.get("chunk_index"),
                "matched_excerpt": excerpt[:240],
            })

    brain_prefix = await _load_doka_brain_prefix(request, user_id, payload.question)
    extra_ctx = f"\nUser-supplied text/excerpt:\n{payload.context_text.strip()}" if payload.context_text else ""
    docs_block = "\n".join(doc_lines) if doc_lines else "No stored cloud documents matched yet."
    system_prompt = (
        (brain_prefix + "\n\n" if brain_prefix else "")
        + "You are Doka AI DMS assistant. Answer clearly in the user's language (English or Burmese) "
        + "using active Brain Soul rules, saved Brain memories, and the supplied cloud document excerpts. Cite matching filenames clearly. "
        + "If the context does not contain a specific detail, state honestly what is present and what is missing."
    )
    user_prompt = f"Cloud Documents:\n{docs_block}{extra_ctx}\n\nQuestion: {payload.question.strip()}"
    try:
        answer, provider = await call_free_ai_text(
            lambda k, d="": _env(request, k, d),
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=900,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "answer": answer,
        "sources": sources,
        "provider": provider,
        "method": "free-ai-worker",
        "brain_active": bool(brain_prefix),
        "chunks_matched": len(matched_chunks),
    }


@app.post("/api/documents/{document_id}/extract-receipt")
async def extract_receipt_endpoint(request: Request, document_id: str, user_id: str = Depends(require_user)):
    raw_body = await request.body()
    receipt_text = ""
    if raw_body:
        try:
            body_obj = json.loads(raw_body)
            if isinstance(body_obj, dict):
                receipt_text = str(body_obj.get("receipt_text") or "").strip()[:12000]
        except ValueError:
            logger.debug("Suppressed non-critical exception", exc_info=True)

    doc = None
    if document_id != "standalone":
        doc = await _get_owned_doc(request, document_id, user_id)

    doc_desc = (
        f"Filename: {doc.get('filename')}\nContent-Type: {doc.get('content_type')}\nMetadata: {json.dumps(doc.get('metadata') or {})}"
        if doc
        else "Standalone receipt text upload"
    )
    prompt_body = receipt_text or doc_desc
    system_prompt = (
        "Extract invoice/receipt fields from the provided document info. Respond ONLY with valid JSON: "
        '{"vendor":"string","total_amount":0,"currency":"MMK|USD","tax_amount":0,"date":"YYYY-MM-DD","category":"string","confidence":0.0}'
    )
    try:
        raw_out, provider = await call_free_ai_text(
            lambda k, d="": _env(request, k, d),
            system_prompt=system_prompt,
            user_prompt=prompt_body,
            max_tokens=450,
            temperature=0.1,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    parsed = extract_json_object(raw_out) or {}
    extracted = {
        "vendor": str(parsed.get("vendor") or (doc.get("filename") if doc else "Unknown Vendor"))[:160],
        "total_amount": parsed.get("total_amount") if isinstance(parsed.get("total_amount"), (int, float)) else 0,
        "currency": str(parsed.get("currency") or "MMK")[:10],
        "tax_amount": parsed.get("tax_amount") if isinstance(parsed.get("tax_amount"), (int, float)) else 0,
        "date": str(parsed.get("date") or datetime.now(timezone.utc).date().isoformat())[:20],
        "category": str(parsed.get("category") or "Expense & Receipt")[:80],
        "confidence": float(parsed.get("confidence")) if isinstance(parsed.get("confidence"), (int, float)) else 0.8,
        "provider": provider,
    }
    if doc:
        receipt_summary = f"Vendor: {extracted['vendor']} | Total: {extracted['total_amount']} {extracted['currency']} | Date: {extracted['date']} | Category: {extracted['category']}"
        await _upsert_d1_document_text(
            request,
            user_id,
            document_id,
            str(doc.get("filename") or document_id),
            f"{receipt_summary}\n{receipt_text}".strip(),
        )
        await _audit(request, user_id, "extract_receipt", document_id, doc.get("filename"), {"provider": provider})
    return {"extracted_data": extracted, "provider": provider}


@app.post("/api/tags/auto-tag/{document_id}")
async def auto_tag_document(request: Request, document_id: str, user_id: str = Depends(require_user)):
    doc = await _get_owned_doc(request, document_id, user_id)
    meta = dict(doc.get("metadata") or {}) if isinstance(doc.get("metadata"), dict) else {}
    system_prompt = (
        "Generate 3 to 5 concise lowercase tags and 1 category for an enterprise document. "
        'Respond ONLY with JSON: {"category":"...","tags":["tag1","tag2","tag3"]}'
    )
    user_prompt = (
        f"Filename: {doc.get('filename')}\nFolder: {doc.get('folder_path','/')}\n"
        f"Content-Type: {doc.get('content_type')}\nExisting Metadata: {json.dumps(meta)}"
    )
    try:
        raw_out, provider = await call_free_ai_text(
            lambda k, d="": _env(request, k, d),
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=300,
            temperature=0.2,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    parsed = extract_json_object(raw_out) or {}
    tags = [str(t).strip()[:40] for t in (parsed.get("tags") or []) if str(t).strip()][:6]
    category = str(parsed.get("category") or meta.get("category") or "General Document")[:80]
    if not tags:
        tags = [category.lower().replace(" ", "-"), "cloud-dms"]
    meta["ai_tags"] = tags
    meta["category"] = category
    meta["ai_tag_provider"] = provider
    await _update_document_fields(request, document_id, user_id, {"metadata": meta})
    await _audit(request, user_id, "auto_tag", document_id, doc.get("filename"), {"tags": tags, "provider": provider})
    return {"document_id": document_id, "tags": tags, "category": category, "provider": provider}


@app.post("/api/tags/batch-tag")
async def batch_auto_tag(request: Request, payload: BatchTagRequest, user_id: str = Depends(require_user)):
    results = []
    for doc_id in payload.document_ids[:10]:
        try:
            res = await auto_tag_document(request, doc_id, user_id)
            results.append({"document_id": doc_id, "status": "tagged", **res})
        except HTTPException as exc:
            results.append({"document_id": doc_id, "status": "error", "detail": exc.detail})
    return {"results": results}


@app.get("/api/audit-trail")
async def list_audit_trail_compat(
    request: Request,
    document_id: str | None = Query(default=None, max_length=64),
    user_id: str = Depends(require_user),
):
    base = _base(request)
    token = _token_from_request(request)
    filters = [
        "select=id,document_id,action,filename,metadata,created_at",
        f"owner_id=eq.{quote(user_id, safe='')}",
        "order=created_at.desc",
        "limit=100",
    ]
    if document_id:
        filters.append(f"document_id=eq.{quote(document_id, safe='')}")
    status, rows = await _fetch(
        request,
        f"{base}/rest/v1/doka_audit_events?{'&'.join(filters)}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Audit trail lookup failed ({status}).")
    out = []
    for row in (rows if isinstance(rows, list) else []):
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        out.append({
            "id": str(row.get("id")),
            "timestamp": row.get("created_at"),
            "userId": user_id,
            "username": str(meta.get("user") or "Authenticated Owner"),
            "action": str(row.get("action") or "event"),
            "entityType": "document" if row.get("document_id") else "system",
            "entityId": str(row.get("document_id") or ""),
            "entityName": str(row.get("filename") or "Workspace Event"),
            "details": json.dumps(meta, ensure_ascii=False) if meta else str(row.get("action") or ""),
            "ipAddress": str(meta.get("ip") or "cloud-edge"),
            "userAgent": "Doka-Cloud-Worker",
            "severity": "warning" if "delete" in str(row.get("action") or "") else "info",
        })
    return out


@app.get("/api/audit/logs")
async def list_audit_logs_compat(
    request: Request,
    action: str | None = Query(default=None, max_length=64),
    user_id: str = Depends(require_user),
):
    rows = await list_audit_trail_compat(request, None, user_id)
    if action and action != "all":
        rows = [r for r in rows if str(r.get("action", "")).lower() == action.lower()]
    items = [
        {
            "id": idx + 1,
            "timestamp": r.get("timestamp"),
            "username": r.get("username"),
            "action": r.get("action"),
            "document_id": r.get("entityId") or None,
            "details": r.get("details"),
            "ip_address": r.get("ipAddress"),
        }
        for idx, r in enumerate(rows)
    ]
    return {"items": items}


@app.get("/api/search/semantic")
async def semantic_search_compat(
    request: Request,
    q: str = Query(default="", max_length=500),
    user_id: str = Depends(require_user),
):
    base = _base(request)
    token = _token_from_request(request)
    query_str = (
        f"select=id,filename,content_type,size_bytes,folder_path,status,metadata,created_at"
        f"&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null&order=created_at.desc&limit=200"
    )
    status, rows = await _fetch(
        request,
        f"{base}/rest/v1/doka_documents?{query_str}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    docs = rows if status < 300 and isinstance(rows, list) else []
    q_low = q.strip().lower()
    terms = [t for t in re.split(r"\s+", q_low) if t]
    chunk_hits = await _search_d1_document_chunks(request, user_id, terms=terms, limit=40)
    chunks_by_doc: dict[str, dict] = {}
    for ch in chunk_hits:
        doc_key = str(ch.get("document_id"))
        if doc_key not in chunks_by_doc:
            chunks_by_doc[doc_key] = ch

    scored: dict[str, dict] = {}
    for d in docs:
        doc_key = str(d.get("id"))
        meta_text = _extract_searchable_meta_text(d.get("metadata"))
        chunk_row = chunks_by_doc.get(doc_key)
        chunk_text = str(chunk_row.get("content") or "") if chunk_row else ""
        hay = f"{d.get('filename','')} {d.get('folder_path','')} {meta_text} {chunk_text}".lower()
        hits = sum(1 for t in terms if t in hay)
        phrase_bonus = 0.2 if q_low and q_low in hay else 0.0
        if not terms or hits > 0 or chunk_row:
            scored[doc_key] = {
                "id": d.get("id"),
                "filename": d.get("filename"),
                "folder_path": d.get("folder_path", "/"),
                "status": d.get("status"),
                "score": round(min(0.99, 0.40 + 0.14 * max(hits, 1 if chunk_row else 0) + phrase_bonus), 2) if terms else 0.9,
                "snippet": chunk_text[:220] if chunk_text else meta_text[:220],
            }

    for doc_key, ch in chunks_by_doc.items():
        if doc_key in scored:
            continue
        content = str(ch.get("content") or "")
        hay = f"{ch.get('filename', '')} {content}".lower()
        hits = sum(1 for t in terms if t in hay)
        scored[doc_key] = {
            "id": ch.get("document_id"),
            "filename": ch.get("filename"),
            "folder_path": "/",
            "status": "active",
            "score": round(min(0.99, 0.45 + 0.15 * max(hits, 1)), 2) if terms else 0.85,
            "snippet": content[:220],
        }

    ranked = sorted(scored.values(), key=lambda x: x["score"], reverse=True)
    return {"results": ranked[:25], "query": q, "total": len(ranked), "indexed_chunk_hits": len(chunk_hits)}


@app.get("/api/admin/roles")
async def admin_roles_list(user_id: str = Depends(require_user)):
    _ = user_id
    return {
        "roles": [
            {"id": 1, "name": "Owner", "description": "Full vault & free AI management privileges", "is_system": True, "permissions": []},
            {"id": 2, "name": "Compliance Reviewer", "description": "Inspect audit logs and approve cloud documents", "is_system": True, "permissions": []},
            {"id": 3, "name": "Vault Viewer", "description": "Read-only document preview access", "is_system": True, "permissions": []},
        ]
    }


@app.get("/api/admin/permissions")
async def admin_permissions_list(user_id: str = Depends(require_user)):
    _ = user_id
    return {
        "permissions": [
            {"id": 1, "name": "read_documents", "description": "View and preview cloud documents", "resource": "documents", "action": "read"},
            {"id": 2, "name": "upload_documents", "description": "Upload new documents to Supabase/B2 vault", "resource": "documents", "action": "create"},
            {"id": 3, "name": "delete_documents", "description": "Trash or purge cloud documents", "resource": "documents", "action": "delete"},
            {"id": 4, "name": "ai_chat_extract", "description": "Run Free-Tier Gemini/OpenRouter Q&A and Receipt Extraction", "resource": "ai", "action": "execute"},
        ]
    }


@app.get("/api/rules")
async def list_worker_rules(user_id: str = Depends(require_user)):
    _ = user_id
    return {
        "rules": [
            {"id": "rule-free-ocr", "name": "Auto-Tag Uploaded Receipts & PDFs", "condition": "content_type includes pdf or image", "action": "auto_tag_gemini_free", "enabled": True},
            {"id": "rule-pii-mask", "name": "Myanmar NRC PII Redaction Gate", "condition": "detect NRC/phone/card", "action": "mask_before_export", "enabled": True},
        ]
    }


@app.get("/api/templates")
async def list_worker_templates(user_id: str = Depends(require_user)):
    _ = user_id
    return {
        "templates": [
            {"id": "tpl-kyc", "name": "Myanmar KYC Verification Pack", "category": "Identity", "fields": ["NRC", "Full Name", "Issue Date"]},
            {"id": "tpl-invoice", "name": "Commercial Tax Invoice Extract", "category": "Finance", "fields": ["Vendor", "Tax", "Total MMK/USD"]},
        ]
    }


@app.get("/api/admin/stats")
async def admin_stats(request: Request, user_id: str = Depends(require_user)):
    base = _base(request)
    token = _token_from_request(request)
    query = (
        f"select=id,status,metadata,size_bytes,created_at"
        f"&owner_id=eq.{quote(user_id, safe='')}&deleted_at=is.null&limit=500"
    )
    status, rows = await _fetch(
        request,
        f"{base}/rest/v1/doka_documents?{query}",
        headers={**_supabase_headers(request, token), "Accept": "application/json"},
    )
    if status >= 300:
        raise HTTPException(status_code=503, detail=f"Stats lookup failed ({status}).")
    docs = rows if isinstance(rows, list) else []
    status_dist: dict[str, int] = {}
    cat_dist: dict[str, int] = {}
    for d in docs:
        st_name = str(d.get("status") or "active")
        status_dist[st_name] = status_dist.get(st_name, 0) + 1
        meta = d.get("metadata") if isinstance(d.get("metadata"), dict) else {}
        cat = str(meta.get("category") or "Uncategorized")
        cat_dist[cat] = cat_dist.get(cat, 0) + 1
    return {
        "documents": {
            "total": len(docs),
            "pending_review": status_dist.get("review", 0),
            "approved_today": status_dist.get("active", 0),
            "rejected_today": status_dist.get("quarantined", 0),
            "duplicates": 0,
            "suspicious": status_dist.get("quarantined", 0),
            "failed": 0,
            "category_distribution": cat_dist,
            "status_distribution": status_dist,
        },
        "users": {"total": 1, "active": 1},
        "sops": {"total": 0, "overdue": 0},
        "reminders": {"upcoming": 0},
    }


@app.get("/api/monitoring/health")
async def monitoring_health(request: Request, user_id: str = Depends(require_user)):
    _ = user_id
    usage = get_worker_ai_usage(lambda k, d="": _env(request, k, d))
    return {
        "status": "healthy",
        "edition": "cloudflare-worker",
        "database": "d1+supabase",
        "ai_active_providers": usage["active_chain"],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/monitoring/services")
async def monitoring_services(request: Request, user_id: str = Depends(require_user)):
    _ = user_id
    usage = get_worker_ai_usage(lambda k, d="": _env(request, k, d))
    return {
        "services": [
            {"name": "Cloudflare Python Worker", "status": "healthy"},
            {"name": "Supabase PostgREST & Auth", "status": "healthy" if _env(request, "SUPABASE_URL") else "unconfigured"},
            {"name": "Free AI Gateway (Gemini / OpenRouter / CF)", "status": "healthy" if usage["active_chain"] else "unconfigured"},
        ]
    }


@app.get("/api/monitoring/performance")
async def monitoring_performance(user_id: str = Depends(require_user)):
    _ = user_id
    return {"edge_runtime": "cloudflare-workers-pyodide", "status": "ok"}


@app.get("/api/monitoring/storage")
async def monitoring_storage(request: Request, user_id: str = Depends(require_user)):
    stats = await admin_stats(request, user_id)
    return {"document_count": stats["documents"]["total"], "storage_provider": "supabase+b2"}


@app.get("/api/documents/{document_id}/comments")
async def list_document_comments(request: Request, document_id: str, user_id: str = Depends(require_user)):
    await _get_owned_doc(request, document_id, user_id)
    db = D1Database.from_request(request)
    await _ensure_d1_collaboration_tables(db)
    rows = await db.all(
        "SELECT id, owner_id, username, content, mentions_json, parent_id, created_at, updated_at "
        "FROM doka_doc_comments WHERE document_id = ? AND owner_id = ? ORDER BY created_at DESC",
        (document_id, user_id),
    )
    out = []
    for r in rows:
        try:
            mentions = json.loads(str(r.get("mentions_json") or "[]"))
        except ValueError:
            mentions = []
        out.append({
            "id": r.get("id"),
            "userId": r.get("owner_id"),
            "username": r.get("username"),
            "content": r.get("content"),
            "mentions": mentions,
            "parentId": r.get("parent_id"),
            "createdAt": r.get("created_at"),
            "updatedAt": r.get("updated_at"),
        })
    return out


@app.post("/api/documents/{document_id}/comments", status_code=201)
async def create_document_comment(request: Request, document_id: str, payload: CommentCreateRequest, user_id: str = Depends(require_user)):
    await _get_owned_doc(request, document_id, user_id)
    db = D1Database.from_request(request)
    await _ensure_d1_collaboration_tables(db)
    cid = str(uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "INSERT INTO doka_doc_comments (id, document_id, owner_id, username, content, mentions_json, parent_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (cid, document_id, user_id, "Owner", payload.content.strip(), json.dumps(payload.mentions), payload.parent_id, now_iso),
    )
    return {
        "id": cid,
        "userId": user_id,
        "username": "Owner",
        "content": payload.content.strip(),
        "mentions": payload.mentions,
        "parentId": payload.parent_id,
        "createdAt": now_iso,
    }


@app.put("/api/documents/{document_id}/comments/{comment_id}")
async def update_document_comment(
    request: Request,
    document_id: str,
    comment_id: str,
    payload: CommentUpdateRequest,
    user_id: str = Depends(require_user),
):
    await _get_owned_doc(request, document_id, user_id)
    db = D1Database.from_request(request)
    await _ensure_d1_collaboration_tables(db)
    now_iso = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "UPDATE doka_doc_comments SET content = ?, mentions_json = ?, updated_at = ? "
        "WHERE id = ? AND document_id = ? AND owner_id = ?",
        (payload.content.strip(), json.dumps(payload.mentions), now_iso, comment_id, document_id, user_id),
    )
    return {"id": comment_id, "content": payload.content.strip(), "updatedAt": now_iso}


@app.delete("/api/documents/{document_id}/comments/{comment_id}")
async def delete_document_comment(request: Request, document_id: str, comment_id: str, user_id: str = Depends(require_user)):
    await _get_owned_doc(request, document_id, user_id)
    db = D1Database.from_request(request)
    await _ensure_d1_collaboration_tables(db)
    await db.execute(
        "DELETE FROM doka_doc_comments WHERE id = ? AND document_id = ? AND owner_id = ?",
        (comment_id, document_id, user_id),
    )
    return {"deleted": True, "id": comment_id}


@app.get("/api/documents/{document_id}/shares")
async def list_document_shares(request: Request, document_id: str, user_id: str = Depends(require_user)):
    await _get_owned_doc(request, document_id, user_id)
    db = D1Database.from_request(request)
    await _ensure_d1_collaboration_tables(db)
    rows = await db.all(
        "SELECT id, url, expires_at, created_at, access_count FROM doka_doc_shares "
        "WHERE document_id = ? AND owner_id = ? ORDER BY created_at DESC",
        (document_id, user_id),
    )
    return {"shares": rows}


@app.post("/api/documents/share")
async def create_document_share(request: Request, payload: ShareCreateRequest, user_id: str = Depends(require_user)):
    doc = await _get_owned_doc(request, payload.document_id, user_id)
    token = _token_from_request(request)
    provider_name = str(doc.get("storage_provider") or "supabase")
    router = build_storage_router(request, token, _storage_fetcher)
    provider = _provider_for(router, provider_name)
    try:
        signed_url = await provider.get_signed_download(
            StorageObjectRef(provider_name, str(doc["object_key"]), user_id),
            expires_seconds=payload.expires_seconds,
        )
    except (RuntimeError, ValueError, NotImplementedError) as exc:
        raise HTTPException(status_code=503, detail="Signed share URL could not be created.") from exc
    sid = str(uuid4())
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    exp_iso = (now_dt + timedelta(seconds=payload.expires_seconds)).isoformat()
    db = D1Database.from_request(request)
    await _ensure_d1_collaboration_tables(db)
    await db.execute(
        "INSERT INTO doka_doc_shares (id, document_id, owner_id, url, expires_at, created_at, access_count) "
        "VALUES (?, ?, ?, ?, ?, ?, 0)",
        (sid, payload.document_id, user_id, signed_url, exp_iso, now_iso),
    )
    await _audit(request, user_id, "share", payload.document_id, doc.get("filename"), {"expires_at": exp_iso})
    return {"id": sid, "url": signed_url, "expiresAt": exp_iso, "createdAt": now_iso, "accessCount": 0}


@app.delete("/api/documents/share/{link_id}")
async def revoke_document_share(request: Request, link_id: str, user_id: str = Depends(require_user)):
    db = D1Database.from_request(request)
    await _ensure_d1_collaboration_tables(db)
    await db.execute("DELETE FROM doka_doc_shares WHERE id = ? AND owner_id = ?", (link_id, user_id))
    return {"deleted": True, "id": link_id}


def _worker_config_value(name: str, scope: dict | None = None) -> str:
    """Read request-scoped Worker bindings first, then global bindings/local env."""
    if scope is not None:
        bindings = scope.get("env")
        if bindings is not None:
            try:
                value = getattr(bindings, name)
            except Exception:
                try:
                    value = bindings[name]
                except Exception:
                    value = None
            if value is not None:
                return str(value)
    if worker_env is not None:
        try:
            value = getattr(worker_env, name)
        except Exception:
            try:
                value = worker_env[name]
            except Exception:
                value = None
        if value is not None:
            return str(value)
    return os.getenv(name, "")


def _cors_origins(scope: dict | None = None) -> list[str]:
    """Return explicit browser origins; never fall back to a wildcard."""
    raw = _worker_config_value("DOKA_CORS_ORIGINS", scope)
    configured = [origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()]
    if configured:
        return configured
    # Keep known production origins available for local/legacy environments only.
    return [
        "https://doka-dms.vercel.app",
        "https://doka-ai-dms.vercel.app",
        "https://enterprise-ai-dms.vercel.app",
        "https://enterprise-ai-dms-logixaflow-9859.vercel.app",
        "https://enterprise-ai-dms-git-main-logixaflow-9859.vercel.app",
        "https://enterprise-ai-b3vo95b6b-logixaflow-9859.vercel.app",
    ]


def _cors_origin_regex(scope: dict | None = None) -> str | None:
    """Allow Vercel branch aliases only when explicitly enabled for staging."""
    enabled = _worker_config_value("DOKA_CORS_ALLOW_PREVIEW_ORIGINS", scope).strip().casefold()
    if enabled == "true":
        return r"^https://enterprise-ai-[a-z0-9-]+-logixaflow-9859\.vercel\.app$"
    return None


class WorkerAwareCORSMiddleware:
    """Build CORS policy from the current request's Worker environment bindings.

    Cloudflare Python Workers populate bindings on ASGI scope. Evaluating the
    policy per request avoids freezing production defaults at module import and
    keeps staging preview-origin support isolated from production.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        middleware = CORSMiddleware(
            self.app,
            allow_origins=_cors_origins(scope),
            allow_origin_regex=_cors_origin_regex(scope),
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        )
        await middleware(scope, receive, send)


# Production must use explicit configured origins; preview regex is opt-in in staging only.
app.add_middleware(WorkerAwareCORSMiddleware)


@app.post("/api/telegram/diagnostic")
async def telegram_diagnostic(request: Request):
    """Verify the configured Telegram token without returning or logging it."""
    expected_secret = _env(request, "TELEGRAM_WEBHOOK_SECRET").strip()
    supplied_secret = request.headers.get("X-Doka-Diagnostic-Secret", "")
    if not expected_secret or not supplied_secret or not hmac.compare_digest(supplied_secret, expected_secret):
        raise HTTPException(status_code=404, detail="Not found.")
    if not _telegram_enabled(request):
        raise HTTPException(status_code=503, detail="Telegram integration is disabled.")
    token = _env(request, "TELEGRAM_BOT_TOKEN").strip()
    if not token:
        raise HTTPException(status_code=503, detail="Telegram bot token is not configured.")
    try:
        response = await js_fetch(
            f"https://api.telegram.org/bot{token}/getMe",
            to_js({"method": "GET"}, dict_converter=Object.fromEntries),
        )
        status = int(response.status)
        payload = await _telegram_response_payload(response)
        result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        # Deliberately return only Telegram's status and non-sensitive bot identity.
        return {
            "ok": bool(payload.get("ok")) and status == 200,
            "telegram_http_status": status,
            "bot_username": result.get("username") if isinstance(result, dict) else None,
            "error_code": payload.get("error_code"),
            "description": payload.get("description") if not payload.get("ok") else None,
        }
    except Exception:
        logger.warning("Telegram token diagnostic request failed.")
        raise HTTPException(status_code=502, detail="Telegram diagnostic request failed.")


@app.post("/api/telegram/webhook/register")
async def telegram_register_webhook(request: Request):
    """Register and verify the fixed production webhook without accepting a redirect."""
    admin_secret = _env(request, "TELEGRAM_WEBHOOK_ADMIN_SECRET").strip()
    supplied_secret = request.headers.get("X-Doka-Telegram-Admin", "")
    if not admin_secret or not supplied_secret or not hmac.compare_digest(supplied_secret, admin_secret):
        raise HTTPException(status_code=404, detail="Not found.")
    if not _telegram_enabled(request):
        raise HTTPException(status_code=503, detail="Telegram integration is disabled.")
    token = _env(request, "TELEGRAM_BOT_TOKEN").strip()
    webhook_secret = _env(request, "TELEGRAM_WEBHOOK_SECRET").strip()
    if not token or not webhook_secret:
        raise HTTPException(status_code=503, detail="Telegram bot or webhook secret is not configured.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", webhook_secret):
        raise HTTPException(status_code=503, detail="Telegram webhook secret has an unsupported format.")

    webhook_url = "https://doka-ai-dms.logixaflow.workers.dev/api/telegram/webhook"
    set_payload = {
        "url": webhook_url,
        "secret_token": webhook_secret,
        "allowed_updates": ["message"],
        "drop_pending_updates": False,
    }
    options = {
        "method": "POST",
        "headers": to_js({"Content-Type": "application/json"}, dict_converter=Object.fromEntries),
        "body": json.dumps(set_payload),
    }
    try:
        set_response = await js_fetch(
            f"https://api.telegram.org/bot{token}/setWebhook",
            to_js(options, dict_converter=Object.fromEntries),
        )
        set_status = int(set_response.status)
        set_result = await _telegram_response_payload(set_response)

        info_response = await js_fetch(
            f"https://api.telegram.org/bot{token}/getWebhookInfo",
            to_js({"method": "GET"}, dict_converter=Object.fromEntries),
        )
        info_status = int(info_response.status)
        info_payload = await _telegram_response_payload(info_response)
        info = info_payload.get("result") if isinstance(info_payload.get("result"), dict) else {}

        me_response = await js_fetch(
            f"https://api.telegram.org/bot{token}/getMe",
            to_js({"method": "GET"}, dict_converter=Object.fromEntries),
        )
        me_status = int(me_response.status)
        me_payload = await _telegram_response_payload(me_response)
        me = me_payload.get("result") if isinstance(me_payload.get("result"), dict) else {}

        set_ok = set_status == 200 and set_result.get("ok") is True
        info_ok = info_status == 200 and info_payload.get("ok") is True
        identity_ok = me_status == 200 and me_payload.get("ok") is True and bool(me.get("username"))
        url_matches = info_ok and info.get("url") == webhook_url
        return {
            "ok": bool(set_ok and url_matches and identity_ok),
            "set_webhook_ok": bool(set_ok),
            "telegram_http_status": set_status,
            "webhook_info_verified": bool(info_ok),
            "webhook_url_matches": bool(url_matches),
            "pending_update_count": info.get("pending_update_count") if info_ok else None,
            "last_error_date": info.get("last_error_date") if info_ok else None,
            "last_error_message": info.get("last_error_message") if info_ok else None,
            "allowed_updates": info.get("allowed_updates") if info_ok else None,
            "bot_verified": bool(identity_ok),
            "bot_username": me.get("username") if identity_ok else None,
            "telegram_description": set_result.get("description") if not set_ok else None,
            "webhook_info_description": info_payload.get("description") if not info_ok else None,
            "bot_api_description": me_payload.get("description") if not identity_ok else None,
        }
    except Exception:
        logger.warning("Telegram webhook registration or verification failed.")
        raise HTTPException(status_code=502, detail="Telegram webhook registration or verification failed.")


Default = asgi.entrypoint(app)
