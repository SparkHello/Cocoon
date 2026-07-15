from __future__ import annotations

import os
from typing import Final

import keyring


SERVICE_NAME: Final = "BiliLens"


class CredentialStore:
    """Reads secrets from Windows Credential Manager, with env only for development."""

    ENV_NAMES = {
        "bili_cookie": "BILILENS_BILI_COOKIE",
        "deepseek_api_key": "BILILENS_DEEPSEEK_API_KEY",
        "kimi_api_key": "BILILENS_KIMI_API_KEY",
    }

    def get(self, name: str) -> str | None:
        try:
            value = keyring.get_password(SERVICE_NAME, name)
        except keyring.errors.KeyringError:
            value = None
        return value or os.getenv(self.ENV_NAMES.get(name, "")) or None

    def set(self, name: str, value: str) -> None:
        if name not in self.ENV_NAMES:
            raise KeyError(name)
        keyring.set_password(SERVICE_NAME, name, value)

    def delete(self, name: str) -> None:
        try:
            keyring.delete_password(SERVICE_NAME, name)
        except keyring.errors.PasswordDeleteError:
            pass
