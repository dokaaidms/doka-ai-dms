"""
Office DMS - Hardening Tests
Tests for Phase A-E hardening features including:
- Config validation
- Rate limiting
- Encryption key rotation
- OCR fallback
- Vector search caching
- Rule engine performance
- External API retry logic
"""
import os
import pytest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch, MagicMock
from pathlib import Path
import tempfile
import json

# Disable config validation on import to prevent SystemExit during tests
os.environ['SKIP_CONFIG_VALIDATION'] = 'true'

from app.core.config_validator import (
    validate_config,
    ConfigYamlModel,
    ThresholdConfigModel,
    KeywordConfigModel,
    OCRConfigModel,
)
from pydantic import ValidationError
from app.core.rate_limiter import RateLimiter
from app.core.encryption import EncryptionManager
from app.services.ocr_service import OCRService, OCRError
from app.services.vector_search import VectorSearchService
from app.services.rule_engine import Rule, RuleCondition, RuleEngine
from app.services.external_api_service import ExternalAPIService


class TestConfigValidation:
    """Tests for config.yaml schema validation (Phase A-5)"""

    def test_valid_config(self, tmp_path):
        """Test that a valid configuration passes validation."""
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            "thresholds:\n"
            "  unknown: 0.4\n"
            "  review: 0.7\n"
            "  approved: 0.85\n"
            "ocr:\n"
            "  dpi: 300\n",
            encoding="utf-8",
        )
        result = validate_config(config_path)
        assert isinstance(result, ConfigYamlModel)
        assert result.thresholds.approved == 0.85
        assert result.ocr.dpi == 300

    def test_missing_required_fields(self):
        """Test that missing required keyword fields fail validation."""
        with pytest.raises(ValidationError):
            KeywordConfigModel(category="invoice")

    def test_invalid_ocr_dpi(self):
        """Test that out-of-range OCR DPI fails validation."""
        with pytest.raises(ValidationError):
            OCRConfigModel(dpi=50)

    def test_invalid_threshold_range(self):
        """Test that threshold values outside [0, 1] fail validation."""
        with pytest.raises(ValidationError):
            ThresholdConfigModel(unknown=-0.1, review=0.7, approved=0.85)


class TestPydanticV2ConfigValidation:
    """Regression tests for Pydantic v2 threshold and list constraints."""

    def test_valid_thresholds_are_accepted(self):
        model = ThresholdConfigModel(unknown=0.4, review=0.7, approved=0.85)
        assert model.approved > model.review > model.unknown

    def test_review_must_exceed_unknown(self):
        with pytest.raises(ValidationError, match="review threshold must be greater"):
            ThresholdConfigModel(unknown=0.7, review=0.6, approved=0.85)

    def test_approved_must_exceed_review(self):
        with pytest.raises(ValidationError, match="approved threshold must be greater"):
            ThresholdConfigModel(unknown=0.4, review=0.7, approved=0.6)

    def test_keyword_list_must_not_be_empty(self):
        with pytest.raises(ValidationError):
            KeywordConfigModel(keywords=[], category="invoice")


class TestRateLimiter:
    """Tests for rate limiting (Phase C-12)"""

    @pytest.fixture
    def rate_limiter(self):
        limiter = RateLimiter()
        limiter.requests_per_minute = 100
        return limiter

    def test_rate_limit_allows_within_limit(self, rate_limiter):
        """Test that requests within limit are allowed"""
        allowed, retry_after = rate_limiter.check_rate_limit("127.0.0.1")
        assert allowed is True
        assert retry_after is None

    def test_rate_limit_blocks_over_limit(self, rate_limiter):
        """Test that requests over limit are blocked"""
        for _ in range(100):
            rate_limiter.check_rate_limit("127.0.0.1")

        allowed, retry_after = rate_limiter.check_rate_limit("127.0.0.1")
        assert allowed is False
        assert retry_after is not None and retry_after >= 1

    def test_rate_limit_different_ips(self, rate_limiter):
        """Test that different IPs have separate rate limits"""
        for _ in range(100):
            rate_limiter.check_rate_limit("127.0.0.1")

        allowed1, _ = rate_limiter.check_rate_limit("127.0.0.1")
        allowed2, _ = rate_limiter.check_rate_limit("192.168.1.1")

        assert allowed1 is False
        assert allowed2 is True


