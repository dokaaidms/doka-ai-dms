"""
Office DMS - Configuration Loader
Loads and merges .env and config.yaml into a unified settings object.
"""
import os
import secrets
import yaml
from pathlib import Path
from dotenv import load_dotenv
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional
from loguru import logger

# Load .env file if present
env_path = Path(__file__).resolve().parent.parent.parent / ".env"
if env_path.exists():
    load_dotenv(dotenv_path=env_path)

# Import config validator
try:
    from .config_validator import validate_config
    CONFIG_VALIDATOR_AVAILABLE = True
except ImportError:
    logger.warning("config_validator not available - skipping validation")
    CONFIG_VALIDATOR_AVAILABLE = False


def normalize_environment(value: str | None) -> str:
    """Normalize common deployment aliases before applying security defaults."""
    normalized = (value or "development").strip().lower()
    return {"prod": "production"}.get(normalized, normalized)


def default_debug_for_environment(environment: str) -> bool:
    """Debug mode is off by default in production-like environments."""
    return environment not in {"production", "staging"}


def validate_runtime_mode(environment: str, debug: bool) -> None:
    """Reject explicitly enabling debug mode in production."""
    if environment == "production" and debug:
        raise ValueError("DEBUG must be false in production.")


@dataclass
class SupplierConfig:
    name: str
    aliases: List[str]
    folder: str
    contact_email: Optional[str] = None


@dataclass
class KeywordConfig:
    keywords: List[str]
    category: str
    confidence_boost: float = 0.0
    sensitive: bool = False


@dataclass
class ThresholdConfig:
    unknown: float = 0.4
    review: float = 0.7
    approved: float = 0.85


@dataclass
class OCRConfig:
    tesseract_cmd: str = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    poppler_path: str = ""
    myanmar_lang: str = "mya"
    eng_lang: str = "eng"
    preprocessing: bool = True
    dpi: int = 300
    oem: int = 3
    psm: int = 11
    max_file_bytes: int = 50 * 1024 * 1024
    max_pdf_pages: int = 200
    max_image_pixels: int = 50_000_000
    fallback_enabled: bool = True
    timeout: int = 30


@dataclass
class DuplicateConfig:
    similarity_threshold: float = 0.85
    near_duplicate_threshold: float = 0.75
    recent_docs_limit: int = 500
    hash_algorithm: str = "sha256"
    min_text_length: int = 50


@dataclass
class SOPStepConfig:
    name: str
    description: Optional[str]
    required_doc_types: List[str]
    duration_days: int
    order: int


@dataclass
class SOPTemplateConfig:
    name: str
    description: Optional[str]
    document_types: List[str]
    steps: List[SOPStepConfig]


