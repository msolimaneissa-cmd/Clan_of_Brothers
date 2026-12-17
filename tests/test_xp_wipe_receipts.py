"""Interaction-level purchase and wipe tests, with disposable DB and Discord doubles."""
import importlib  # Deferred until the synthetic DB path is set.
import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot

features = bot.F
gifts = importlib.import_module('db.gifts')
wipe = importlib.import_module('db.wipe')
xp = importlib.import_module('db.xp')
xp_actions = importlib.import_module('db.xp_actions')


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    migrations = Path(__file__).resolve().parents[1] / 'migrations'
    with sqlite3.connect(path) as conn:
        for name in ('phase6_gift_transfers.sql', 'phase7_xp_receipts_and_epoch.sql',
                     'phase16_operations_and_ticket_feedback.sql'):
            conn.executescript((migrations / name).read_text())
        conn.executescript('''
            CREATE TABLE xp (guild_id INTEGER,user_id INTEGER,xp INTEGER,PRIMARY KEY(guild_id,user_id));
            CREATE TABLE xp_month (guild_id INTEGER,user_id INTEGER,month TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,month));
            CREATE TABLE xp_week (guild_id INTEGER,user_id INTEGER,week TEXT,xp INTEGER,PRIMARY KEY(guild_id,user_id,week));
            CREATE TABLE gift_daily (guild_id INTEGER,user_id INTEGER,day_key TEXT,amount INTEGER,PRIMARY KEY(guild_id,user_id,day_key));
            CREATE TABLE user_cosmetics (guild_id INTEGER,user_id INTEGER,streak_shield INTEGER DEFAULT 0,owned_frames TEXT DEFAULT '["gold"]',frame_style TEXT DEFAULT 'gold',custom_title TEXT DEFAULT '',PRIMARY KEY(guild_id,user_id));
            INSERT INTO xp VALUES (1,2,10000);
            INSERT INTO xp VALUES (9,2,777);
        ''')
        for name in wipe.TABLES:
            conn.execute(f'CREATE TABLE IF NOT EXISTS {name} (guild_id INTEGER)')
    return path


