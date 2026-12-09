"""Synthetic schemas only; never use the application's configured database."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import migration_readiness as readiness


class ReadinessTests(unittest.TestCase):
    def test_migration_manifest_covers_all_sql_files_in_numeric_order(self):
        actual = readiness.validate_migration_inventory()
        self.assertEqual(actual, readiness._MIGRATIONS)
        phases = [int(name.split('_', 1)[0][5:]) for name in actual]
        self.assertEqual(phases, [1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15, 16, 18, 19, 20, 21])

    def test_manifest_rejects_missing_and_unlisted_migration_files(self):
        with tempfile.TemporaryDirectory(prefix='cb-migration-manifest-') as directory:
            root = Path(directory)
            for name in readiness._MIGRATIONS:
                (root / name).write_text('-- synthetic manifest file\n', encoding='utf-8')
            self.assertEqual(readiness.validate_migration_inventory(root), readiness._MIGRATIONS)
            (root / 'phase15_streamer_effect_intents.sql').unlink()
            with self.assertRaisesRegex(RuntimeError, 'missing files'):
                readiness.validate_migration_inventory(root)
            (root / 'phase15_streamer_effect_intents.sql').write_text('-- synthetic\n', encoding='utf-8')
            (root / 'phase99_unregistered.sql').write_text('-- synthetic\n', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'unlisted files'):
                readiness.validate_migration_inventory(root)

    def test_manifest_rejects_duplicate_phases_and_unrecognized_sql_filenames(self):
        with tempfile.TemporaryDirectory(prefix='cb-migration-names-') as directory:
            root = Path(directory)
            for name in readiness._MIGRATIONS:
                (root / name).write_text('-- synthetic manifest file\n', encoding='utf-8')
            duplicate = root / 'phase15_another_migration.sql'
            duplicate.write_text('-- duplicate phase\n', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'Duplicate migration phase'):
                readiness.validate_migration_inventory(root)
            duplicate.unlink()
            (root / 'unrecognized.sql').write_text('-- unexpected SQL file\n', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'Unrecognized migration SQL filename'):
                readiness.validate_migration_inventory(root)

    def test_proposed_schema_rejects_unlisted_objects_from_migrations(self):
        with tempfile.TemporaryDirectory(prefix='cb-migration-objects-') as directory:
            root = Path(directory)
            source = Path(readiness.__file__).resolve().parent / 'migrations'
            for name in readiness._MIGRATIONS:
                (root / name).write_text((source / name).read_text(encoding='utf-8'), encoding='utf-8')
            extra = 'phase99_unlisted_test_object.sql'
            (root / extra).write_text('CREATE TABLE unlisted_test_object (id INTEGER);\n', encoding='utf-8')
            with (patch.object(readiness, '_MIGRATIONS', readiness._MIGRATIONS + (extra,)),
                  self.assertRaisesRegex(RuntimeError, 'unlisted')):
                readiness._proposed_schema(root)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-schema-')
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'synthetic.db')
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE existing_data (value TEXT)')
            conn.execute("INSERT INTO existing_data VALUES ('fixture')")

    def test_missing_then_matching_objects_and_unchanged_data(self):
        result = dict(readiness.inspect(self.path))
        self.assertEqual(len(result), 51)
        self.assertEqual(set(result.values()), {'missing'})
        with sqlite3.connect(self.path) as conn:
            conn.executescript('''
                CREATE TABLE streamers (guild_id INTEGER,user_id INTEGER,followers_role_id INTEGER,category_id INTEGER,
                    ch_live INTEGER,ch_yt INTEGER,ch_fans INTEGER,PRIMARY KEY(guild_id,user_id));
                CREATE TABLE streamer_channels (guild_id INTEGER,user_id INTEGER,platform TEXT,kind TEXT,
                    channel_id INTEGER,active INTEGER,PRIMARY KEY(guild_id,user_id,platform,kind));
                CREATE TABLE streamer_platform_state (guild_id INTEGER,user_id INTEGER,platform TEXT,
                    PRIMARY KEY(guild_id,user_id,platform));
            ''')
            for name in readiness._MIGRATIONS:
                conn.executescript((Path(readiness.__file__).parent / 'migrations' / name).read_text())
        self.assertEqual(set(dict(readiness.inspect(self.path)).values()), {'matching'})
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT * FROM existing_data').fetchall(), [('fixture',)])

    def test_incompatible_existing_table_and_conflicting_object_flagged(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE content_outbox (guild_id INTEGER)')
            conn.execute('CREATE VIEW game_room_reservations AS SELECT 1 AS id')
        result = dict(readiness.inspect(self.path))
        self.assertEqual(result['content_outbox'], 'review')
        self.assertEqual(result['game_room_reservations'], 'review')
        self.assertEqual(result['content_outbox_message_unique'], 'missing')

    def test_case_variant_is_a_conflict_not_missing(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE CONTENT_OUTBOX (guild_id INTEGER)')
        self.assertEqual(dict(readiness.inspect(self.path))['content_outbox'], 'review')

    def test_missing_database_is_not_created(self):
        missing = Path(self.tmp.name) / 'missing.db'
        with self.assertRaises(sqlite3.OperationalError):
            readiness.inspect(str(missing))
        self.assertFalse(missing.exists())

    def test_missing_or_incomplete_migration_cannot_be_a_clean_result(self):
        with (patch.object(readiness, '_proposed_schema', return_value={}),
              self.assertRaises(RuntimeError)):
            readiness.inspect(self.path)


class SchemaCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_schema_preview_is_private_and_read_only(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=3), response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(readiness, 'inspect', return_value=[('content_outbox', 'review')]),
              patch.object(bot, 'run_full_setup_repair', new=AsyncMock()) as repair):
            await bot.update_cmd.callback(interaction, scope='preview_schema')
        repair.assert_not_awaited()
        text = interaction.followup.send.await_args.args[0]
        self.assertIn('مختلف', text)
        self.assertIn('لا تفحص البيانات', text)
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])
        self.assertFalse(interaction.followup.send.await_args.kwargs['allowed_mentions'].everyone)

    async def test_schema_error_does_not_claim_success(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=3), response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with patch.object(readiness, 'inspect', side_effect=sqlite3.OperationalError()):
            await bot.update_cmd.callback(interaction, scope='preview_schema')
        self.assertIn('تعذّر', interaction.followup.send.await_args.args[0])
