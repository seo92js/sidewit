import re
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LOOPBACK_HOSTS = (
    "localhost",
    "localhost:*",
    "127.0.0.1",
    "127.0.0.1:*",
    "[::1]",
    "[::1]:*",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SIDEWIT_", populate_by_name=True, hide_input_in_errors=True
    )

    # Contexts and Tools are JSON files here (SPEC §11). One instance per directory.
    data_dir: str = "/data"
    api_key: SecretStr | None = None
    mcp_enabled: bool = False
    mcp_key: SecretStr | None = None
    # Host headers the REST API and web UI answer (DNS-rebinding defence). `name:*` allows any
    # port and `*` allows every Host. /mcp uses mcp_allowed_hosts, written the same way;
    # /api/v1/health is exempt.
    allowed_hosts: list[str] = Field(default_factory=lambda: list(LOOPBACK_HOSTS))
    mcp_allowed_hosts: list[str] = Field(default_factory=lambda: list(LOOPBACK_HOSTS))
    # Origin headers /mcp accepts: none by default. Non-browser clients omit Origin. `:*` allows
    # any port and `*` every Origin, as for hosts.
    mcp_allowed_origins: list[str] = Field(default_factory=list)
    admin_username: str = Field(default="admin", min_length=1, max_length=128)
    admin_password: SecretStr = Field(default=SecretStr("admin"), min_length=1, max_length=1024)
    admin_cookie_secure: bool = False
    # Recent Generations kept in memory (never written to disk).
    generation_history: int = Field(default=200, ge=1, le=10000)

    llm_provider: Literal["openai", "gemini"] | None = None
    llm_model: str | None = None
    openai_api_key: SecretStr | None = Field(default=None, validation_alias="OPENAI_API_KEY")
    gemini_api_key: SecretStr | None = Field(default=None, validation_alias="GEMINI_API_KEY")
    # OpenAI-compatible endpoint (vLLM, Ollama, an internal gateway) for provider "openai".
    # The key is optional with a base URL; servers without authentication ignore it.
    openai_base_url: str | None = None

    @field_validator(
        "api_key",
        "mcp_key",
        "llm_provider",
        "llm_model",
        "openai_api_key",
        "gemini_api_key",
        "openai_base_url",
        mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        # docker compose passes unset variables as empty strings.
        return None if value == "" else value

    @field_validator("openai_base_url")
    @classmethod
    def _openai_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        # urlsplit silently drops some whitespace; validate and keep the same stripped text.
        value = value.strip()
        parsed = urlsplit(value)
        try:
            _ = parsed.port  # validates the port
        except ValueError as e:
            raise ValueError("OpenAI base URL has an invalid port") from e
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("OpenAI base URL must be an absolute http(s) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            # Credentials belong in OPENAI_API_KEY, where they are masked in errors and logs.
            raise ValueError("OpenAI base URL must not include credentials, query or fragment")
        return value.rstrip("/")

    @field_validator("allowed_hosts", "mcp_allowed_hosts")
    @classmethod
    def _host_list(cls, value: list[str]) -> list[str]:
        hosts = [host.strip().lower() for host in value]
        if not hosts:
            raise ValueError("Allowed hosts must not be empty")
        for host in hosts:
            name = host.removesuffix(":*")
            if host != "*" and (
                not name or "*" in name or "/" in name or any(c.isspace() for c in name)
            ):
                # A URL or a wildcard domain would silently never match a Host header.
                raise ValueError(
                    f"Allowed host {host!r} must be a Host value such as 'example.com', "
                    "'example.com:8443' or 'example.com:*', or '*'"
                )
        return hosts

    @field_validator("mcp_allowed_origins")
    @classmethod
    def _origin_list(cls, value: list[str]) -> list[str]:
        origins = [origin.strip().lower() for origin in value]
        for origin in origins:
            if origin != "*" and not re.fullmatch(r"[a-z][a-z0-9+.-]*://[^\s/*]+(:\*)?", origin):
                # Browsers send no path or trailing slash, so such an entry would never match.
                raise ValueError(
                    f"Allowed origin {origin!r} must be an Origin value such as "
                    "'https://client.example.com' or 'http://localhost:*', or '*'"
                )
        return origins

    @field_validator("admin_username", "admin_password", mode="before")
    @classmethod
    def _admin_defaults(cls, value: object) -> object:
        return "admin" if value == "" else value

    @field_validator("admin_username")
    @classmethod
    def _admin_username(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("Admin username must not contain surrounding whitespace")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
