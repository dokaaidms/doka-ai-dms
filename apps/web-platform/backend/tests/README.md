# Doka AI DMS — Backend Test Suite

This directory contains the automated test suite for the **Doka AI DMS Personal Local Edition** backend.

## Test Files

| File | Description |
|---|---|
| `test_hardening.py` | Security hardening checks: rate limiting, CORS, input validation |
| `test_health_check.py` | Health check endpoint implementation and system monitoring |
| `test_api_integration.py` | Integration tests for API endpoints and authentication |
| `test_services.py` | Unit tests for core services (AI, versioning, DB models) |
| `test_telegram_group_topic.py` | Telegram notification and webhook integration tests |

## Running Tests

```bash
# Full suite (excluding E2E)
python -m pytest tests/ --ignore=tests/test_e2e.py -q --tb=short

# Single file
python -m pytest tests/test_hardening.py -v

# With coverage
python -m pytest tests/ --cov=app --cov-report=term-missing
```

## Test Configuration

- `conftest.py` — shared fixtures, environment setup, and test database configuration
- `pytest.ini` — markers, test discovery, and output settings

## Markers

- `@pytest.mark.integration` — requires a live backend process
- `@pytest.mark.e2e` — full end-to-end browser tests (excluded from CI)
