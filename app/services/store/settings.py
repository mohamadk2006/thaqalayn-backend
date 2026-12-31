"""The stores' settings. A store without all of its settings is switched off (503)."""

from __future__ import annotations

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config import REPO_ROOT


class StoreSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env", env_file_encoding="utf-8", extra="ignore",
        env_ignore_empty=True,
    )  # fmt: skip

    # App Store Connect > Users and Access > Integrations > In-App Purchase: the .p8 file's text
    # ("\n" for line breaks is accepted), its key id and the issuer id. Not the push key.
    apple_iap_key: SecretStr = SecretStr("")
    apple_iap_key_id: str = ""
    apple_iap_issuer_id: str = ""
    apple_bundle_id: str = ""
    apple_app_id: int | None = None  # the app's number ("Apple ID" in App Information)

    google_play_package: str = ""
    google_play_service_account: SecretStr = SecretStr("")  # the JSON key file's text
    # The Pub/Sub push subscription: its audience and the service account that signs its calls
    google_push_audience: str = ""
    google_push_account: str = ""

    # Accounts that get plus from a test purchase, beside REVIEW_EMAIL (comma-separated emails)
    store_test_emails: str = ""

    def apple_ready(self) -> bool:
        return bool(
            self.apple_iap_key.get_secret_value()
            and self.apple_iap_key_id
            and self.apple_iap_issuer_id
            and self.apple_bundle_id
            and self.apple_app_id
        )

    def google_ready(self) -> bool:
        return bool(
            self.google_play_package
            and self.google_play_service_account.get_secret_value()
            and self.google_push_audience
            and self.google_push_account
        )

    def test_accounts(self, review_email: str) -> set[str]:
        emails = [*self.store_test_emails.split(","), review_email]
        return {e.strip().lower() for e in emails if e.strip()}


@lru_cache
def get_store_settings() -> StoreSettings:
    return StoreSettings()
