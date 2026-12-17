"""Profile/leaderboard slash commands are defined by their domain module."""
import bot


def test_profile_commands_are_owned_and_keep_their_guild_scope():
    assert bot.bot.tree.get_command("profile") is bot.profile_cmd
    assert bot.bot.tree.get_command("leaderboard") is bot.leaderboard_cmd
    assert bot.profile_cmd.callback.__module__ == "cogs.profile_leaderboard"
    assert bot.leaderboard_cmd.callback.__module__ == "cogs.profile_leaderboard"
    assert bot.profile_cmd.guild_only
    assert bot.leaderboard_cmd.guild_only
    assert {choice.value for choice in bot.leaderboard_cmd._params["period"].choices} == {
        "all", "month", "week",
    }
