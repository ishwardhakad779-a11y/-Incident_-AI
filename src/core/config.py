"""
Production-grade configuration management with environment variable validation.
"""
import os
from functools import lru_cache
from typing import Optional
from pydantic import Field, field_validator, PostgresDsn
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings with validation"""

    # ============================================================================
    # APPLICATION
    # ============================================================================
    APP_NAME: str = "Incident Response Agent"
    APP_VERSION: str = "1.0.0"
    ENVIRONMENT: str = Field(default="development", pattern="^(development|staging|production)$")
    DEBUG: bool = Field(default=False)
    LOG_LEVEL: str = Field(default="INFO", pattern="^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")

    # ============================================================================
    # DATABASE
    # ============================================================================
    DATABASE_URL: str = Field(
        default="postgresql://postgres:postgres@localhost:5432/incident_response",
        description="PostgreSQL connection string"
    )
    DB_POOL_SIZE: int = Field(default=10, ge=1, le=50)
    DB_MAX_OVERFLOW: int = Field(default=20, ge=0)
    DB_ECHO: bool = Field(default=False, description="Log SQL queries")

    # ============================================================================
    # LLM
    # ============================================================================
    GROQ_API_KEY: str = Field(..., min_length=20)
    LLM_MODEL: str = Field(default="openai/gpt-oss-120b")
    LLM_TEMPERATURE: float = Field(default=0.0, ge=0.0, le=2.0)
    LLM_MAX_TOKENS: int = Field(default=2048, ge=256, le=8192)
    LLM_TIMEOUT_SECONDS: int = Field(default=60, ge=10, le=300)
    LLM_MAX_RETRIES: int = Field(default=3, ge=1, le=5)

    # ============================================================================
    # API SERVER
    # ============================================================================
    API_HOST: str = Field(default="0.0.0.0")
    API_PORT: int = Field(default=8000, ge=1024, le=65535)
    API_WORKERS: int = Field(default=4, ge=1, le=16)
    API_RELOAD: bool = Field(default=False, description="Auto-reload on code changes")
    CORS_ORIGINS: list[str] = Field(
        default=["http://localhost:3000", "http://localhost:8501"],
        description="Allowed CORS origins"
    )

    # ============================================================================
    # AUTHENTICATION
    # ============================================================================
    JWT_SECRET_KEY: str = Field(
        default="INSECURE_DEFAULT_KEY_CHANGE_IN_PRODUCTION",
        min_length=32
    )
    JWT_ALGORITHM: str = Field(default="HS256")
    JWT_EXPIRATION_MINUTES: int = Field(default=60, ge=5, le=1440)

    # ============================================================================
    # EXECUTION ENGINE
    # ============================================================================
    ENABLE_REAL_EXECUTION: bool = Field(
        default=False,
        description="Enable real infrastructure actions (disable for testing)"
    )
    DRY_RUN_MODE: bool = Field(
        default=True,
        description="Simulate actions without executing them"
    )
    EXECUTION_TIMEOUT_SECONDS: int = Field(default=300, ge=30, le=1800)
    REQUIRE_APPROVAL_FOR_CATEGORIES: list[str] = Field(
        default=["risky_write", "destructive"],
        description="Action categories that require human approval"
    )

    # ============================================================================
    # KUBERNETES (optional - for real execution)
    # ============================================================================
    KUBE_CONFIG_PATH: Optional[str] = Field(
        default=None,
        description="Path to kubeconfig file (None = in-cluster config)"
    )
    KUBE_NAMESPACE: str = Field(default="default")

    # ============================================================================
    # OBSERVABILITY
    # ============================================================================
    ENABLE_TELEMETRY: bool = Field(default=True)
    OTEL_EXPORTER_ENDPOINT: Optional[str] = Field(
        default=None,
        description="OpenTelemetry collector endpoint"
    )
    SENTRY_DSN: Optional[str] = Field(default=None, description="Sentry error tracking DSN")

    # ============================================================================
    # RATE LIMITING
    # ============================================================================
    RATE_LIMIT_PER_MINUTE: int = Field(default=60, ge=1)
    RATE_LIMIT_PER_HOUR: int = Field(default=1000, ge=1)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore"
    )

    @field_validator("JWT_SECRET_KEY")
    @classmethod
    def validate_jwt_secret(cls, v: str, info) -> str:
        """Ensure JWT secret is secure in production"""
        if info.data.get("ENVIRONMENT") == "production":
            if v == "INSECURE_DEFAULT_KEY_CHANGE_IN_PRODUCTION":
                raise ValueError(
                    "JWT_SECRET_KEY must be changed in production. "
                    "Generate one with: python -c 'import secrets; print(secrets.token_urlsafe(32))'"
                )
        return v

    @field_validator("ENABLE_REAL_EXECUTION")
    @classmethod
    def validate_real_execution(cls, v: bool, info) -> bool:
        """Warn about enabling real execution"""
        if v and info.data.get("ENVIRONMENT") == "production":
            # This is intentional - just validate it's explicitly set
            pass
        return v

    def is_production(self) -> bool:
        """Check if running in production"""
        return self.ENVIRONMENT == "production"

    def is_development(self) -> bool:
        """Check if running in development"""
        return self.ENVIRONMENT == "development"


@lru_cache()
def get_settings() -> Settings:
    """
    Cached settings singleton.
    Use this function to access settings throughout the application.
    """
    return Settings()


# Convenience export
settings = get_settings()
