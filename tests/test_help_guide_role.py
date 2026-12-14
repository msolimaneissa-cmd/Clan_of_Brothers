"""Role-aware help is advisory and never authorizes actions."""
from unittest.mock import MagicMock, patch

import discord

import bot


def test_unverified_starts_with_verification_only():
    member = MagicMock(spec=discord.Member)
    member.guild = MagicMock()
    member.roles = []
    with (patch.object(bot, '_detect_member_rank_info', return_value=(1, False, 'Member', 0)),
          patch.object(bot, 'get_role', return_value=None)):
        sections = bot._allowed_help_sections(member)
    assert [section[0] for section in sections] == ['start']
    assert 'التفعيل' in str(sections)
    assert '/wipe' not in str(sections)


def test_staff_and_streamer_sections_follow_level():
    member = MagicMock(spec=discord.Member)
    member.guild = MagicMock()
    member.roles = []
    with patch.object(bot, '_detect_member_rank_info', return_value=(2, True, 'Support', 0)):
        keys = [entry[0] for entry in bot._allowed_help_sections(member)]
    assert '2' in keys and 'streamer' in keys
    assert '3' not in keys and '4' not in keys and '5' not in keys
