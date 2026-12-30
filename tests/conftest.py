import pytest


@pytest.fixture(autouse=True)
def _no_real_keychain(monkeypatch):
    """Tests never read or write the machine's real keychain (Windows Credential Manager, macOS Keychain)."""
    monkeypatch.setenv("CPQ2RCA_NO_KEYRING", "1")
