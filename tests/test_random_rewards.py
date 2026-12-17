"""Randomized rewards remain uniform over their inclusive configured bounds."""
import bot


def test_chat_xp_uses_secure_inclusive_bounds(monkeypatch):
    requested = []

    def lowest(stop):
        requested.append(stop)
        return 0

    monkeypatch.setattr(bot.secrets, "randbelow", lowest)
    assert bot._random_xp_amount() == bot.C.XP_MIN
    assert requested[-1] == bot.C.XP_MAX - bot.C.XP_MIN + 1

    def highest(stop):
        requested.append(stop)
        return stop - 1

    monkeypatch.setattr(bot.secrets, "randbelow", highest)
    assert bot._random_xp_amount() == bot.C.XP_MAX
    assert requested[-1] == bot.C.XP_MAX - bot.C.XP_MIN + 1