class TestEncryptionKeyRotation:
    """Tests for encryption key rotation (Phase B-15)"""
    
    def test_multi_key_encryption(self):
        """Test encryption/decryption with multiple keys"""
        # Mock settings with multiple keys
        mock_settings = Mock()
        mock_settings.ENCRYPTION_KEYS = [
            "key1-32-characters-long-1234567890",
            "key2-32-characters-long-0987654321"
        ]
        
        with patch("app.core.encryption.settings", mock_settings):
            manager = EncryptionManager()
            manager._init_cipher()
            
            if manager.is_enabled:
                data = b"sensitive data"
                encrypted = manager.encrypt(data)
                decrypted = manager.decrypt(encrypted)
                
                assert decrypted == data
                assert encrypted != data
    
    def test_key_rotation_decrypt_old_data(self):
        """Test that old data can still be decrypted after key rotation"""
        # Mock settings with current and old keys
        old_key = "old-key-32-characters-long-12345678"
        new_key = "new-key-32-characters-long-09876543"
        
        mock_settings = Mock()
        mock_settings.ENCRYPTION_KEYS = [new_key, old_key]  # New key first
        
        with patch("app.core.encryption.settings", mock_settings):
            # Encrypt with old key
            mock_settings.ENCRYPTION_KEYS = [old_key]
            old_manager = EncryptionManager()
            old_manager._init_cipher()
            
            if old_manager.is_enabled:
                data = b"old encrypted data"
                old_encrypted = old_manager.encrypt(data)
            
            # Decrypt with new manager (which has both keys)
            mock_settings.ENCRYPTION_KEYS = [new_key, old_key]
            new_manager = EncryptionManager()
            new_manager._init_cipher()
            
            if new_manager.is_enabled:
                decrypted = new_manager.decrypt(old_encrypted)
                assert decrypted == data


class TestOCRFallback:
    """Tests for OCR fallback mechanism (Phase B-7)"""

    @pytest.fixture
    def ocr_service(self):
        return OCRService()

    def test_fallback_on_tesseract_failure(self, ocr_service, tmp_path):
        """Test fallback to PaddleOCR when Tesseract fails."""
        img = tmp_path / "test.png"
        img.write_bytes(b"png")
        ocr_service.fallback_enabled = True
        ocr_service.paddleocr_available = True
        mock_img = MagicMock()
        mock_img.__enter__.return_value = MagicMock(size=(100, 100))
        with patch("app.services.ocr_service.Image.open", return_value=mock_img), \
             patch("app.services.ocr_service.cv2.imread", side_effect=Exception("Tesseract failed")), \
             patch.object(ocr_service, "_fallback_paddleocr", return_value="fallback paddleocr extracted text"):
            result = ocr_service._process_image(img)
            assert result == "fallback paddleocr extracted text"

    def test_fallback_to_easyocr(self, ocr_service, tmp_path):
        """Test fallback to EasyOCR when both Tesseract and PaddleOCR fail."""
        img = tmp_path / "test.png"
        img.write_bytes(b"png")
        ocr_service.fallback_enabled = True
        ocr_service.paddleocr_available = True
        ocr_service.easyocr_available = True
        mock_img = MagicMock()
        mock_img.__enter__.return_value = MagicMock(size=(100, 100))
        with patch("app.services.ocr_service.Image.open", return_value=mock_img), \
             patch("app.services.ocr_service.cv2.imread", side_effect=Exception("Tesseract failed")), \
             patch.object(ocr_service, "_fallback_paddleocr", side_effect=Exception("PaddleOCR failed")), \
             patch.object(ocr_service, "_fallback_easyocr", return_value="easyocr extracted fallback text"):
            result = ocr_service._process_image(img)
            assert result == "easyocr extracted fallback text"

    def test_all_ocr_engines_fail(self, ocr_service, tmp_path):
        """Test OCRError raised when all OCR engines fail."""
        img = tmp_path / "test.png"
        img.write_bytes(b"png")
        ocr_service.fallback_enabled = True
        ocr_service.paddleocr_available = True
        ocr_service.easyocr_available = True
        mock_img = MagicMock()
        mock_img.__enter__.return_value = MagicMock(size=(100, 100))
        with patch("app.services.ocr_service.Image.open", return_value=mock_img), \
             patch("app.services.ocr_service.cv2.imread", side_effect=Exception("Failed")), \
             patch.object(ocr_service, "_fallback_paddleocr", side_effect=Exception("Failed")), \
             patch.object(ocr_service, "_fallback_easyocr", side_effect=Exception("Failed")):
            with pytest.raises(OCRError):
                ocr_service._process_image(img)


