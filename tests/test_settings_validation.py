"""Environment parsing and startup guards, with synthetic settings and databases."""
import pytest

import settings


def test_dotenv_quotes_expansion_and_process_environment_precedence(tmp_path, monkeypatch):
    env_file = tmp_path / 'example.env'
    env_file.write_text('CB_SETTING_BASE=example\nCB_SETTING_QUOTED="hello ${CB_SETTING_BASE}"\n', encoding='utf-8')
    monkeypatch.setenv('CB_SETTING_BASE', 'process')
    monkeypatch.delenv('CB_SETTING_QUOTED', raising=False)
    settings.load_environment(env_file)
    import os
    assert os.environ['CB_SETTING_BASE'] == 'process'
    assert os.environ['CB_SETTING_QUOTED'] == 'hello process'
    monkeypatch.delenv('CB_SETTING_QUOTED', raising=False)


@pytest.mark.parametrize('value', ['letters', '-1', '1.5', '9999999999999999999999', '١'])
def test_invalid_integer_has_clear_error_without_echoing_value(monkeypatch, value):
    monkeypatch.setenv('GUILD_ID', value)
    with pytest.raises(settings.ConfigurationError, match='GUILD_ID') as error:
        settings.env_int('GUILD_ID')
    assert value not in str(error.value)


def test_identity_lists_are_validated_and_deduplicated(monkeypatch):
    monkeypatch.setenv('OWNER_IDS', '1, 2,1')
    assert settings.env_ids('OWNER_IDS') == {1, 2}
    for invalid in ('1,x', '1,,2', '0', '-1', '999999999999999999999'):
        monkeypatch.setenv('OWNER_IDS', invalid)
        with pytest.raises(settings.ConfigurationError, match='OWNER_IDS'):
            settings.env_ids('OWNER_IDS')


def test_startup_fails_closed_without_owner_or_strict_primary_guild():
    with pytest.raises(settings.ConfigurationError, match='OWNER_IDS'):
        settings.validate_startup(set(), 0, True)
    with pytest.raises(settings.ConfigurationError, match='PRIMARY_GUILD_ID'):
        settings.validate_startup({1}, 0, True)
    settings.validate_startup({1}, 2, True)
    settings.validate_startup({1}, 0, False)


def test_bot_start_does_not_connect_without_required_identity(tmp_path, monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setenv('DB_FILE', str(tmp_path / 'synthetic.sqlite'))
    import bot

    monkeypatch.setattr(bot.C, 'TOKEN', 'synthetic')
    monkeypatch.setattr(bot.C, 'OWNER_IDS', set())
    monkeypatch.setattr(bot.C, 'PRIMARY_GUILD_ID', 0)
    monkeypatch.setattr(bot.C, 'STRICT_GUILD_LOCK', True)
    run = Mock()
    monkeypatch.setattr(bot.bot, 'run', run)
    with pytest.raises(settings.ConfigurationError, match='OWNER_IDS'):
        bot.start_bot()
    run.assert_not_called()
    monkeypatch.setattr(bot.C, 'OWNER_IDS', {1})
    with pytest.raises(settings.ConfigurationError, match='PRIMARY_GUILD_ID'):
        bot.start_bot()
    run.assert_not_called()
    monkeypatch.setattr(bot.C, 'PRIMARY_GUILD_ID', 1)
    bot.start_bot()
    run.assert_called_once_with('synthetic')
