"""Configuration loading and validation using Pydantic and PyYAML."""

import os
from pathlib import Path
from typing import Any, Dict, List, Optional
import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from app.core.exceptions import ConfigurationError


class StorageConfig(BaseModel):
    data_dir: Path = Path("data")
    raw_dir: Path = Path("data/raw")
    processed_dir: Path = Path("data/processed")
    logs_dir: Path = Path("logs")
    temp_dir: Path = Path("tmp")


class ExecutionConfig(BaseModel):
    default_date_rule: str = "yesterday"
    idempotency_enabled: bool = True
    allow_partial_runs: bool = False
    max_retries: int = 3
    retry_backoff_seconds: int = 5


class ValidationPolicyConfig(BaseModel):
    halt_on_critical_failure: bool = True
    on_unresolved_employee_code: str = "FLAG_AND_CONTINUE"
    on_duplicate_records: str = "FLAG_AND_DEDUPLICATE"


class SecurityConfig(BaseModel):
    redact_sensitive_logs: bool = True
    sensitive_keys: List[str] = Field(default_factory=lambda: [
        "password", "secret", "token", "session_id", "jsessionid", "cookie", "authorization"
    ])


class AppSettings(BaseModel):
    name: str = "pothys-reporting-automation"
    version: str = "0.1.0"
    timezone: str = "Asia/Kolkata"
    environment: str = "development"


class WhatsAppConfig(BaseModel):
    enabled: bool = False
    api_provider: str = "meta_cloud_api"
    dry_run: bool = True
    rate_limit_per_minute: int = 20
    default_recipients: List[str] = Field(default_factory=list)
    recipient: Optional[str] = None
    phone_number_id: Optional[str] = None
    api_token: Optional[str] = None
    api_version: str = "v21.0"
    delivery_mode: str = "template"  # "template" (Meta business-initiated) or "session" (free-form media)
    template_enrollment_name: Optional[str] = "psm_enrollment_report"
    template_closing_name: Optional[str] = "psm_closing_report"
    template_name: Optional[str] = None
    template_language: str = "en_US"
    timeout_seconds: int = 30
    history_file: Path = Path("data/delivery/delivery_history.json")


class TelegramConfig(BaseModel):
    enabled: bool = False
    dry_run: bool = True
    bot_token: Optional[str] = None
    chat_id: Optional[str] = None
    chat_ids: List[str] = Field(default_factory=list)
    timeout_seconds: int = 30
    rate_limit_per_minute: int = 30
    history_file: Path = Path("data/delivery/telegram_history.json")


class DigiScheduleConfig(BaseModel):
    start_time: str = "11:00"
    readiness_deadline: str = "11:30"
    cutoff_time: str = "12:30"
    retry_interval_minutes: int = 15
    max_retries: int = 6
    history_file: Path = Path("data/delivery/digi_validation_history.json")


