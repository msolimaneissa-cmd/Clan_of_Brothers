"""Guard the composition root: registered Discord commands belong to domain cogs."""
import bot


def _walk_commands(commands):
    for command in commands:
        yield command
        yield from _walk_commands(getattr(command, "commands", ()))


def test_every_registered_command_callback_is_owned_by_a_cog():
    commands = list(_walk_commands(bot.bot.tree.get_commands()))
    callbacks = [
        (command.qualified_name, command.callback)
        for command in commands
        if callable(getattr(command, "callback", None))
    ]

    assert callbacks, "the Discord command tree should not be empty"
    misplaced = [
        f"{name}: {callback.__module__}"
        for name, callback in callbacks
        if not callback.__module__.startswith("cogs.")
    ]
    assert not misplaced, "Command definitions belong in cogs, not the composition root: " + ", ".join(misplaced)
