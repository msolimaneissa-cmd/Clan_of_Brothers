"""Regression tests for moderator-facing warning delivery messages."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-moderation-message-tests-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "bot.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')


def _warnings_db():
    # check_same_thread=False يعكس اتصال الإنتاج (SharedConnection):
    # مسارات clearwarn تُنفّذ عبر asyncio.to_thread خارج حلقة الأحداث.
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute("""CREATE TABLE warnings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        reason TEXT NOT NULL, by_id INTEGER NOT NULL, created_at REAL NOT NULL)""")
    db.commit()
    return db


class WarningMessageTests(unittest.IsolatedAsyncioTestCase):
    def _interaction(self, target, actor, guild_name="Clan Test"):
        return SimpleNamespace(
            guild_id=7,
            guild=SimpleNamespace(id=7, name=guild_name),
            user=actor,
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    async def test_long_reason_is_bounded_in_dm_without_truncating_saved_record(self):
        db = _warnings_db()
        reason = "R" * 3000
        actor = SimpleNamespace(id=1, mention="<@1>")
        target = SimpleNamespace(bot=False, id=2, mention="<@2>", send=AsyncMock())
        interaction = self._interaction(target, actor)

        with (patch.object(bot, "_db", db),
              patch.object(bot, "staff_level", side_effect=lambda member: 3 if member is actor else 1),
              patch.object(bot, "log_action", new=AsyncMock())):
            await bot.warn_cmd.callback(interaction, target, reason)

        dm_text = target.send.await_args.args[0]
        self.assertLessEqual(len(dm_text), 2000)
        self.assertIn("…", dm_text)
        self.assertEqual(db.execute("SELECT reason FROM warnings").fetchone()[0], reason)
        db.close()

    async def test_warnings_embed_keeps_description_within_discord_limit(self):
        db = _warnings_db()
        db.executemany(
            "INSERT INTO warnings (guild_id, user_id, reason, by_id, created_at) "
            "VALUES (7, 2, ?, 1, 0)",
            [("R" * 300,) for _ in range(15)],
        )
        member = SimpleNamespace(id=2, mention="<@2>", display_name="Member")
        interaction = SimpleNamespace(
            guild_id=7,
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        with patch.object(bot, "_db", db):
            await bot.warnings_cmd.callback(interaction, member)

        embed = interaction.response.send_message.await_args.kwargs["embed"]
        self.assertLessEqual(len(embed.description), 4096)
        self.assertIn("…", embed.description)
        db.close()

    async def test_failed_dm_is_reported_without_claiming_delivery(self):
        db = _warnings_db()
        actor = SimpleNamespace(id=1, mention="<@1>")
        target = SimpleNamespace(bot=False, id=2, mention="<@2>", send=AsyncMock())
        target.send.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "DMs are closed")
        interaction = self._interaction(target, actor)

        with (patch.object(bot, "_db", db),
              patch.object(bot, "staff_level", side_effect=lambda member: 3 if member is actor else 1),
              patch.object(bot, "log_action", new=AsyncMock())):
            await bot.warn_cmd.callback(interaction, target, "اختبار")

        response_text = interaction.followup.send.await_args.args[0]
        self.assertIn("تعذّر إرسال الخاص", response_text)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM warnings").fetchone()[0], 1)
        db.close()

    async def test_warning_id_matches_clearwarn_identifier_after_deletion(self):
        db = _warnings_db()
        db.execute("INSERT INTO warnings (guild_id,user_id,reason,by_id,created_at) VALUES (7,2,'old',1,0)")
        db.execute("DELETE FROM warnings")
        db.commit()
        actor = SimpleNamespace(id=1, mention='<@1>')
        target = SimpleNamespace(bot=False, id=2, mention='<@2>', send=AsyncMock())
        interaction = self._interaction(target, actor)
        with (patch.object(bot, '_db', db),
              patch.object(bot, 'staff_level', side_effect=lambda member: 3 if member is actor else 1),
              patch.object(bot, 'log_action', new=AsyncMock())):
            await bot.warn_cmd.callback(interaction, target, 'new')
            warning_id = db.execute('SELECT id FROM warnings').fetchone()[0]
            self.assertEqual(warning_id, 2)
            response = interaction.followup.send.await_args.args[0]
            self.assertIn(f'#{warning_id}', response)
            self.assertIn('**1**', response)
            await bot.clearwarn_cmd.callback(interaction, target, warning_id)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM warnings').fetchone()[0], 0)
        db.close()

    async def test_uncertain_warning_dm_is_not_reported_as_failed(self):
        db = _warnings_db()
        actor = SimpleNamespace(id=1, mention='<@1>')
        target = SimpleNamespace(bot=False, id=2, mention='<@2>', send=AsyncMock(side_effect=TimeoutError()))
        interaction = self._interaction(target, actor)
        with (patch.object(bot, '_db', db),
              patch.object(bot, 'staff_level', side_effect=lambda member: 3 if member is actor else 1),
              patch.object(bot, 'log_action', new=AsyncMock())):
            await bot.warn_cmd.callback(interaction, target, 'test')
        self.assertIn('لم نتأكد', interaction.followup.send.await_args.args[0])
        self.assertEqual(db.execute('SELECT COUNT(*) FROM warnings').fetchone()[0], 1)
        db.close()

    async def test_kick_and_ban_dms_do_not_claim_action_happened_before_failure(self):
        actor = SimpleNamespace(id=1, mention='<@1>')
        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'no permission')
        for command, action in ((bot.kick_cmd, 'kick'), (bot.ban_cmd, 'ban')):
            with self.subTest(action=action):
                target = SimpleNamespace(bot=False, id=2, mention='<@2>', send=AsyncMock(),
                                         kick=AsyncMock(), ban=AsyncMock())
                getattr(target, action).side_effect = forbidden
                interaction = self._interaction(target, actor)
                with patch.object(bot, 'staff_level', side_effect=lambda member: 4 if member is actor else 1):
                    await command.callback(interaction, target, 'test')
                sent = target.send.await_args.args[0]
                self.assertIn('قد تُ', sent)
                self.assertNotIn('اتطردت', sent)
                self.assertNotIn('اتحظرت', sent)
                self.assertTrue(target.send.await_args.kwargs['allowed_mentions'].everyone is False)
                self.assertIn('صلاحية', interaction.followup.send.await_args.args[0])

    async def test_warning_interaction_is_deferred_before_dm(self):
        db = _warnings_db()
        actor = SimpleNamespace(id=1, mention='<@1>')
        target = SimpleNamespace(bot=False, id=2, mention='<@2>', send=AsyncMock())
        interaction = self._interaction(target, actor)
        async def send_after_ack(*_args, **_kwargs):
            interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        target.send.side_effect = send_after_ack
        with (patch.object(bot, '_db', db),
              patch.object(bot, 'staff_level', side_effect=lambda member: 3 if member is actor else 1),
              patch.object(bot, 'log_action', new=AsyncMock())):
            await bot.warn_cmd.callback(interaction, target, 'test')
        interaction.followup.send.assert_awaited_once()
        db.close()

    async def test_warnings_empty_message_does_not_ping_or_claim_member_is_clean(self):
        db = _warnings_db()
        member = SimpleNamespace(id=2, mention='<@2>', display_name='Member')
        interaction = self._interaction(member, SimpleNamespace(id=1))
        with patch.object(bot, '_db', db):
            await bot.warnings_cmd.callback(interaction, member)
        args, kwargs = interaction.response.send_message.await_args
        self.assertIn('No warnings recorded', args[0])
        self.assertFalse(kwargs['allowed_mentions'].users)
        db.close()

    async def test_kick_and_ban_defer_and_bound_notice_and_audit_reason(self):
        actor = SimpleNamespace(id=1, mention='<@1>')
        for command, action in ((bot.kick_cmd, 'kick'), (bot.ban_cmd, 'ban')):
            with self.subTest(action=action):
                interaction = self._interaction(None, actor)
                async def slow_notice(*_args, **_kwargs):
                    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                    raise TimeoutError('uncertain notice')
                target = SimpleNamespace(bot=False, id=2, mention='<@2>', send=AsyncMock(side_effect=slow_notice),
                                         kick=AsyncMock(), ban=AsyncMock())
                with (patch.object(bot, 'staff_level', side_effect=lambda member: 5 if member is actor else 1),
                      patch.object(bot, 'log_action', new=AsyncMock())):
                    await command.callback(interaction, target, 'x' * 3000)
                self.assertLessEqual(len(target.send.await_args.args[0]), 2000)
                actual_action = getattr(target, action)
                actual_action.assert_awaited_once()
                self.assertLessEqual(len(actual_action.await_args.kwargs['reason']), 512)
                self.assertIn('تم تنفيذ', interaction.followup.send.await_args.args[0])

    async def test_kick_and_ban_ambiguous_action_do_not_claim_success_or_retry(self):
        actor = SimpleNamespace(id=1, mention='<@1>')
        for command, action in ((bot.kick_cmd, 'kick'), (bot.ban_cmd, 'ban')):
            with self.subTest(action=action):
                target = SimpleNamespace(bot=False, id=2, mention='<@2>', send=AsyncMock(),
                                         kick=AsyncMock(), ban=AsyncMock())
                getattr(target, action).side_effect = TimeoutError('do not expose me')
                interaction = self._interaction(target, actor)
                with (patch.object(bot, 'staff_level', side_effect=lambda member: 5 if member is actor else 1),
                      patch.object(bot, 'log_action', new=AsyncMock()) as log_action):
                    await command.callback(interaction, target, 'reason')
                getattr(target, action).assert_awaited_once()
                log_action.assert_not_awaited()
                response = interaction.followup.send.await_args.args[0]
                self.assertIn('تعذّر تأكيد', response)
                self.assertIn('راجع حالة العضو', response)
                self.assertNotIn('do not expose me', response)

    async def test_mute_deferred_bounded_and_not_blocked_by_dm_failure(self):
        actor = SimpleNamespace(id=1, mention='<@1>')
        interaction = self._interaction(None, actor)
        async def edit_after_ack(**_kwargs):
            interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        target = SimpleNamespace(bot=False, id=2, mention='<@2>', edit=AsyncMock(side_effect=edit_after_ack),
                                 send=AsyncMock(side_effect=TimeoutError()))
        with (patch.object(bot, 'staff_level', side_effect=lambda member: 3 if member is actor else 1),
              patch.object(bot, 'log_action', new=AsyncMock()) as log_action):
            await bot.mute_cmd.callback(interaction, target, 10, 'x' * 3000)
        target.edit.assert_awaited_once()
        target.send.assert_awaited_once()
        self.assertLessEqual(len(target.edit.await_args.kwargs['reason']), 512)
        self.assertLessEqual(len(target.send.await_args.args[0]), 2000)
        self.assertFalse(target.send.await_args.kwargs['allowed_mentions'].everyone)
        self.assertIn('Timeout applied', interaction.followup.send.await_args.args[0])
        log_action.assert_awaited_once()

    async def test_mute_and_unmute_unknown_outcomes_do_not_retry_or_claim_success(self):
        actor = SimpleNamespace(id=1, mention='<@1>')
        for command, arguments in ((bot.mute_cmd, (10, 'test')), (bot.unmute_cmd, ())):
            with self.subTest(command=command.name):
                target = SimpleNamespace(bot=False, id=2, mention='<@2>',
                                         edit=AsyncMock(side_effect=TimeoutError('private detail')),
                                         send=AsyncMock())
                interaction = self._interaction(target, actor)
                with (patch.object(bot, 'staff_level', side_effect=lambda member: 3 if member is actor else 1),
                      patch.object(bot, 'log_action', new=AsyncMock()) as log_action):
                    await command.callback(interaction, target, *arguments)
                interaction.response.defer.assert_awaited_once()
                target.edit.assert_awaited_once()
                target.send.assert_not_awaited()
                log_action.assert_not_awaited()
                response = interaction.followup.send.await_args.args[0]
                self.assertIn('تعذّر تأكيد', response)
                self.assertIn('سجل التدقيق', response)
                self.assertNotIn('private detail', response)

    async def test_unmute_success_and_mute_forbidden_are_distinct(self):
        actor = SimpleNamespace(id=1, mention='<@1>')
        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'no permission')
        for command, err, arguments in ((bot.unmute_cmd, None, ()), (bot.mute_cmd, forbidden, (5, 'test'))):
            with self.subTest(command=command.name):
                target = SimpleNamespace(bot=False, id=2, mention='<@2>', edit=AsyncMock(side_effect=err),
                                         send=AsyncMock())
                interaction = self._interaction(target, actor)
                with (patch.object(bot, 'staff_level', side_effect=lambda member: 3 if member is actor else 1),
                      patch.object(bot, 'log_action', new=AsyncMock()) as log_action):
                    await command.callback(interaction, target, *arguments)
                self.assertIn('صلاحية' if err else 'Timeout removed', interaction.followup.send.await_args.args[0])
                if err:
                    log_action.assert_not_awaited()
                    target.send.assert_not_awaited()
                else:
                    log_action.assert_awaited_once()


class ClearWarningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:', isolation_level=None, check_same_thread=False)
        self.db.execute('CREATE TABLE warnings (id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER)')
        self.db.execute('CREATE TABLE profanity_strikes (guild_id INTEGER, user_id INTEGER, strikes INTEGER)')
        self.db.executemany('INSERT INTO warnings VALUES (?, ?, ?)', [
            (10, 7, 2), (11, 7, 2), (12, 7, 3), (13, 8, 2)])
        self.db.executemany('INSERT INTO profanity_strikes VALUES (?, ?, ?)', [
            (7, 2, 4), (7, 3, 5), (8, 2, 6)])
        self.actor = SimpleNamespace(id=1, mention='<@1>')
        self.target = SimpleNamespace(bot=False, id=2, mention='<@2>')
        self.interaction = SimpleNamespace(
            guild_id=7, guild=SimpleNamespace(id=7), user=self.actor,
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))

    def tearDown(self):
        self.db.close()

    async def invoke(self, warning_id):
        with (patch.object(bot, '_db', self.db),
              patch.object(bot, 'staff_level', side_effect=lambda m: 3 if m is self.actor else 1),
              patch.object(bot, 'log_action', new=AsyncMock()) as log_action):
            await bot.clearwarn_cmd.callback(self.interaction, self.target, warning_id)
            return log_action

    async def test_all_deletes_warning_and_profanity_record_only_for_target(self):
        log_action = await self.invoke(0)
        self.interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        self.assertEqual(self.db.execute('SELECT id FROM warnings ORDER BY id').fetchall(), [(12,), (13,)])
        self.assertEqual(self.db.execute('SELECT guild_id, user_id FROM profanity_strikes ORDER BY guild_id').fetchall(),
                         [(7, 3), (8, 2)])
        self.assertIn('تصفير سجل مخالفات الألفاظ', self.interaction.followup.send.await_args.args[0])
        self.assertIn('profanity_record_cleared=True', log_action.await_args.args[2])

    async def test_one_warning_leaves_profanity_and_other_records(self):
        await self.invoke(10)
        self.assertEqual(self.db.execute('SELECT id FROM warnings ORDER BY id').fetchall(), [(11,), (12,), (13,)])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM profanity_strikes').fetchone()[0], 3)
        self.assertNotIn('تصفير', self.interaction.followup.send.await_args.args[0])

    async def test_absent_strikes_reported_accurately(self):
        self.db.execute('DELETE FROM profanity_strikes WHERE guild_id=7 AND user_id=2')
        await self.invoke(0)
        self.assertIn('لم يكن هناك سجل مخالفات', self.interaction.followup.send.await_args.args[0])

    async def test_second_delete_failure_rolls_back_first_on_autocommit_connection(self):
        self.db.execute('''CREATE TRIGGER stop_strikes BEFORE DELETE ON profanity_strikes
                           BEGIN SELECT RAISE(ABORT, 'synthetic'); END''')
        with self.assertLogs(level='ERROR'):
            log_action = await self.invoke(0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM warnings WHERE guild_id=7 AND user_id=2').fetchone()[0], 2)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM profanity_strikes').fetchone()[0], 3)
        self.assertFalse(self.db.in_transaction)
        self.assertIn('تعذّر تأكيد', self.interaction.followup.send.await_args.args[0])
        log_action.assert_not_awaited()
