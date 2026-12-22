import importlib

import notifier


def test_empty_env_vars_fall_back_to_defaults(monkeypatch):
    for name in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "EMAIL_TO"):
        monkeypatch.setenv(name, "")
    try:
        mod = importlib.reload(notifier)
        assert (mod.SMTP_HOST, mod.SMTP_PORT) == ("smtp.gmail.com", 587)
        assert not mod.is_configured()
    finally:
        monkeypatch.undo()
        importlib.reload(notifier)
