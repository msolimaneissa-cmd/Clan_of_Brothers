"""Complete owner service dashboard: inventory, state, authorization and safe controls."""
import sqlite3
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import re
import pytest

import bot
import cogs.admin as admin_module


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / "dashboard.sqlite")
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path("migrations").glob("*.sql"), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == "phase15_streamer_effect_intents.sql":
                continue
            conn.executescript(migration.read_text(encoding="utf-8"))
        from db import schema

        schema.initialize_schema(conn, bot.C.PLATFORM_META)
        conn.execute("INSERT INTO trusted_staff_roles(guild_id,role_name,role_id) VALUES(?,?,?)",
                     (1, bot.C.FOUNDER_ROLE, 42))
    return path


def _member(uid=102, roles=(42,)):
    value = MagicMock(spec=discord.Member)
    value.id = uid
    value.bot = False
    value.guild = SimpleNamespace(id=1)
    value.roles = [SimpleNamespace(id=role) for role in roles]
    return value


def _interaction(user=None, guild=None):
    return SimpleNamespace(
        guild=guild or SimpleNamespace(id=1, owner_id=100),
        user=user or _member(),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _schema(status="matching", overrides=None):
    from migration_readiness import _OBJECTS

    states = {name: status for name in _OBJECTS}
    states.update(overrides or {})
    return states


class FakeLoop:
    def __init__(self, running=False):
        self.running = running
        self.started = 0
        self.cancelled = 0
        self.last_iteration = None

    def is_running(self):
        return self.running

    def failed(self):
        return False

    def start(self):
        self.started += 1
        self.running = True

    def cancel(self):
        self.cancelled += 1
        self.running = False


def _service(key):
    return admin_module._CONTROL_SERVICE_BY_KEY[key]


@contextmanager
def _ready_dashboard(database, *extra):
    with ExitStack() as stack:
        stack.enter_context(patch.object(bot.C, "DB_FILE", database))
        stack.enter_context(patch.object(bot.C, "OWNER_IDS", []))
        stack.enter_context(patch.object(
            admin_module.migration_readiness, "inspect", return_value=list(_schema().items())))
        for context in extra:
            stack.enter_context(context)
        yield


def test_service_catalog_covers_six_categories_and_every_scheduled_loop():
    categories = {key for key, _title, _description in admin_module._CONTROL_CATEGORIES}
    catalog = admin_module._CONTROL_SERVICES
    assert categories == {"community", "gaming_rooms", "creators", "support_shop", "moderation", "operations"}
    assert all(any(item["category"] == category for item in catalog) for category in categories)
    assert len({item["key"] for item in catalog}) == len(catalog)

    registered_tasks = {path for item in catalog for path in item.get("task_paths", ())}
    expected_tasks = {
        "temp_voice_cleanup", "smart_room_cleanup", "game_room_cleanup",
        "_rooms_subsystem.components.guarded_room_cleanup", "voice_xp_task",
        "F.session_scheduler_task", "auto_update_task", "stream_watch_task",
        # إصلاح L40: الناشر القديم للعروض المجانية (free_games_task) أُزيل من كتالوج
        # اللوحة لأنه متوقف نهائيًا في الاستضافة — لم يعد عنصر لوحة.
        "_moderation_subsystem.components.lockdown_watchdog",
        "stats_task", "auto_slow_task", "purge_expired_task", "daily_backup",
        "mvp_spotlight_task", "memory_janitor_task", "presence_rotator_task",
        "_admin_subsystem.components.daily_operations_task",
        "_content_subsystem.components.guarded_content_task",
        "_content_subsystem.components.member_content_notifications_task",
    }
    assert registered_tasks == expected_tasks
    assert all(item["mode"] in {
        "event", "audit_event", "entry", "reservation", "room_cleanup", "policy", "flag",
        "flag_task", "task", "cog", "cog_schema", "command", "migrations", "read_flag",
    } for item in catalog)


@pytest.mark.asyncio
async def test_owner_control_opens_all_six_service_pages(database):
    components = bot._admin_subsystem.components
    user = _member()
    interaction = _interaction(user)
    with _ready_dashboard(database):
        owner = components.OwnerControlView(user.id)
        await owner.content_status.callback(interaction)
        category_view = interaction.response.send_message.await_args.kwargs["view"]
        assert isinstance(category_view, components.ControlServiceCategoriesView)
        assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True
        selector = category_view.children[0]
        assert {option.value for option in selector.options} == {
            "community", "gaming_rooms", "creators", "support_shop", "moderation", "operations",
        }

        selector._values = ["community"]
        await selector.callback(interaction)
        category_embed = interaction.response.send_message.await_args.kwargs["embed"]
        service_view = interaction.response.send_message.await_args.kwargs["view"]
        assert category_embed.title.endswith("Community")
        assert isinstance(service_view, components.ControlServiceCategoryView)
        assert len(category_embed.fields) == 4

        service_select = next(item for item in service_view.children if isinstance(item, discord.ui.Select))
        service_select._values = ["community.message_xp"]
        await service_select.callback(interaction)
        detail = interaction.response.send_message.await_args.kwargs["view"]
        detail_embed = interaction.response.send_message.await_args.kwargs["embed"]
        assert isinstance(detail, components.ControlServiceDetailView)
        assert "Message XP" in detail_embed.title
        assert any(field.name == "آخر نتيجة | Last result" for field in detail_embed.fields)

        for category_key, _title, _description in admin_module._CONTROL_CATEGORIES:
            selector._values = [category_key]
            await selector.callback(interaction)
            page = interaction.response.send_message.await_args.kwargs["embed"]
            aggregate_chars = (len(page.title or "") + len(page.description or "")
                               + sum(len(field.name) + len(field.value) for field in page.fields))
            assert aggregate_chars <= 6000, (category_key, aggregate_chars)


@pytest.mark.asyncio
async def test_runtime_flag_is_unchanged_until_separate_confirmation_then_can_be_disabled(database):
    components = bot._admin_subsystem.components
    user = _member()
    interaction = _interaction(user)
    spec = _service("gaming_rooms.lfg")
    with _ready_dashboard(database, patch.object(bot.C, "LFG_NOTIFICATIONS_ENABLED", False)):
        initial = components.service_snapshot(spec, interaction.guild, _schema())
        assert initial["state"] == "OFF"
        detail = components.ControlServiceDetailView(user.id, 1, spec["key"], initial)
        await detail.enable.callback(interaction)
        confirmation = interaction.response.send_message.await_args.kwargs["view"]
        assert isinstance(confirmation, components.ControlServiceActionConfirm)
        assert bot.C.LFG_NOTIFICATIONS_ENABLED is False
        assert "تأكيد مستقل" in interaction.response.send_message.await_args.args[0]

        await confirmation.confirm.callback(interaction)
        assert bot.C.LFG_NOTIFICATIONS_ENABLED is True
        assert interaction.followup.send.await_args.kwargs["ephemeral"] is True
        await confirmation.confirm.callback(interaction)
        assert bot.C.LFG_NOTIFICATIONS_ENABLED is True
        assert "استُخدم التأكيد" in interaction.response.send_message.await_args.args[0]

        current = components.service_snapshot(spec, interaction.guild, _schema())
        assert current["state"] == "ON"
        disable = components.ControlServiceDetailView(user.id, 1, spec["key"], current)
        await disable.disable.callback(interaction)
        assert bot.C.LFG_NOTIFICATIONS_ENABLED is False


@pytest.mark.asyncio
async def test_service_confirmation_rechecks_owner_and_keeps_destructive_flag_off(database):
    components = bot._admin_subsystem.components
    user = _member()
    interaction = _interaction(user)
    spec = _service("operations.purge_expired")
    task = FakeLoop()
    with _ready_dashboard(database, patch.object(bot.C, "PURGE_EXPIRED_ENABLED", False),
                          patch.object(bot, "purge_expired_task", task)):
        initial = components.service_snapshot(spec, interaction.guild, _schema())
        detail = components.ControlServiceDetailView(user.id, 1, spec["key"], initial)
        await detail.enable.callback(interaction)
        assert "view" in interaction.response.send_message.await_args.kwargs, interaction.response.send_message.await_args_list
        confirmation = interaction.response.send_message.await_args.kwargs["view"]
        assert isinstance(confirmation, components.ControlServiceActionConfirm)
        assert bot.C.PURGE_EXPIRED_ENABLED is False
        assert task.started == 0

        user.roles = []
        await confirmation.confirm.callback(interaction)
        assert bot.C.PURGE_EXPIRED_ENABLED is False
        assert task.started == 0
        assert "Owner only" in interaction.response.send_message.await_args.args[0]

        user.roles = [SimpleNamespace(id=42)]
        await confirmation.confirm.callback(interaction)
        assert bot.C.PURGE_EXPIRED_ENABLED is True
        assert task.started == 1
        await confirmation.confirm.callback(interaction)
        assert task.started == 1


@pytest.mark.asyncio
async def test_stale_confirmation_and_wrong_guild_never_apply_a_runtime_flag(database):
    components = bot._admin_subsystem.components
    user = _member()
    interaction = _interaction(user)
    spec = _service("support_shop.feedback")
    with _ready_dashboard(database, patch.object(bot.C, "TICKET_FEEDBACK_ENABLED", False)):
        initial = components.service_snapshot(spec, interaction.guild, _schema())
        detail = components.ControlServiceDetailView(user.id, 1, spec["key"], initial)
        await detail.enable.callback(interaction)
        confirmation = interaction.response.send_message.await_args.kwargs["view"]
        wrong_guild = _interaction(user, SimpleNamespace(id=2, owner_id=100))
        await confirmation.confirm.callback(wrong_guild)
        assert bot.C.TICKET_FEEDBACK_ENABLED is False
        assert "Owner only" in wrong_guild.response.send_message.await_args.args[0]

        bot.C.TICKET_FEEDBACK_ENABLED = True
        user.roles = [SimpleNamespace(id=42)]
        await confirmation.confirm.callback(interaction)
        assert bot.C.TICKET_FEEDBACK_ENABLED is True
        assert "تغيّرت حالة الخدمة" in interaction.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_missing_or_drifted_schema_fails_closed_and_dashboard_does_not_migrate(database):
    components = bot._admin_subsystem.components
    interaction = _interaction()
    spec = _service("operations.content_publisher")
    states = _schema(overrides={"content_outbox": "missing"})
    task = FakeLoop()
    inspect = MagicMock(return_value=list(states.items()))
    with (patch.object(bot.C, "DB_FILE", database), patch.object(bot.C, "OWNER_IDS", []),
          patch.object(bot.C, "CONTENT_AUTOPUBLISH_ENABLED", False),
          patch.object(bot, "_content_subsystem", SimpleNamespace(components=SimpleNamespace(
              guarded_content_task=task))),
          patch.object(admin_module.migration_readiness, "inspect", inspect)):
        snapshot = components.service_snapshot(spec, interaction.guild, states)
        assert snapshot["state"] == "NEEDS MIGRATION"
        assert snapshot["effective"] is False
        detail = components.ControlServiceDetailView(interaction.user.id, 1, spec["key"], snapshot)
        assert detail.enable.disabled
        await detail.enable.callback(interaction)
        assert bot.C.CONTENT_AUTOPUBLISH_ENABLED is False
        assert task.started == 0
        assert "No change" in interaction.response.send_message.await_args.args[0]
        assert inspect.call_count >= 1

        drift = _schema(overrides={"content_outbox": "review"})
        # إصلاح L3: تصدير service_schema_state أُزيل (بلا مستهلك حقيقي)؛ نتحقق من
        # نفس السلوك عبر service_snapshot — حالة schema المنحرفة تعالج المهمة إلى BLOCKED.
        drifted = components.service_snapshot(spec, interaction.guild, drift)
        assert drifted["state"] == "BLOCKED"


def test_dashboard_never_discloses_update_or_backup_secrets(database):
    components = bot._admin_subsystem.components
    interaction = _interaction()
    with _ready_dashboard(database,
                          patch.object(bot.C, "AUTO_UPDATE_TOKEN", "synthetic-secret-token"),
                          patch.object(bot.C, "BACKUP_ENCRYPTION_KEY", b"synthetic-backup-key-material"),
                          patch.object(bot.C, "BACKUP_ENABLED", True)):
        update = _service("operations.auto_update")
        update_snapshot = components.service_snapshot(update, interaction.guild, _schema())
        assert update_snapshot["state"] == "BLOCKED"
        rendered = str((update["description"], update_snapshot["reason"], update_snapshot["last_result"]))
        assert "synthetic-secret-token" not in rendered
        assert "synthetic-backup-key-material" not in rendered

        backup = _service("operations.backup")
        backup_snapshot = components.service_snapshot(backup, interaction.guild, _schema())
        rendered_backup = str((backup["description"], backup_snapshot["reason"], backup_snapshot["last_result"]))
        assert "synthetic-backup-key-material" not in rendered_backup
        assert "مفتاح التشفير مضبوط" in backup_snapshot["reason"]


def test_every_catalog_service_reports_one_of_the_explicit_runtime_states():
    components = bot._admin_subsystem.components
    guild = SimpleNamespace(text_channels=[], categories=[])
    for spec in admin_module._CONTROL_SERVICES:
        snapshot = components.service_snapshot(spec, guild, _schema())
        # إصلاح L3: ثابت _CONTROL_STATES أُزيل من admin.py (كان بلا مستهلك حقيقي)؛
        # الاختبار يحمل مجموعة الحالات الصريحة المعروفة هنا.
        assert snapshot["state"] in {"ON", "OFF", "BLOCKED", "NEEDS MIGRATION", "UNKNOWN"}, spec["key"]
        assert isinstance(snapshot["reason"], str) and snapshot["reason"], spec["key"]
        assert isinstance(snapshot["last_result"], str) and snapshot["last_result"], spec["key"]


@pytest.mark.asyncio
async def test_schema_failure_blocks_enable_but_keeps_active_service_disableable(database):
    components = bot._admin_subsystem.components
    user = _member()
    interaction = _interaction(user)
    task = FakeLoop(running=True)
    spec = _service("operations.content_publisher")
    states = _schema(overrides={"content_outbox": "missing"})
    with _ready_dashboard(
            database,
            patch.object(bot.C, "CONTENT_AUTOPUBLISH_ENABLED", True),
            patch.object(bot, "_content_subsystem", SimpleNamespace(components=SimpleNamespace(
                guarded_content_task=task))),
            patch.object(admin_module.migration_readiness, "inspect", return_value=list(states.items()))):
        snapshot = components.service_snapshot(spec, interaction.guild, states)
        assert snapshot["state"] == "NEEDS MIGRATION"
        assert snapshot["effective"] is True
        assert snapshot["active"] is True
        detail = components.ControlServiceDetailView(user.id, 1, spec["key"], snapshot)
        assert detail.enable.disabled
        assert not detail.disable.disabled

        await detail.disable.callback(interaction)
        confirmation = interaction.response.send_message.await_args.kwargs["view"]
        assert isinstance(confirmation, components.ControlServiceActionConfirm)
        assert bot.C.CONTENT_AUTOPUBLISH_ENABLED is True
        await confirmation.confirm.callback(interaction)
        assert bot.C.CONTENT_AUTOPUBLISH_ENABLED is False
        assert task.cancelled == 1
        assert "إيقاف" in interaction.followup.send.await_args.args[0]


@pytest.mark.asyncio
async def test_member_content_dm_service_is_schema_gated_and_separately_confirmed(database):
    components = bot._admin_subsystem.components
    user = _member()
    interaction = _interaction(user)
    task = FakeLoop()
    spec = _service("operations.member_content_notifications")
    content = SimpleNamespace(components=SimpleNamespace(member_content_notifications_task=task))
    with _ready_dashboard(
            database,
            patch.object(bot.C, "MEMBER_CONTENT_NOTIFICATIONS_ENABLED", False),
            patch.object(bot, "_content_subsystem", content)):
        initial = components.service_snapshot(spec, interaction.guild, _schema())
        assert initial["state"] == "OFF"
        detail = components.ControlServiceDetailView(user.id, 1, spec["key"], initial)
        await detail.enable.callback(interaction)
        confirmation = interaction.response.send_message.await_args.kwargs["view"]
        assert isinstance(confirmation, components.ControlServiceActionConfirm)
        assert task.started == 0
        assert bot.C.MEMBER_CONTENT_NOTIFICATIONS_ENABLED is False
        await confirmation.confirm.callback(interaction)
        assert bot.C.MEMBER_CONTENT_NOTIFICATIONS_ENABLED is True
        assert task.started == 1

        running = components.service_snapshot(spec, interaction.guild, _schema())
        detail = components.ControlServiceDetailView(user.id, 1, spec["key"], running)
        await detail.disable.callback(interaction)
        stop_confirmation = interaction.response.send_message.await_args.kwargs["view"]
        await stop_confirmation.confirm.callback(interaction)
        assert bot.C.MEMBER_CONTENT_NOTIFICATIONS_ENABLED is False
        assert task.cancelled == 1


@pytest.mark.asyncio
async def test_safe_task_controls_start_and_stop_the_actual_bound_loop(database):
    components = bot._admin_subsystem.components
    user = _member()
    interaction = _interaction(user)
    task = FakeLoop()
    spec = _service("operations.janitor")
    with _ready_dashboard(database, patch.object(bot, "memory_janitor_task", task)):
        initial = components.service_snapshot(spec, interaction.guild, _schema())
        detail = components.ControlServiceDetailView(user.id, 1, spec["key"], initial)
        await detail.enable.callback(interaction)
        assert task.started == 1
        assert interaction.response.defer.await_count == 1

        running = components.service_snapshot(spec, interaction.guild, _schema())
        assert running["state"] == "ON"
        detail = components.ControlServiceDetailView(user.id, 1, spec["key"], running)
        await detail.disable.callback(interaction)
        assert task.cancelled == 1
        assert task.running is False
        assert interaction.followup.send.await_count == 2


@pytest.mark.asyncio
async def test_room_cleanup_enable_requires_confirmation_and_uses_guarded_runtime_only(database):
    components = bot._admin_subsystem.components
    user = _member()
    interaction = _interaction(user)
    spec = _service("gaming_rooms.cleanup")
    start = AsyncMock(return_value={"requested": ["GuardedCleanup"], "status": {"guarded_running": True}})
    status = {"temp_voice_running": False, "smart_running": False, "fast_running": False,
              "guarded_running": False, "cleanup_running": False}
    with _ready_dashboard(database,
                          patch.object(bot.C, "GAME_ROOM_CLEANUP_ENABLED", False),
                          patch.object(bot, "_GAME_ROOM_RESERVATIONS_ENABLED", True),
                          patch.object(bot, "room_cleanup_status", return_value=status),
                          patch.object(bot, "start_room_cleanup_tasks", start)):
        initial = components.service_snapshot(spec, interaction.guild, _schema())
        assert initial["state"] == "OFF", initial
        detail = components.ControlServiceDetailView(user.id, 1, spec["key"], initial)
        await detail.enable.callback(interaction)
        confirmation = interaction.response.send_message.await_args.kwargs["view"]
        assert isinstance(confirmation, components.ControlServiceActionConfirm)
        start.assert_not_awaited()
        assert bot.C.GAME_ROOM_CLEANUP_ENABLED is False

        await confirmation.confirm.callback(interaction)
        start.assert_awaited_once()
        assert bot.C.GAME_ROOM_CLEANUP_ENABLED is True
        assert "تم طلب تشغيل التنظيف المحروس" in interaction.followup.send.await_args.args[0]


def test_room_cleanup_status_exposes_every_worker_without_starting_anything():
    status = bot.room_cleanup_status()
    assert set(("temp_voice_running", "smart_running", "fast_running", "guarded_running",
                "cleanup_running", "temp_voice_enabled", "smart_enabled", "guarded_enabled")) <= set(status)
    assert status["cleanup_running"] is any(status[key] for key in (
        "temp_voice_running", "smart_running", "fast_running", "guarded_running"))