def interaction(interaction_id):
    return SimpleNamespace(id=interaction_id, guild_id=1, guild=object(), user=SimpleNamespace(id=2, display_name='X'),
                           response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def test_purchase_button_duplicate_and_distinct_clicks(database):
    async def run():
        view = features.CosmeticsView(['gold'], 'gold')
        button = next(child for child in view.children if getattr(child, 'label', '').startswith('🛡️'))
        with patch.object(bot.C, 'DB_FILE', database):
            first, same, new = interaction(10), interaction(10), interaction(11)
            await asyncio.gather(button.callback(first), button.callback(same))
            await button.callback(new)
        with sqlite3.connect(database) as conn:
            assert conn.execute('SELECT streak_shield FROM user_cosmetics').fetchone() == (2,)
            assert conn.execute('SELECT xp FROM xp WHERE guild_id=1').fetchone() == (10000 - 2 * bot.C.STREAK_SHIELD_PRICE,)
            assert conn.execute('SELECT COUNT(*) FROM cosmetic_purchase_receipts').fetchone() == (2,)
        for i in (first, same, new):
            i.response.defer.assert_awaited_once()
            i.followup.send.assert_awaited_once()
    asyncio.run(run())


def test_receipt_conflict_and_failed_write_rolls_back(database):
    args = (database, 1, 2, 'shield', '', 50, '2030-01', '2030-W01')
    assert xp_actions.purchase(*args, 10) == 1
    with pytest.raises(ValueError):
        xp_actions.purchase(database, 1, 2, 'title', 'other', 50, '2030-01', '2030-W01', 10)
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TRIGGER fail_receipt BEFORE INSERT ON cosmetic_purchase_receipts BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        xp_actions.purchase(*args, 11)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT streak_shield FROM user_cosmetics').fetchone() == (1,)
        assert conn.execute('SELECT xp FROM xp WHERE guild_id=1').fetchone() == (9950,)


def test_wipe_executor_fences_old_purchase_and_gift_interactions(database):
    async def run():
        old = 100
        member = SimpleNamespace(id=3, bot=False, display_name='Recipient', send=AsyncMock())
        gift_cmd = bot.bot.tree.get_command('gift')
        first_gift, old_gift = interaction(old), interaction(old)
        first_purchase, old_purchase = interaction(old + 1), interaction(old + 1)
        view = features.CosmeticsView(['gold'], 'gold')
        shield = next(child for child in view.children if getattr(child, 'label', '').startswith('🛡️'))
        kept = MagicMock(spec=discord.TextChannel)
        kept.id = 1
        kept.mention = '#setup'
        kept.edit, kept.send = AsyncMock(), AsyncMock()
        admin = MagicMock(spec=discord.Member)
        admin.id, admin.mention, admin.bot, admin.roles = 5, 'admin', False, []
        guild = SimpleNamespace(id=1, channels=[kept], text_channels=[kept], threads=[], roles=[], owner_id=9,
                                default_role=object(), me=SimpleNamespace(roles=[], top_role=object()),
                                get_member=lambda _: None, fetch_scheduled_events=AsyncMock(return_value=[]),
                                fetch_automod_rules=AsyncMock(return_value=[]))
        wipe_interaction = SimpleNamespace(id=(10 << 22), guild=guild, channel=kept, user=admin,
                                           followup=SimpleNamespace(send=AsyncMock()))
        admin.guild = guild
        with (patch.object(bot.C, 'DB_FILE', database),
              patch.object(bot, 'staff_level', return_value=5),
              patch.dict(features.services, {'level_of': lambda _: 0})):
            await gift_cmd.callback(first_gift, member, 80)
            await shield.callback(first_purchase)
            view_wipe = bot.WipeConfirmView(5, guild.id)
            view_wipe._started = True
            view_wipe.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
            await view_wipe._execute_wipe(wipe_interaction)
            with sqlite3.connect(database) as conn:
                assert conn.execute('SELECT COUNT(*) FROM gift_transfers').fetchone() == (0,)
                assert conn.execute('SELECT COUNT(*) FROM cosmetic_purchase_receipts').fetchone() == (0,)
                assert conn.execute('SELECT xp FROM xp WHERE guild_id=9').fetchone() == (777,)
                cutoff = conn.execute('SELECT cutoff_snowflake FROM xp_wipe_epochs WHERE guild_id=1').fetchone()[0]
                conn.execute('INSERT INTO xp VALUES (1,2,10000)')
            await gift_cmd.callback(old_gift, member, 80)
            await shield.callback(old_purchase)
            assert 'قبل المسح' in old_gift.followup.send.await_args.args[0]
            assert 'قبل المسح' in old_purchase.followup.send.await_args.args[0]
            await shield.callback(interaction(cutoff + 1))
        with sqlite3.connect(database) as conn:
            assert conn.execute('SELECT xp FROM xp WHERE guild_id=1').fetchone() == (10000 - bot.C.STREAK_SHIELD_PRICE,)
            assert conn.execute('SELECT streak_shield FROM user_cosmetics').fetchone() == (1,)
        wipe_interaction.followup.send.assert_awaited_once()
    asyncio.run(run())


def test_wipe_failure_rolls_back_epoch_and_receipts(database):
    gifts.transfer(database, 1, 10, 2, 3, 80, 76, 200, '2030-01-01', '2030-01', '2030-W01')
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TRIGGER fail_wipe BEFORE DELETE ON gift_transfers BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(sqlite3.IntegrityError):
        wipe.clear(database, 1, 10 << 22)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT COUNT(*) FROM xp_wipe_epochs').fetchone() == (0,)
        assert conn.execute('SELECT COUNT(*) FROM gift_transfers').fetchone() == (1,)
        assert conn.execute('SELECT xp FROM xp WHERE guild_id=1 AND user_id=2').fetchone() == (9920,)


def test_old_purchase_racing_wipe_never_survives_it(database):
    def buy():
        try:
            return xp_actions.purchase(database, 1, 2, 'shield', '', 50, '2030-01', '2030-W01', 10)
        except xp.StaleInteraction:
            return 'stale'
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(buy), pool.submit(wipe.clear, database, 1, 10 << 22)
        a.result()
        b.result()
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT COUNT(*) FROM xp WHERE guild_id=1').fetchone() == (0,)
        assert conn.execute('SELECT COUNT(*) FROM cosmetic_purchase_receipts').fetchone() == (0,)
        assert conn.execute('SELECT COUNT(*) FROM user_cosmetics').fetchone() == (0,)


def test_wipe_preflight_failure_stops_discord_changes(database):
    async def run():
        with sqlite3.connect(database) as conn:
            conn.execute('DROP TABLE xp_wipe_epochs')
        kept = MagicMock(spec=discord.TextChannel)
        kept.edit = AsyncMock()
        guild = SimpleNamespace(id=1)
        admin = MagicMock(spec=discord.Member)
        admin.id, admin.bot, admin.guild = 5, False, guild
        interaction_obj = SimpleNamespace(id=(10 << 22), guild=guild, user=admin, channel=kept,
                                          followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.C, 'DB_FILE', database),
              patch.object(bot, 'staff_level', return_value=5)):
            view = bot.WipeConfirmView(5, guild.id)
            view._started = True
            view.parent = SimpleNamespace(id=(9 << 22), edit_original_response=AsyncMock())
            await view._execute_wipe(interaction_obj)
        kept.edit.assert_not_awaited()
        assert 'غير جاهزة للمسح الآمن' in interaction_obj.followup.send.await_args.args[0]
    asyncio.run(run())


