from typing import List, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field

class ScraperSettings(BaseSettings):
    """
    Centralized configuration for the scraper framework using Pydantic Settings.
    This allows loading from environment variables automatically.
    """
    model_config = SettingsConfigDict(env_prefix="SCRAPER_", env_file=".env", extra="ignore")

    timeout: int = Field(default=15, description="Timeout for network requests in seconds")
    pool_size: int = Field(default=10, description="Max concurrent requests allowed")
    max_retries: int = Field(default=5, description="Number of retries for failed requests")
    user_agent: str = Field(
        default="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
        description="Default User-Agent header"
    )
    proxies: List[str] = Field(default_factory=list, description="List of proxy URLs")
    proxy_countries: Optional[List[str]] = Field(
        default=None,
        description="Proxy exit country codes (ISO alpha-2, lowercase). None uses the airline default; an empty list disables country targeting.",
    )
    chunk_days: Optional[int] = Field(
        default=None,
        description="Date range chunk size in days (None uses airline default)"
    )
    backoff_base_s: float = Field(
        default=1.0,
        description="Base delay in seconds for exponential retry backoff"
    )
    backoff_max_s: Optional[float] = Field(
        default=None,
        description="Maximum delay in seconds for retry backoff (None for uncapped)"
    )
    rate_limit_rps: Optional[float] = Field(
        default=None,
        description="Max outbound requests per second per scraper instance (None disables rate limiting)"
    )
    
    # Example: SCRAPER_PROXIES="http://p1,http://p2" will be parsed automatically

# Global settings instance
settings = ScraperSettings()
