from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import List


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_file_encoding='utf-8')

    db_url: str = "postgresql://username:password@localhost:5432/acetariaa"
    cors_origins: str = "http://localhost:5173"
    api_prefix: str = "/api/v1"
    acetaria_auto_seed: int = 0

    # RateGun accounts (app/rg). The Discord values come from .env on the server.
    discord_client_id: str = ""
    discord_client_secret: str = ""
    discord_owner_ids: str = ""  # comma separated Discord user ids
    discord_admin_ids: str = ""
    discord_mod_ids: str = ""
    discord_reviewer_ids: str = ""
    discord_vip_ids: str = ""
    owner_uids: str = ""  # game UIDs whose verified account is an owner
    admin_uids: str = ""  # the same for admins
    # Held at reviewer whatever else grants them, to see the site as a reviewer does.
    reviewer_uids: str = "713491522"
    site_url: str = "https://acetaria.fyi"  # where the site is served from
    api_url: str = "https://api.acetaria.fyi"  # where this API is reached
    enka_courier: str = "https://enka.kenze.workers.dev"

    @property
    def cors_origins_list(self) -> List[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()
