# Doka AI DMS — Security Hardening Summary

**Edition:** Personal Local Edition  
**Phase:** E-21 Security Hardening  
**Date:** 2026-11-30  

## Hardening Measures Applied

### 1. Rate Limiting (`app/core/rate_limiter.py`)
- Per-IP sliding-window rate limiter via middleware
- Configurable via `RATE_LIMIT_REQUESTS` and `RATE_LIMIT_WINDOW_SECONDS` env vars
- Returns HTTP 429 with `Retry-After` header on breach

### 2. CORS Origin Validation (`app/main.py` — `parse_cors_origins`)
- Explicit allowlist only — no wildcard `*` permitted when credentials are used
- Validates scheme (http/https), hostname, and port for each origin
- Rejects credentials-bearing requests from unlisted origins

### 3. Trusted Host Middleware
- `TrustedHostMiddleware` active in production when `TRUSTED_HOSTS` is set
- Rejects requests with forged `Host` headers

### 4. Security Response Headers
All responses include:
- `X-Content-Type-Options: nosniff`
- `X-Frame-Options: DENY`
- `Referrer-Policy: strict-origin-when-cross-origin`
- `Permissions-Policy: camera=(), microphone=(), geolocation=()`
- `Content-Security-Policy: default-src 'none'; base-uri 'none'; frame-ancestors 'none'`
- `Strict-Transport-Security` (production only)

### 5. Auth Security (`app/api/routes/local_auth.py`)
- Removed empty-database auto-owner bypass (commit `0aecbbc` in Narrativ-Forge pattern applied)
- Bootstrap admin password required — 503 returned when not configured
- JWT tokens with configurable expiry

### 6. Health Monitoring (`app/main.py`)
- `/health` — full health check with psutil disk/memory monitoring, service status
- `/health/quick` — lightweight liveness probe (no I/O)

### 7. Config Validation (`app/core/config_validator.py`)
- Validates required environment variables at startup
- Rejects unsafe defaults in production mode

### 8. Static JS Hardening (`app/static/js/fetch_helper.js`)
- CSRF token injection for state-changing requests
- Automatic retry with exponential backoff
- Response integrity checks

## Test Coverage

All hardening measures are covered by `tests/test_hardening.py` and `tests/test_health_check.py`.
Run `python -m pytest tests/test_hardening.py tests/test_health_check.py -v` to verify.
