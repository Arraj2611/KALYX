"""
Configuration management for KALYX trading system.
Uses pydantic-settings for environment variable handling.
"""
import os
from typing import Optional
from pydantic_settings import BaseSettings
from pydantic import Field, SecretStr


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""
    
    # Application
    APP_NAME: str = "KALYX Trading System"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = Field(default=False, description="Debug mode")
    
    # Server
    HOST: str = Field(default="0.0.0.0", description="Server host")
    PORT: int = Field(default=8000, description="Server port")
    CORS_ORIGINS: list[str] = Field(
        default=["http://localhost:3000", "http://localhost:3001"],
        description="CORS allowed origins"
    )
    
    # Database
    DATABASE_URL: str = Field(
        default="postgresql://kalyx:kalyx@localhost:5432/kalyx",
        description="PostgreSQL connection URL"
    )
    DATABASE_ECHO: bool = Field(default=False, description="SQLAlchemy echo mode")
    
    # Redis
    REDIS_HOST: str = Field(default="localhost", description="Redis host")
    REDIS_PORT: int = Field(default=6379, description="Redis port")
    REDIS_DB: int = Field(default=0, description="Redis database number")
    REDIS_PASSWORD: Optional[str] = Field(default=None, description="Redis password")
    
    # Zerodha API
    ZERODHA_API_KEY: str = Field(..., description="Zerodha Kite Connect API key")
    ZERODHA_API_SECRET: str = Field(..., description="Zerodha Kite Connect API secret")
    ZERODHA_REQUEST_TOKEN: Optional[str] = Field(
        default=None,
        description="Zerodha request token (provided daily)"
    )
    
    # Security
    SECRET_KEY: str = Field(
        default="change-me-in-production",
        description="Secret key for encryption"
    )
    ENCRYPTION_KEY: Optional[str] = Field(
        default=None,
        description="Key for encrypting stored tokens"
    )
    CONTROL_API_KEY: Optional[str] = Field(
        default=None,
        description="Key required in the X-API-Key header for every trading and control endpoint"
    )
    API_AUTH_DISABLED: bool = Field(
        default=False,
        description="Run the API without a key. Local development only: anyone who can reach it can place orders"
    )
    
    # Risk Management
    MAX_CAPITAL_USAGE_PCT: float = Field(
        default=80.0,
        description="Maximum capital usage percentage"
    )
    MAX_LOSS_PER_DAY: float = Field(
        default=50000.0,
        description="Maximum loss per day in INR"
    )
    MAX_TRADES_PER_DAY: int = Field(
        default=50,
        description="Maximum trades per day"
    )
    
    # LLM Configuration
    LLM_PROVIDER: str = Field(
        default="openai",
        description="LLM provider: openai, anthropic, or ollama"
    )
    OPENAI_API_KEY: Optional[str] = Field(default=None, description="OpenAI API key")
    ANTHROPIC_API_KEY: Optional[str] = Field(default=None, description="Anthropic API key")
    OLLAMA_BASE_URL: str = Field(
        default="http://localhost:11434",
        description="Ollama base URL"
    )
    LLM_MODEL: str = Field(
        default="gpt-4",
        description="LLM model name"
    )
    TELEGRAM_BOT_TOKEN: Optional[str] = Field(default=None, description="Telegram bot token")
    TELEGRAM_CHAT_ID: Optional[str] = Field(default=None, description="Telegram chat ID")
    ACCOUNTS_CONFIG_PATH: str = Field(default="config/accounts.yaml", description="Path to accounts YAML configuration")

    # Intelligence layer (SP3)
    INTELLIGENCE_CONFIG_PATH: str = Field(
        default="config/data_sources.yaml",
        description="Path to intelligence layer data source config"
    )
    INTELLIGENCE_ENABLED: bool = Field(
        default=False,
        description="Globally enable/disable intelligence layer"
    )
    POLYMARKET_PRIVATE_KEY: Optional[str] = Field(
        default=None,
        description="Polymarket wallet private key (read-only mode skips this)"
    )
    POLYMARKET_FUNDER_ADDRESS: Optional[str] = Field(
        default=None,
        description="Polymarket funder address"
    )

    # Logging
    LOG_LEVEL: str = Field(default="INFO", description="Logging level")
    LOG_FORMAT: str = Field(
        default="json",
        description="Log format: json or text"
    )
    
    # Trading
    DEFAULT_INSTRUMENT_TYPE: str = Field(
        default="OPTIDX",
        description="Default instrument type"
    )
    DEFAULT_EXCHANGE: str = Field(default="NFO", description="Default exchange")
    
    # Groww (read from the same env file; SecretStr keeps them out of reprs and dumps)
    GROWW_API_KEY: Optional[SecretStr] = Field(default=None, description="Groww TOTP token")
    GROWW_TOTP_SECRET: Optional[SecretStr] = Field(default=None, description="Groww TOTP secret")

    class Config:
        hide_input_in_errors = True  # a rejected setting must never print its value: these are broker keys
        env_file = os.environ.get("KALYX_ENV_FILE", ".env")  # the tests point this at os.devnull
        env_file_encoding = "utf-8"
        case_sensitive = True


# Global settings instance
settings = Settings()