def test_gift_racing_wipe_is_removed_or_rejected(database):
    def transfer():
        try:
            return gifts.transfer(database, 1, 10, 2, 3, 80, 76, 200, '2030-01-01', '2030-01', '2030-W01')
        except xp.StaleInteraction:
            return 'stale'
    with ThreadPoolExecutor(max_workers=2) as pool:
        sent, cleared = pool.submit(transfer), pool.submit(wipe.clear, database, 1, 10 << 22)
        sent.result()
        cleared.result()
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT COUNT(*) FROM xp WHERE guild_id=1').fetchone() == (0,)
        assert conn.execute('SELECT COUNT(*) FROM gift_transfers').fetchone() == (0,)
        assert conn.execute('SELECT COUNT(*) FROM gift_daily').fetchone() == (0,)


def test_pre_wipe_daily_interaction_rejected(database):
    async def run():
        wipe.clear(database, 1, 10 << 22)
        actor = MagicMock(spec=discord.Member)
        actor.id = 2
        i = SimpleNamespace(id=10, guild=SimpleNamespace(id=1), user=actor,
                            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        with patch.object(bot.C, 'DB_FILE', database):
            await bot.daily_cmd.callback(i)
        i.followup.send.assert_awaited_once()
        with sqlite3.connect(database) as conn:
            assert conn.execute('SELECT COUNT(*) FROM xp WHERE guild_id=1').fetchone() == (0,)
    asyncio.run(run())


def test_purchase_retry_after_response_failure_and_missing_schema(database):
    async def run():
        view = features.CosmeticsView(['gold'], 'gold')
        shield = next(child for child in view.children if getattr(child, 'label', '').startswith('🛡️'))
        first, retry = interaction(10), interaction(10)
        first.followup.send.side_effect = RuntimeError('simulated lost response')
        with patch.object(bot.C, 'DB_FILE', database):
            with pytest.raises(RuntimeError):
                await shield.callback(first)
            await shield.callback(retry)
        with sqlite3.connect(database) as conn:
            assert conn.execute('SELECT streak_shield FROM user_cosmetics').fetchone() == (1,)
            assert conn.execute('SELECT xp FROM xp WHERE guild_id=1').fetchone() == (10000 - bot.C.STREAK_SHIELD_PRICE,)
            conn.execute('DROP TABLE cosmetic_purchase_receipts')
        with patch.object(bot.C, 'DB_FILE', database):
            unknown = interaction(11)
            await shield.callback(unknown)
        assert 'تعذّر تأكيد الشراء' in unknown.followup.send.await_args.args[0]
    asyncio.run(run())


def test_receipt_epoch_blocks_all_guarded_award_paths(database):
    from datetime import date

    from db import daily

    wipe.clear(database, 1, 10 << 22)
    calls = [
        lambda: daily.claim(database, 1, 2, date(2030, 1, 1), 10, 5, 100, 10),
        lambda: xp_actions.quest(database, 1, 2, '2030-01-01', '2030-01', '2030-W01', 10),
        lambda: xp_actions.welcome(database, 1, 20, 2, '2030-01-01', 1.0, 5, 10, '2030-01', '2030-W01', 10),
        lambda: xp_actions.intro(database, 1, 2, 1.0, 50, '2030-01', '2030-W01', 10),
    ]
    for call in calls:
        with pytest.raises(xp.StaleInteraction):
            call()


def test_title_and_frame_interactions_replay_without_double_charge(database):
    async def run():
        modal = features.CustomTitleModal()
        modal.title_in.component._value = 'hero'
        view = features.CosmeticsView(['gold'], 'gold')
        frame = next(key for key, (_, price, _) in bot.C.PROFILE_FRAMES.items() if price > 0 and key != 'gold')
        a, b = interaction(11), interaction(11)
        c, d = interaction(12), interaction(12)
        c.data = d.data = {'values': [frame]}
        with patch.object(bot.C, 'DB_FILE', database):
            await modal.on_submit(a)
            await modal.on_submit(b)
            await view._pick_frame(c)
            await view._pick_frame(d)
        with sqlite3.connect(database) as conn:
            assert conn.execute('SELECT custom_title,frame_style FROM user_cosmetics').fetchone() == ('hero', frame)
            assert conn.execute('SELECT xp FROM xp WHERE guild_id=1').fetchone() == (
                10000 - bot.C.CUSTOM_TITLE_PRICE - bot.C.PROFILE_FRAMES[frame][1],)
            assert conn.execute('SELECT COUNT(*) FROM cosmetic_purchase_receipts').fetchone() == (2,)
    asyncio.run(run())


def test_wildcard_callback_fences_old_interaction(database):
    async def run():
        wipe.clear(database, 1, 10 << 22)
        view = features.WildcardDoneView()
        i = interaction(10)
        i.message = SimpleNamespace(id=99)
        # H15: تأكيد التحدي الآن داخل روم الفويس فقط — العضوان 2 و3 موجودان في voice_states
        # ليصل التأكيد إلى محاولة المنح نفسها التي يجب أن يجدّرها جدار المسح.
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.voice_states = {2: object(), 3: object()}
        vc.guild = SimpleNamespace(get_member=lambda uid: SimpleNamespace(id=uid, bot=False))
        i.channel = vc
        i.edit_original_response = AsyncMock()
        with (patch.object(bot.C, 'DB_FILE', database),
              patch.dict(features._WILDCARD_VOTES, {99: {'done': False, 'voters': {3}, 'guild_id': 1, 'title': 'x'}})):
            await view.children[0].callback(i)
        assert 'قبل المسح' in i.followup.send.await_args.args[0]
        with sqlite3.connect(database) as conn:
            assert conn.execute('SELECT COUNT(*) FROM xp WHERE guild_id=1').fetchone() == (0,)
    asyncio.run(run())


def test_discord_timestamp_fences_when_host_clock_is_behind(database):
    with patch.object(wipe.time, 'time_ns', return_value=(wipe.DISCORD_EPOCH_MS + 10) * 1_000_000):
        wipe.clear(database, 1, (42 << 22) + 123)
        with sqlite3.connect(database) as conn:
            cutoff = conn.execute('SELECT cutoff_snowflake FROM xp_wipe_epochs WHERE guild_id=1').fetchone()[0]
            assert cutoff == (43 << 22) - 1
        with pytest.raises(xp.StaleInteraction):
            xp_actions.purchase(database, 1, 2, 'shield', '', 50, '2030-01', '2030-W01', 42 << 22)
        wipe.clear(database, 1, 30 << 22)
        with sqlite3.connect(database) as conn:
            assert conn.execute('SELECT cutoff_snowflake FROM xp_wipe_epochs WHERE guild_id=1').fetchone()[0] == cutoff


def test_wipe_fails_closed_without_command_timestamp(database):
    async def run():
        kept = MagicMock(spec=discord.TextChannel)
        kept.edit = AsyncMock()
        guild = SimpleNamespace(id=1)
        admin = MagicMock(spec=discord.Member)
        admin.id, admin.bot, admin.guild = 5, False, guild
        i = SimpleNamespace(id=10 << 22, guild=guild, user=admin, channel=kept,
                            followup=SimpleNamespace(send=AsyncMock()))
        view = bot.WipeConfirmView(5, guild.id)
        view._started = True
        with patch.object(bot, 'staff_level', return_value=5):
            await view._execute_wipe(i)
        kept.edit.assert_not_awaited()
        assert 'تعذّر التحقق من توقيت المسح' in i.followup.send.await_args.args[0]
    asyncio.run(run())
