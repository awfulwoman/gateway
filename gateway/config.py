from typing import Annotated
from pydantic import BaseModel, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _split_csv(v):
    return [t.strip() for t in v.split(",") if t.strip()] if isinstance(v, str) else v


class EbayConfig(BaseModel):
    """Backs the eBay tools, which call eBay's Browse API directly with an
    application (client-credentials) token — no eBay user login involved.
    Keys come from a production keyset at developer.ebay.com. `marketplace`
    is used when the input carries no domain to infer one from (a bare item
    ID, or a search)."""
    client_id: str = ""
    client_secret: str = ""
    marketplace: str = "EBAY_DE"


class MicropubConfig(BaseModel):
    """micropub-server (indie.awfulwoman.com). The token needs the `draft update media`
    scopes and not `delete`, so agents can only create and edit drafts."""
    base_url: str = ""
    token: str = ""


class WebmentionsConfig(BaseModel):
    """webmention-server (webmention.awfulwoman.com). The token is its admin API token. The tools
    only use the review and send calls, never the rules or deletion."""
    base_url: str = ""
    token: str = ""


class OwnTracksConfig(BaseModel):
    base_url: str = ""
    username: str = ""
    password: str = ""
    owntracks_user: str = ""
    owntracks_device: str = ""


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 4000
    # Each entry is `label:secret` or a bare secret (see gateway.auth.parse_clients).
    auth_tokens: Annotated[list[str], NoDecode] = []

    @field_validator("auth_tokens", mode="before")
    @classmethod
    def _split_tokens(cls, v):
        return _split_csv(v)


class UsageLogConfig(BaseModel):
    """Per-request `/mcp` usage logging. Always writes to stdout (lines prefixed
    `usage `); also appends pure JSONL to `path` when set, rotating it."""
    enabled: bool = True
    path: str = ""
    max_bytes: int = 10_485_760
    backups: int = 5


class Config(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GATEWAY_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
    )

    ebay: EbayConfig = EbayConfig()
    micropub: MicropubConfig = MicropubConfig()
    webmentions: WebmentionsConfig = WebmentionsConfig()
    owntracks: OwnTracksConfig = OwnTracksConfig()
    server: ServerConfig = ServerConfig()
    usage_log: UsageLogConfig = UsageLogConfig()
