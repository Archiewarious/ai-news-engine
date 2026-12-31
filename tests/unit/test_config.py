from decimal import Decimal

import pytest

from app.config import load_settings

REQUIRED = {
    "DATABASE_URL": "postgresql://u:p@postgres/cw",
    "TELEGRAM_BOT_TOKEN": "t",
    "ANTHROPIC_API_KEY": "k",
    "ADMIN_IDS": "1, 2",
}
DRY = {**REQUIRED, "TEST_CHAT_ID": "-100123"}


def test_load_settings_parses_env():
    s = load_settings({**DRY, "PUBLISH_MODE": "dry_run"})
    assert s.admin_ids == (1, 2)
    assert s.test_chat_id == -100123 and s.publish_mode == "dry_run"
    assert s.budget_usd == Decimal("40")          # BUDGET_USD по умолчанию
    assert s.owner_langs == ("uk", "ru") and s.owner_tz == "Europe/Kyiv"


def test_owner_settings_are_read():
    s = load_settings({**DRY, "OWNER_LANGS": "en, es", "OWNER_TZ": "America/New_York"})
    assert s.owner_langs == ("en", "es") and s.owner_tz == "America/New_York"


def test_load_settings_rejects_bad_mode():
    with pytest.raises(ValueError, match="PUBLISH_MODE"):
        load_settings({**REQUIRED, "PUBLISH_MODE": "prod"})


def test_live_mode_needs_no_test_chat():
    s = load_settings({**REQUIRED, "PUBLISH_MODE": "live"})
    assert s.test_chat_id is None


def test_dry_run_needs_test_chat():
    with pytest.raises(ValueError, match="TEST_CHAT_ID"):
        load_settings({**REQUIRED, "PUBLISH_MODE": "dry_run"})


@pytest.mark.parametrize("key", sorted(REQUIRED))
def test_missing_required_variable(key):
    env = {k: v for k, v in DRY.items() if k != key}
    with pytest.raises(ValueError, match=key):
        load_settings(env)


@pytest.mark.parametrize("value", ["abc", "0", "-5"])
def test_bad_budget(value):
    with pytest.raises(ValueError, match="BUDGET_USD"):
        load_settings({**DRY, "BUDGET_USD": value})


def test_bad_owner_langs():
    with pytest.raises(ValueError, match="OWNER_LANGS"):
        load_settings({**DRY, "OWNER_LANGS": "uk,de"})


def test_bad_owner_tz():
    with pytest.raises(ValueError, match="OWNER_TZ"):
        load_settings({**DRY, "OWNER_TZ": "Europe/Atlantis"})


def test_repr_hides_secrets():
    s = load_settings({**DRY, "TELEGRAM_BOT_TOKEN": "123:SECRET-TOKEN", "ANTHROPIC_API_KEY": "sk-ant-SECRET",
                       "DATABASE_URL": "postgresql://u:DBPASS@postgres/cw", "THREADS_APP_SECRET": "TH-SECRET"})
    text = repr(s)
    for secret in ("SECRET-TOKEN", "sk-ant-SECRET", "DBPASS", "TH-SECRET"):
        assert secret not in text
    assert "admin_ids=(1, 2)" in text