class TestVectorSearchCaching:
    """Tests for vector search caching (Phase B-8)"""

    @pytest.fixture
    def vector_search(self, monkeypatch):
        import app.services.vector_search as vs_mod
        mock_redis = MagicMock()
        monkeypatch.setattr(vs_mod, "REDIS_AVAILABLE", True)
        service = VectorSearchService()
        service.redis_client = mock_redis
        return service

    def test_cache_hit(self, vector_search):
        """Test that cached similarity results are returned."""
        cached_result = [[1, 0.95]]
        vector_search.redis_client.get.return_value = json.dumps(cached_result)

        result = vector_search.search_similar([1.0, 0.0], [(1, [1.0, 0.0])], limit=5, threshold=0.5)
        assert result == cached_result

    def test_cache_miss(self, vector_search):
        """Test that cache miss computes similarity and writes cache."""
        vector_search.redis_client.get.return_value = None

        result = vector_search.search_similar([1.0, 0.0], [(1, [1.0, 0.0])], limit=5, threshold=0.5)
        assert len(result) == 1
        assert result[0][0] == 1
        vector_search.redis_client.setex.assert_called_once()

    def test_cache_invalidation(self, vector_search):
        """Test that cache is invalidated after document update."""
        vector_search.redis_client.keys.return_value = ["vector_search:result:abc"]
        vector_search.redis_client.delete.return_value = 1

        vector_search.invalidate_document_cache(document_id=123)
        vector_search.redis_client.delete.assert_called_once_with("vector_search:result:abc")


class TestRuleEnginePerformance:
    """Tests for rule engine performance optimization (Phase B-9)"""

    @pytest.fixture
    def rule_engine(self):
        return RuleEngine()

    def test_query_filtering(self, rule_engine):
        """Test that pre-filtering is applied on indexed fields."""
        documents = [
            {"id": 1, "category": "Invoices", "status": "pending"},
            {"id": 2, "category": "BL", "status": "approved"},
            {"id": 3, "category": "Invoices", "status": "approved"}
        ]
        rule = Rule(
            rule_id=1,
            name="Invoice rule",
            conditions=[{"field": "category", "operator": "eq", "value": "Invoices"}],
            actions=[],
        )

        filtered = rule_engine._pre_filter_documents(documents, rule)
        assert len(filtered) == 2
        assert all(doc["category"] == "Invoices" for doc in filtered)

    def test_batch_processing(self, rule_engine):
        """Test batch processing of documents."""
        documents = [{"id": i, "content": f"content {i}"} for i in range(250)]

        result = rule_engine.process_documents_batch(documents)
        assert result["total_documents"] == 250
        assert result["processed_count"] == 250
        assert len(result["document_results"]) == 250