class Settings:
    """Unified application settings from .env and config.yaml."""

    def __init__(self):
        self._validate_config_yaml()  # Validate config.yaml structure
        self._load_env()
        self._load_yaml()
        self._validate()

    def _validate_config_yaml(self):
        """Validate config.yaml structure using Pydantic validator."""
        if CONFIG_VALIDATOR_AVAILABLE:
            try:
                config_path = Path(__file__).resolve().parent.parent.parent / "config.yaml"
                validate_config(config_path)
            except SystemExit:
                # Validator will exit on error, but we catch it to provide cleaner error
                raise
            except Exception as e:
                logger.warning(f"Config validation warning: {e}")
        else:
            logger.warning("Config validation skipped - validator not available")

    def _load_env(self):
        """Load configuration from environment variables."""
        self.ENVIRONMENT = normalize_environment(os.getenv("ENVIRONMENT"))
        debug_default = "true" if default_debug_for_environment(self.ENVIRONMENT) else "false"
        self.DEBUG = os.getenv("DEBUG", debug_default).strip().lower() == "true"
        self.SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_urlsafe(32)
        self.ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY", "")

        base_path = Path(__file__).resolve().parent.parent.parent
        # Database
        default_db_dir = base_path / "Office_DMS" / "database"
        default_db_dir.mkdir(parents=True, exist_ok=True)
        raw_db_url = os.getenv("DATABASE_URL")
        if not raw_db_url:
            self.DATABASE_URL = f"sqlite:///{default_db_dir.as_posix()}/dms.db"
        else:
            self.DATABASE_URL = raw_db_url
            if self.DATABASE_URL.startswith("sqlite:///./"):
                rel_path = self.DATABASE_URL.replace("sqlite:///./", "")
                resolved_db_path = (base_path / rel_path).resolve()
                resolved_db_path.parent.mkdir(parents=True, exist_ok=True)
                self.DATABASE_URL = f"sqlite:///{resolved_db_path.as_posix()}"
        self.DATABASE_URL = self.DATABASE_URL.replace(
            "postgresql://", "postgresql+psycopg2://"
        ) if self.DATABASE_URL.startswith("postgresql://") else self.DATABASE_URL

        # Redis
        self.REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

        # MinIO
        self.MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "localhost:9000")
        self.MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "")
        self.MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "")
        self.MINIO_SECURE = os.getenv("MINIO_SECURE", "False").lower() == "true"
        self.MINIO_BUCKET_NAME = os.getenv("MINIO_BUCKET_NAME", "logistics-documents")

        # Paths
        base_path = Path(__file__).resolve().parent.parent.parent
        # Personal/local safety model: the original source is read-only; all write operations
        # are expected to stay inside the working workspace. The future D: drive scanner will
        # copy the source into SOURCE_ROOT/WORKING_ROOT before any organization step.
        self.SOURCE_ROOT = Path(os.getenv("SOURCE_ROOT", "")) if os.getenv("SOURCE_ROOT") else None
        self.WORKING_ROOT = Path(os.getenv("WORKING_ROOT", str(base_path / "Office_DMS" / "Workspace")))
        self.FINAL_ROOT = Path(os.getenv("FINAL_ROOT", str(self.WORKING_ROOT / "Final")))
        self.QUARANTINE_ROOT = Path(os.getenv("QUARANTINE_ROOT", str(self.WORKING_ROOT / "Quarantine")))
        self.BACKUP_ROOT = Path(os.getenv("BACKUP_ROOT", str(base_path / "Office_DMS" / "Backups")))
        self.LOCAL_AUTH_STATE_PATH = Path(os.getenv("LOCAL_AUTH_STATE_PATH", str(base_path / "Office_DMS" / "database" / "local_auth_state.sqlite3")))
        self.ORIGINAL_READ_ONLY = os.getenv("ORIGINAL_READ_ONLY", "true").lower() == "true"
        self.ALLOW_SOURCE_WRITE = os.getenv("ALLOW_SOURCE_WRITE", "false").lower() == "true"

        # Backward-compatible aliases used by existing services.
        self.WATCH_FOLDER = Path(os.getenv("WATCH_FOLDER", str(self.WORKING_ROOT / "Watch_Folder")))
        self.PROCESSING_WORKSPACE = Path(os.getenv("PROCESSING_WORKSPACE", str(self.WORKING_ROOT / "Processing_Workspace")))
        self.ORGANIZED_ROOT = Path(os.getenv("ORGANIZED_ROOT", str(self.FINAL_ROOT)))
        self.DUPLICATE_FOLDER = Path(os.getenv("DUPLICATE_FOLDER", str(self.WORKING_ROOT / "Duplicates")))
        self.SUSPICIOUS_FOLDER = Path(os.getenv("SUSPICIOUS_FOLDER", str(self.QUARANTINE_ROOT / "Suspicious")))
        self.LOG_DIR = Path(os.getenv("LOG_DIR", str(base_path / "logs")))

        # Social Media Watch Paths (Optional overrides)
        self.VIBER_WATCH_PATH = os.getenv("VIBER_WATCH_PATH", None)
        self.WHATSAPP_WATCH_PATH = os.getenv("WHATSAPP_WATCH_PATH", None)
        self.FACEBOOK_WATCH_PATH = os.getenv("FACEBOOK_WATCH_PATH", None)
        self.TELEGRAM_WATCH_PATH = os.getenv("TELEGRAM_WATCH_PATH", None)
        self.SOCIAL_MEDIA_BASE_FOLDER = Path(os.getenv("SOCIAL_MEDIA_BASE_FOLDER", str(base_path / "Office_DMS" / "Organized" / "Social_Media")))

        # OCR
        self.TESSERACT_CMD = os.getenv("TESSERACT_CMD", "tesseract")
        self.MYANMAR_LANG = os.getenv("MYANMAR_LANG", "mya")
        self.OCR_DPI = int(os.getenv("OCR_DPI", "300"))
        self.OCR_PREPROCESSING = os.getenv("OCR_PREPROCESSING", "true").lower() == "true"
        self.OCR_MAX_FILE_BYTES = int(os.getenv("OCR_MAX_FILE_BYTES", str(50 * 1024 * 1024)))
        self.OCR_MAX_PDF_PAGES = int(os.getenv("OCR_MAX_PDF_PAGES", "200"))
        self.OCR_MAX_IMAGE_PIXELS = int(os.getenv("OCR_MAX_IMAGE_PIXELS", "50000000"))
        self.OCR_FALLBACK_ENABLED = os.getenv("OCR_FALLBACK_ENABLED", "true").lower() == "true"
        self.OCR_POPPLER_PATH = os.getenv("OCR_POPPLER_PATH", "")
        self.OCR_TIMEOUT_SECONDS = int(os.getenv("OCR_TIMEOUT_SECONDS", "30"))

        # Security
        self.ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "60"))
        self.REFRESH_TOKEN_EXPIRE_DAYS = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "7"))
        self.MAX_LOGIN_ATTEMPTS = int(os.getenv("MAX_LOGIN_ATTEMPTS", "5"))
        self.LOCKOUT_DURATION_MINUTES = int(os.getenv("LOCKOUT_DURATION_MINUTES", "30"))

        # Monitoring
        self.SENTRY_DSN = os.getenv("SENTRY_DSN", "")

        # Backup
        self.BACKUP_RETENTION_DAYS = int(os.getenv("BACKUP_RETENTION_DAYS", "30"))
        self.BACKUP_MINIMUM_RETAINED = int(os.getenv("BACKUP_MINIMUM_RETAINED", "5"))

        # SMTP Email Configuration (Enterprise Feature)
        self.SMTP_ENABLED = os.getenv("SMTP_ENABLED", "false").lower() == "true"
        self.SMTP_SERVER = os.getenv("SMTP_SERVER", "localhost")
        self.SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
        self.SMTP_USERNAME = os.getenv("SMTP_USERNAME", "")
        self.SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
        self.SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "true").lower() == "true"
        self.SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL", "noreply@enterprise-dms.local")
        self.SMTP_FROM_NAME = os.getenv("SMTP_FROM_NAME", "Enterprise DMS")
        self.ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "admin@enterprise-dms.local")
        self.LOCAL_ADMIN_USERNAME = os.getenv("LOCAL_ADMIN_USERNAME", "admin")
        # Optional one-time bootstrap. Never ship a usable default password.
        self.BOOTSTRAP_ADMIN_PASSWORD = os.getenv("BOOTSTRAP_ADMIN_PASSWORD", "")

        # Telegram Bot Configuration
        self.TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
        topic_id_val = os.getenv("TELEGRAM_TOPIC_ID", "")
        self.TELEGRAM_TOPIC_ID = int(topic_id_val) if topic_id_val.isdigit() else None
        self.TELEGRAM_ENABLED = os.getenv("TELEGRAM_ENABLED", "false").lower() == "true"

        # AI Services Configuration
        self.OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
        self.OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
        self.GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite")
        self.HUGGINGFACE_API_KEY = os.getenv("HUGGINGFACE_API_KEY", "")
        self.HUGGINGFACE_MODEL = os.getenv("HUGGINGFACE_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
        self.OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
        self.OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openrouter/free")
        self.OPENROUTER_EMBEDDING_MODEL = os.getenv("OPENROUTER_EMBEDDING_MODEL", "nvidia/nemotron-3.5-embed-1b:free")
        self.GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
        self.GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
        # Planned provider credentials. Empty by default and never required for local mode.
        self.MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY", "")
        self.MISTRAL_MODEL = os.getenv("MISTRAL_MODEL", "")
        self.MISTRAL_API_BASE_URL = os.getenv("MISTRAL_API_BASE_URL", "")
        self.CEREBRAS_API_KEY = os.getenv("CEREBRAS_API_KEY", "")
        self.CEREBRAS_MODEL = os.getenv("CEREBRAS_MODEL", "")
        self.CEREBRAS_API_BASE_URL = os.getenv("CEREBRAS_API_BASE_URL", "")
        self.NVIDIA_API_KEY = os.getenv("NVIDIA_API_KEY", "")
        self.NVIDIA_MODEL = os.getenv("NVIDIA_MODEL", "")
        self.NVIDIA_API_BASE_URL = os.getenv("NVIDIA_API_BASE_URL", "")
        self.COHERE_API_KEY = os.getenv("COHERE_API_KEY", "")
        self.COHERE_MODEL = os.getenv("COHERE_MODEL", "")
        self.VOYAGE_API_KEY = os.getenv("VOYAGE_API_KEY", "")
        self.VOYAGE_MODEL = os.getenv("VOYAGE_MODEL", "")
        self.CLOUDFLARE_AI_API_TOKEN = os.getenv("CLOUDFLARE_AI_API_TOKEN", "")
        self.CLOUDFLARE_AI_MODEL = os.getenv("CLOUDFLARE_AI_MODEL", "")
        self.AI_ENABLED = os.getenv("AI_ENABLED", "false").lower() == "true"
        # External providers may receive document text; require separate explicit consent.
        self.AI_EXTERNAL_PROCESSING_CONSENT = os.getenv("AI_EXTERNAL_PROCESSING_CONSENT", "false").lower() == "true"
        self.AI_ENHANCED_DUPLICATE_DETECTION = os.getenv("AI_ENHANCED_DUPLICATE_DETECTION", "false").lower() == "true"
        self.AI_CLASSIFICATION_ENABLED = os.getenv("AI_CLASSIFICATION_ENABLED", "false").lower() == "true"
        self.AI_PROVIDER_ORDER = [
            p.strip().lower() for p in os.getenv(
                "AI_PROVIDER_ORDER", "openrouter"
            ).split(",") if p.strip()
        ]
        self.AI_CLASSIFICATION_PROVIDER_ORDER = [p.strip().lower() for p in os.getenv("AI_CLASSIFICATION_PROVIDER_ORDER", "openrouter").split(",") if p.strip()]
        self.AI_PLANNING_PROVIDER_ORDER = [p.strip().lower() for p in os.getenv("AI_PLANNING_PROVIDER_ORDER", "openrouter").split(",") if p.strip()]
        self.AI_FAST_PROVIDER_ORDER = [p.strip().lower() for p in os.getenv("AI_FAST_PROVIDER_ORDER", "openrouter").split(",") if p.strip()]
        self.AI_EMBEDDING_PROVIDER_ORDER = [p.strip().lower() for p in os.getenv("AI_EMBEDDING_PROVIDER_ORDER", "openrouter").split(",") if p.strip()]
        self.AI_PROVIDER_MAX_ATTEMPTS = int(os.getenv("AI_PROVIDER_MAX_ATTEMPTS", "0"))
        self.AI_PROVIDER_TIMEOUT_SECONDS = float(os.getenv("AI_PROVIDER_TIMEOUT_SECONDS", "30"))
        self.AI_PROVIDER_FAILURE_THRESHOLD = max(1, int(os.getenv("AI_PROVIDER_FAILURE_THRESHOLD", "3")))
        self.AI_PROVIDER_COOLDOWN_SECONDS = max(0.1, float(os.getenv("AI_PROVIDER_COOLDOWN_SECONDS", "30")))
        # Provider failover is opt-in; a provider outage must not silently broaden data sharing.
        self.AI_PROVIDER_FAILOVER_APPROVED = os.getenv("AI_PROVIDER_FAILOVER_APPROVED", "false").lower() == "true"
        self.AI_MAX_INPUT_CHARS = int(os.getenv("AI_MAX_INPUT_CHARS", "100000"))

        # Railway-specific settings
        self.MINIO_ENABLED = os.getenv("MINIO_ENABLED", "false").lower() == "true"
        self.STORAGE_TYPE = os.getenv("STORAGE_TYPE", "local")  # "minio" or "local"
        self.RAILWAY_ENABLE_WORKER = os.getenv("RAILWAY_ENABLE_WORKER", "false").lower() == "true"

    def _load_yaml(self):
        """Load configuration from config.yaml."""
        config_path = Path(__file__).resolve().parent.parent.parent / "config.yaml"

        default_config = {
            "watch_sources": [],
            "social_media": {
                "base_folder": "Organized/Social_Media",
                "date_format": "%Y-%m-%d",
                "naming_template": "{date}_{source}_{category}_{original_name}",
                "create_daily_folders": True,
            },
            "suppliers": [],
            "keyword_mapping": {},
            "folder_mapping": {},
            "patterns": {},
            "thresholds": {"unknown": 0.4, "review": 0.7, "approved": 0.85},
            "ocr": {
                "tesseract_cmd": self.TESSERACT_CMD,
                "myanmar_lang": self.MYANMAR_LANG,
                "eng_lang": "eng",
                "preprocessing": self.OCR_PREPROCESSING,
                "dpi": self.OCR_DPI,
                "oem": 3,
                "psm": 11,
            },
            "duplicate": {
                "similarity_threshold": 0.85,
                "near_duplicate_threshold": 0.75,
                "recent_docs_limit": 500,
                "hash_algorithm": "sha256",
                "min_text_length": 50,
            },
            "sop_defaults": {},
            "notifications": {
                "eta_warning_days": 3,
                "overdue_alert_days": 1,
                "reminder_check_interval_hours": 6,
            },
            "cleanup": {
                "processing_workspace_max_age_hours": 24,
                "log_retention_days": 90,
                "audit_log_retention_days": 2555,
                "backup_retention_days": 30,
            },
        }

        if config_path.exists():
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    yaml_config = yaml.safe_load(f)
                    if yaml_config:
                        default_config.update(yaml_config)
            except Exception as e:
                logger.warning(f"Failed to load config.yaml: {e}. Using defaults.")

        self.yaml_config = default_config

        # Parse suppliers
        self.suppliers: List[SupplierConfig] = []
        for sup in self.yaml_config.get("suppliers", []):
            self.suppliers.append(SupplierConfig(
                name=sup["name"],
                aliases=sup.get("aliases", []),
                folder=sup.get("folder", "Other"),
                contact_email=sup.get("contact_email"),
            ))

        # Parse keyword mapping
        self.keyword_mapping: Dict[str, KeywordConfig] = {}
        for key, val in self.yaml_config.get("keyword_mapping", {}).items():
            self.keyword_mapping[key] = KeywordConfig(
                keywords=val.get("keywords", []),
                category=val.get("category", "Other"),
                confidence_boost=val.get("confidence_boost", 0.0),
                sensitive=val.get("sensitive", False),
            )

        # Folder mapping
        self.folder_mapping: Dict[str, str] = self.yaml_config.get("folder_mapping", {})

        # Regex patterns
        self.patterns: Dict[str, str] = self.yaml_config.get("patterns", {})

        # Thresholds
        t = self.yaml_config.get("thresholds", {})
        self.thresholds = ThresholdConfig(
            unknown=t.get("unknown", 0.4),
            review=t.get("review", 0.7),
            approved=t.get("approved", 0.85),
        )

        # OCR config
        o = self.yaml_config.get("ocr", {})
        self.ocr = OCRConfig(
            tesseract_cmd=o.get("tesseract_cmd", self.TESSERACT_CMD),
            myanmar_lang=o.get("myanmar_lang", self.MYANMAR_LANG),
            eng_lang=o.get("eng_lang", "eng"),
            preprocessing=o.get("preprocessing", True),
            dpi=o.get("dpi", 300),
            oem=o.get("oem", 3),
            psm=o.get("psm", 11),
            max_file_bytes=o.get("max_file_bytes", self.OCR_MAX_FILE_BYTES),
            max_pdf_pages=o.get("max_pdf_pages", self.OCR_MAX_PDF_PAGES),
            max_image_pixels=o.get("max_image_pixels", self.OCR_MAX_IMAGE_PIXELS),
            fallback_enabled=o.get("fallback_enabled", self.OCR_FALLBACK_ENABLED),
            poppler_path=o.get("poppler_path", self.OCR_POPPLER_PATH),
            timeout=(
                self.OCR_TIMEOUT_SECONDS
                if "OCR_TIMEOUT_SECONDS" in os.environ
                else o.get("timeout", 30)
            ),
        )

        # Duplicate config
        d = self.yaml_config.get("duplicate", {})
        self.duplicate = DuplicateConfig(
            similarity_threshold=d.get("similarity_threshold", 0.85),
            near_duplicate_threshold=d.get("near_duplicate_threshold", 0.75),
            recent_docs_limit=d.get("recent_docs_limit", 500),
            hash_algorithm=d.get("hash_algorithm", "sha256"),
            min_text_length=d.get("min_text_length", 50),
        )

        # SOP templates
        self.sop_defaults: Dict[str, SOPTemplateConfig] = {}
        for key, val in self.yaml_config.get("sop_defaults", {}).items():
            steps = []
            for s in val.get("steps", []):
                steps.append(SOPStepConfig(
                    name=s["name"],
                    description=s.get("description"),
                    required_doc_types=s.get("required_doc_types", []),
                    duration_days=s.get("duration_days", 1),
                    order=s.get("order", 1),
                ))
            self.sop_defaults[key] = SOPTemplateConfig(
                name=val["name"],
                description=val.get("description"),
                document_types=val.get("document_types", []),
                steps=steps,
            )

        # Notifications
        self.notifications = self.yaml_config.get("notifications", {})

        # Cleanup
        self.cleanup = self.yaml_config.get("cleanup", {})

    def _validate(self):
        """Validate critical configuration."""
        validate_runtime_mode(self.ENVIRONMENT, self.DEBUG)
        if not self.ENCRYPTION_KEY and self.ENVIRONMENT == "production":
            logger.warning("ENCRYPTION_KEY not set in production. Sensitive documents will NOT be encrypted.")

        if self.ENVIRONMENT == "production" and not os.getenv("SECRET_KEY"):
            raise ValueError("SECRET_KEY must be explicitly configured in production.")
        if len(self.SECRET_KEY.encode("utf-8")) < 32:
            raise ValueError("SECRET_KEY must contain at least 32 bytes for HS256 signing.")
        if self.BOOTSTRAP_ADMIN_PASSWORD and len(self.BOOTSTRAP_ADMIN_PASSWORD) < 12:
            raise ValueError("BOOTSTRAP_ADMIN_PASSWORD must be at least 12 characters.")
        if self.BACKUP_MINIMUM_RETAINED < 1:
            raise ValueError("BACKUP_MINIMUM_RETAINED must be at least 1.")

        if not 1000 <= self.AI_MAX_INPUT_CHARS <= 1_000_000:
            raise ValueError("AI_MAX_INPUT_CHARS must be between 1000 and 1000000.")
        if not 1_000_000 <= self.ocr.max_file_bytes <= 500 * 1024 * 1024:
            raise ValueError("OCR max_file_bytes must be between 1 MiB and 500 MiB.")
        if not 1 <= self.ocr.max_pdf_pages <= 1000:
            raise ValueError("OCR max_pdf_pages must be between 1 and 1000.")
        if not 1_000_000 <= self.ocr.max_image_pixels <= 200_000_000:
            raise ValueError("OCR max_image_pixels must be between 1M and 200M pixels.")
        if not 5 <= self.ocr.timeout <= 120:
            raise ValueError("OCR timeout must be between 5 and 120 seconds.")

        # Validate storage configuration
        if self.STORAGE_TYPE == "local" and not self.MINIO_ENABLED:
            logger.info("Using local storage (MinIO disabled)")

        # Personal mode safety boundary: both flags must explicitly preserve the
        # read-only source invariant. Do not allow a contradictory configuration
        # where the source is declared writable even though writes are separately disabled.
        if not self.ORIGINAL_READ_ONLY:
            raise ValueError("Unsafe workspace configuration: ORIGINAL_READ_ONLY must remain true in personal local mode.")
        if self.ALLOW_SOURCE_WRITE:
            raise ValueError("Unsafe workspace configuration: ALLOW_SOURCE_WRITE must remain false in personal local mode.")
        if self.SOURCE_ROOT:
            try:
                self.SOURCE_ROOT = self.SOURCE_ROOT.expanduser().resolve()
            except (OSError, RuntimeError, ValueError):
                raise ValueError("Unsafe workspace configuration: SOURCE_ROOT is invalid.") from None
            source = self.SOURCE_ROOT
            working = self.WORKING_ROOT.resolve()
            try:
                overlap = source == working or working.is_relative_to(source) or source.is_relative_to(working)
            except AttributeError:
                overlap = source == working or str(working).startswith(str(source) + os.sep) or str(source).startswith(str(working) + os.sep)
            if overlap:
                raise ValueError("Unsafe workspace configuration: SOURCE_ROOT and WORKING_ROOT must not overlap.")
        auth_state = self.LOCAL_AUTH_STATE_PATH.resolve()
        if self.SOURCE_ROOT:
            source = self.SOURCE_ROOT
            if auth_state == source or auth_state.is_relative_to(source):
                raise ValueError("Unsafe local auth state configuration: LOCAL_AUTH_STATE_PATH must not be inside SOURCE_ROOT.")
        if auth_state == self.WORKING_ROOT.resolve() or auth_state.is_relative_to(self.WORKING_ROOT.resolve()):
            raise ValueError("Unsafe local auth state configuration: LOCAL_AUTH_STATE_PATH must not be inside WORKING_ROOT.")

        working = self.WORKING_ROOT.resolve()
        backup = self.BACKUP_ROOT.resolve()
        if backup == working or backup.is_relative_to(working):
            raise ValueError("Unsafe workspace configuration: BACKUP_ROOT must not be inside WORKING_ROOT.")
        if self.SOURCE_ROOT:
            source = self.SOURCE_ROOT
            if backup == source or backup.is_relative_to(source):
                raise ValueError("Unsafe workspace configuration: BACKUP_ROOT must not be inside SOURCE_ROOT.")
        for root_attr in ("FINAL_ROOT", "QUARANTINE_ROOT"):
            writable_root = getattr(self, root_attr)
            try:
                inside = writable_root.resolve().is_relative_to(working)
            except AttributeError:
                inside = str(writable_root.resolve()).startswith(str(working) + os.sep)
            if not inside:
                raise ValueError(f"Unsafe workspace configuration: {root_attr} must be inside WORKING_ROOT.")

        # Ensure directories exist
        for path_attr in ["WATCH_FOLDER", "PROCESSING_WORKSPACE", "ORGANIZED_ROOT",
                         "DUPLICATE_FOLDER", "SUSPICIOUS_FOLDER", "LOG_DIR"]:
            path = getattr(self, path_attr)
            path.mkdir(parents=True, exist_ok=True)

        logger.info(f"Configuration loaded: environment={self.ENVIRONMENT}, db={self.DATABASE_URL.split('@')[-1] if '@' in self.DATABASE_URL else 'sqlite'}, storage={self.STORAGE_TYPE}")

    def get_supplier_by_alias(self, text: str) -> Optional[SupplierConfig]:
        """Find supplier by matching aliases in text."""
        text_lower = text.lower()
        for supplier in self.suppliers:
            for alias in supplier.aliases:
                if alias.lower() in text_lower:
                    return supplier
        return None

    def get_category_keywords(self) -> Dict[str, List[str]]:
        """Get mapping of category -> keywords."""
        result: Dict[str, List[str]] = {}
        for key, config in self.keyword_mapping.items():
            cat = config.category
            if cat not in result:
                result[cat] = []
            result[cat].extend(config.keywords)
        return result

    def is_sensitive_category(self, category: str) -> bool:
        """Check if a document category requires encryption."""
        for key, config in self.keyword_mapping.items():
            if config.category == category and config.sensitive:
                return True
        return category in ["NRC", "Invoices", "Government"]

    def to_dict(self) -> Dict[str, Any]:
        """Export settings as dictionary (for health checks, debugging)."""
        return {
            "environment": self.ENVIRONMENT,
            "debug": self.DEBUG,
            "database_type": "postgresql" if "postgresql" in self.DATABASE_URL else "sqlite",
            "minio_endpoint": self.MINIO_ENDPOINT,
            "minio_bucket": self.MINIO_BUCKET_NAME,
            "suppliers_count": len(self.suppliers),
            "keyword_mappings": list(self.keyword_mapping.keys()),
            "thresholds": {
                "unknown": self.thresholds.unknown,
                "review": self.thresholds.review,
                "approved": self.thresholds.approved,
            },
            "sop_templates": list(self.sop_defaults.keys()),
        }


# Singleton instance
settings = Settings()