class AppConfig(BaseModel):
    app: AppSettings = Field(default_factory=AppSettings)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    validation_policy: ValidationPolicyConfig = Field(default_factory=ValidationPolicyConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    whatsapp: WhatsAppConfig = Field(default_factory=WhatsAppConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    digi_schedule: DigiScheduleConfig = Field(default_factory=DigiScheduleConfig)

    @property
    def name(self) -> str:
        return self.app.name

    @property
    def version(self) -> str:
        return self.app.version

    @property
    def timezone(self) -> str:
        return self.app.timezone

    @property
    def environment(self) -> str:
        return self.app.environment


class InnervexAuthConfig(BaseModel):
    strategy: str = "session_cookie"
    login_endpoint: Optional[str] = "/login.ispx"
    login_page: str = "/signin.ispx"
    login_action: str = "Sign in"
    login_method: str = "POST"
    username_field: str = "username"
    password_field: str = "password"
    session_cookie_name: str = "JSESSIONID"
    env_username_key: str = "INNERVEX_USERNAME"
    env_password_key: str = "INNERVEX_PASSWORD"


class InnervexConfig(BaseModel):
    base_url: str = "http://192.168.5.213:4499"
    timeout_seconds: int = 60
    max_retries: int = 3
    backoff_factor: float = 2.0
    default_headers: Dict[str, str] = Field(default_factory=dict)
    auth: InnervexAuthConfig = Field(default_factory=InnervexAuthConfig)
    endpoints: Dict[str, str] = Field(default_factory=dict)


class ReportItemConfig(BaseModel):
    report_id: str
    display_name: str
    endpoint_key: str
    innervex_action: str
    scheme_name: str
    subschemes: List[str] = Field(default_factory=list)
    showroom_mode: str = "ALL_31"
    emp_code_filter: str = "All"
    promo_code_filter: str = "All"
    export_mode: str = "EXPORT"
    preamble_rows: int = 3
    raw_expected_column_count: int = 21
    output_columns: List[str] = Field(default_factory=list)
    discard_columns: List[str] = Field(default_factory=list)
    target_sheet_tab_prefix: str
    deduplication_key: str = "MSNO"


class ScreenshotTargetConfig(BaseModel):
    target_id: str
    display_name: str
    workbook_env_key: str
    workbook_name: str
    worksheet_name: str
    candidate_range: str
    validated_range: str
    title_pattern: str
    filename_prefix: str


class ScreenshotsConfig(BaseModel):
    output_dir: str = "data/screenshots"
    dpi: int = 200
    padding: int = 20
    targets: Dict[str, ScreenshotTargetConfig] = Field(default_factory=dict)


class ReportsConfig(BaseModel):
    reports: Dict[str, ReportItemConfig] = Field(default_factory=dict)
    screenshots: Optional[ScreenshotsConfig] = None


class LocationNamingConfig(BaseModel):
    store_suffix: str = ""
    ecomm_suffix: str = " ECOMM"


class MappingsConfig(BaseModel):
    employee_to_branch: Dict[str, str] = Field(default_factory=dict)
    showroom_codes: List[str] = Field(default_factory=list)
    special_locations: Dict[str, str] = Field(default_factory=dict)
    location_naming: Dict[str, LocationNamingConfig] = Field(default_factory=dict)
    employee_registry_path: str = "config/employee_mapping.json"
    allow_digital_fallback: bool = True


class TargetsConfig(BaseModel):
    fiscal_year: str = "2026-2027"
    q2: Dict[str, float] = Field(default_factory=dict)
    h1_multiplier: float = 2.0
    calculation_rules: Dict[str, str] = Field(default_factory=dict)


class AppConfigBundle(BaseModel):
    """Aggregate configuration bundle holding all subsystem settings."""
    project_root: Path
    app: AppConfig
    innervex: InnervexConfig
    reports: ReportsConfig
    mappings: MappingsConfig
    targets: TargetsConfig

    def get_report(self, report_id: str) -> ReportItemConfig:
        if report_id not in self.reports.reports:
            raise ConfigurationError(f"Report definition '{report_id}' not found in reports.yaml")
        return self.reports.reports[report_id]

    def get_screenshot_target(self, target_id: str) -> ScreenshotTargetConfig:
        if not self.reports.screenshots or target_id not in self.reports.screenshots.targets:
            raise ConfigurationError(f"Screenshot target '{target_id}' not found in reports.yaml")
        return self.reports.screenshots.targets[target_id]


def _read_yaml(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise ConfigurationError(f"Required configuration file not found at: {path}")
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = yaml.safe_load(f) or {}
            return content
    except Exception as e:
        raise ConfigurationError(f"Failed to parse YAML file {path}: {e}") from e


def load_config(project_root: Optional[Path] = None) -> AppConfigBundle:
    """Load, validate, and return the complete configuration bundle."""
    if project_root is None:
        # Defaults to parent directory of app/
        project_root = Path(__file__).resolve().parent.parent.parent

    # Load environment variables from .env if present (root and scripts/ fallback)
    env_file = project_root / ".env"
    if env_file.is_file():
        load_dotenv(dotenv_path=env_file)
    scripts_env = project_root / "scripts" / ".env"
    if scripts_env.is_file():
        load_dotenv(dotenv_path=scripts_env)

    config_dir = project_root / "config"

    app_data = _read_yaml(config_dir / "app.yaml")
    innervex_data = _read_yaml(config_dir / "innervex.yaml")
    reports_data = _read_yaml(config_dir / "reports.yaml")
    mappings_data = _read_yaml(config_dir / "mappings.yaml")
    targets_data = _read_yaml(config_dir / "targets.yaml")

    # Support environment variable override for base URL
    if os.getenv("INNERVEX_BASE_URL"):
        innervex_data.setdefault("innervex", {})["base_url"] = os.getenv("INNERVEX_BASE_URL")

    # Support WhatsApp environment variable overrides
    if "whatsapp" not in app_data:
        app_data["whatsapp"] = {}
    wa_data = app_data["whatsapp"]
    if os.getenv("WHATSAPP_ENABLED") is not None:
        wa_data["enabled"] = os.getenv("WHATSAPP_ENABLED", "").lower() in ("true", "1", "yes")
    if os.getenv("WHATSAPP_DRY_RUN") is not None:
        wa_data["dry_run"] = os.getenv("WHATSAPP_DRY_RUN", "").lower() in ("true", "1", "yes")
    if os.getenv("WHATSAPP_RECIPIENT"):
        wa_data["recipient"] = os.getenv("WHATSAPP_RECIPIENT")
    if os.getenv("WHATSAPP_PHONE_NUMBER_ID"):
        wa_data["phone_number_id"] = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
    if os.getenv("WHATSAPP_API_TOKEN"):
        wa_data["api_token"] = os.getenv("WHATSAPP_API_TOKEN")
    if os.getenv("WHATSAPP_DELIVERY_MODE"):
        wa_data["delivery_mode"] = os.getenv("WHATSAPP_DELIVERY_MODE")
    if os.getenv("WHATSAPP_ENROLLMENT_TEMPLATE"):
        wa_data["template_enrollment_name"] = os.getenv("WHATSAPP_ENROLLMENT_TEMPLATE")
    if os.getenv("WHATSAPP_CLOSING_TEMPLATE"):
        wa_data["template_closing_name"] = os.getenv("WHATSAPP_CLOSING_TEMPLATE")
    if os.getenv("WHATSAPP_TEMPLATE_NAME"):
        wa_data["template_name"] = os.getenv("WHATSAPP_TEMPLATE_NAME")
    if os.getenv("WHATSAPP_TEMPLATE_LANGUAGE"):
        wa_data["template_language"] = os.getenv("WHATSAPP_TEMPLATE_LANGUAGE")
    if os.getenv("WHATSAPP_API_VERSION"):
        wa_data["api_version"] = os.getenv("WHATSAPP_API_VERSION")

    # Support Telegram environment variable overrides
    if "telegram" not in app_data:
        app_data["telegram"] = {}
    tg_data = app_data["telegram"]
    if os.getenv("TELEGRAM_ENABLED") is not None:
        tg_data["enabled"] = os.getenv("TELEGRAM_ENABLED", "").lower() in ("true", "1", "yes")
    if os.getenv("TELEGRAM_DRY_RUN") is not None:
        tg_data["dry_run"] = os.getenv("TELEGRAM_DRY_RUN", "").lower() in ("true", "1", "yes")
    if os.getenv("TELEGRAM_BOT_TOKEN"):
        tg_data["bot_token"] = os.getenv("TELEGRAM_BOT_TOKEN")

    parsed_chat_ids: List[str] = []
    raw_chat_ids = os.getenv("TELEGRAM_CHAT_IDS")
    if raw_chat_ids:
        for cid in raw_chat_ids.split(","):
            cid_s = cid.strip()
            if cid_s and cid_s not in parsed_chat_ids:
                parsed_chat_ids.append(cid_s)

    raw_chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if raw_chat_id:
        for cid in str(raw_chat_id).split(","):
            cid_s = cid.strip()
            if cid_s and cid_s not in parsed_chat_ids:
                parsed_chat_ids.append(cid_s)

    if parsed_chat_ids:
        tg_data["chat_ids"] = parsed_chat_ids
        tg_data["chat_id"] = parsed_chat_ids[0]

    if os.getenv("TELEGRAM_TIMEOUT_SECONDS"):
        try:
            tg_data["timeout_seconds"] = int(os.getenv("TELEGRAM_TIMEOUT_SECONDS"))
        except ValueError:
            pass

    app_config = AppConfig(**app_data)
    innervex_config = InnervexConfig(**innervex_data.get("innervex", {}))
    reports_config = ReportsConfig(**reports_data)
    mappings_config = MappingsConfig(**mappings_data)
    targets_config = TargetsConfig(**targets_data.get("targets", {}))

    return AppConfigBundle(
        project_root=project_root,
        app=app_config,
        innervex=innervex_config,
        reports=reports_config,
        mappings=mappings_config,
        targets=targets_config,
    )
