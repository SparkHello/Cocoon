from __future__ import annotations

import keyring
import keyring.errors
import pytest


@pytest.fixture(autouse=True)
def hermetic_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests must never observe or mutate the developer's real credential store."""
    store: dict[tuple[str, str], str] = {}

    def set_password(service: str, name: str, value: str) -> None:
        store[(service, name)] = value

    def delete_password(service: str, name: str) -> None:
        if (service, name) not in store:
            raise keyring.errors.PasswordDeleteError(name)
        del store[(service, name)]

    monkeypatch.setattr(keyring, "get_password", lambda service, name: store.get((service, name)))
    monkeypatch.setattr(keyring, "set_password", set_password)
    monkeypatch.setattr(keyring, "delete_password", delete_password)
    for variable in ("COCOON_BILI_COOKIE", "COCOON_DEEPSEEK_API_KEY", "COCOON_KIMI_API_KEY"):
        monkeypatch.delenv(variable, raising=False)