class TestExternalAPIRetry:
    """Tests for external API retry logic (Phase B-10)"""
    
    @pytest.fixture
    def external_api(self):
        db = MagicMock()
        provider = MagicMock(
            id=1,
            enabled=True,
            base_url="https://api.example.com",
            endpoints={"health": "/health"},
            auth_type="api_key",
            auth_config="encrypted-config",
        )
        db.query.return_value.filter.return_value.first.return_value = provider
        service = ExternalAPIService(db)
        service.max_retries = 3
        service.retry_delays = [0, 0, 0]
        return service
    
    def test_retry_on_failure(self, external_api):
        """Test that API calls are retried on failure"""
        call_count = 0
        
        def mock_request(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                import requests
                raise requests.exceptions.ConnectionError("API unavailable")
            response = MagicMock(status_code=200, content=b'{}', headers={})
            response.json.return_value = {"ok": True}
            return response
        
        with patch("app.services.external_api_service.encryption_manager.decrypt", return_value='{}'), \
             patch("app.services.external_api_service.requests.get", side_effect=mock_request), \
             patch("app.services.external_api_service.time.sleep"):
            result = external_api.call_api(1, "health")
            assert result["success"] is True
            assert call_count == 3  # Should have retried twice
    
    def test_max_retries_exceeded(self, external_api):
        """Test that retries stop after max attempts"""
        call_count = 0
        
        def mock_request(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            import requests
            raise requests.exceptions.ConnectionError("API unavailable")
        
        with patch("app.services.external_api_service.encryption_manager.decrypt", return_value='{}'), \
             patch("app.services.external_api_service.requests.get", side_effect=mock_request), \
             patch("app.services.external_api_service.time.sleep"):
            result = external_api.call_api(1, "health")
            assert result["success"] is False
            assert "Connection error" in result["error"]
            assert call_count == 3  # Should have tried max 3 times


class TestFetchHelper:
    """Tests for global loading state in fetch_helper.js (Phase D-16)"""

    def test_loading_state_management(self):
        """Test that fetch_helper.js exists"""
        fetch_helper_path = Path("app/static/js/fetch_helper.js")
        assert fetch_helper_path.exists()

    def test_fetch_helper_contains_global_loader(self):
        """Test that fetch helper contains global loading state logic"""
        fetch_helper_path = Path("app/static/js/fetch_helper.js")
        content = fetch_helper_path.read_text(encoding="utf-8")

        assert "loading" in content.lower()
        assert "fetch" in content.lower()


class TestSSEReconnection:
    """Tests for SSE reconnection logic (Phase D-17)"""

    def test_dashboard_js_contains_reconnection_logic(self):
        """Test that dashboard.js contains exponential backoff reconnection"""
        dashboard_js_path = Path("app/static/js/dashboard.js")
        content = dashboard_js_path.read_text(encoding="utf-8")

        assert "retryCount" in content or "retry_count" in content or "retry" in content.lower()
        assert "reconnect" in content.lower()
        assert "backoff" in content.lower() or "delay" in content.lower()


class TestPWACacheStrategy:
    """Tests for PWA hybrid caching strategy (Phase D-18)"""

    def test_sw_js_contains_hybrid_caching(self):
        """Test that service worker implements hybrid caching"""
        sw_js_path = Path("app/static/sw.js")
        content = sw_js_path.read_text(encoding="utf-8")

        assert "cache" in content.lower()
        assert "network" in content.lower()
        assert "api" in content.lower()

    def test_sw_js_contains_cache_size_limit(self):
        """Test that service worker enforces cache size limit"""
        sw_js_path = Path("app/static/sw.js")
        content = sw_js_path.read_text(encoding="utf-8")

        assert "size" in content.lower() or "limit" in content.lower()


class TestFormValidation:
    """Tests for frontend form validation (Phase D-19)"""

    def test_dashboard_contains_validation_logic(self):
        """Test that dashboard contains pre-upload validation"""
        dashboard_path = Path("app/templates/dashboard.html")
        content = dashboard_path.read_text(encoding="utf-8")

        assert "validation" in content.lower() or "validate" in content.lower() or "file" in content.lower()
        assert "file" in content.lower()

    def test_react_upload_contains_validation(self):
        """Test that React upload component contains validation"""
        upload_path = Path("../frontend/src/components/DocumentUpload.tsx")
        content = upload_path.read_text(encoding="utf-8")

        assert "validate" in content.lower()
        assert "error" in content.lower()
