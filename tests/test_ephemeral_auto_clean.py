"""قرار المالك: حد عمر رسايل البوت المؤقتة (EPHEMERAL_MSG_TTL) — فحوصات التنظيف المركزي.

كل كائنات Discord هنا синтية (MagicMock) — لا اتصال شبكة ولا حلقة أحداث حقيقية.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import bot


def _fake_response_parent():
    parent = MagicMock()
    parent.delete_original_response = AsyncMock()
    return parent


def test_ephemeral_text_response_gets_delete_after():
    """الرد المؤقت النصي يحمل delete_after = EPHEMERAL_MSG_TTL تلقائيًا."""
    wrapped = discord.InteractionResponse.send_message
    original = AsyncMock(return_value=MagicMock())
    resp = SimpleNamespace(_parent=_fake_response_parent())
    with patch.object(wrapped, "__wrapped__", original):
        asyncio.run(wrapped(resp, "مرحبًا", ephemeral=True))
    _, kwargs = original.await_args
    assert kwargs["ephemeral"] is True
    assert kwargs["delete_after"] == float(bot.C.EPHEMERAL_MSG_TTL)


def test_public_response_untouched():
    """الرد العام (غير المؤقت) لا يُضاف له أي delete_after — اللوحات محمية."""
    wrapped = discord.InteractionResponse.send_message
    original = AsyncMock(return_value=MagicMock())
    resp = SimpleNamespace(_parent=_fake_response_parent())
    with patch.object(wrapped, "__wrapped__", original):
        asyncio.run(wrapped(resp, "panel", embed=MagicMock()))
    _, kwargs = original.await_args
    assert "delete_after" not in kwargs


def test_caller_delete_after_respected():
    """لو الموقع حدد delete_after بنفسه فقيمته تحترم ولا تُستبدل."""
    wrapped = discord.InteractionResponse.send_message
    original = AsyncMock(return_value=MagicMock())
    resp = SimpleNamespace(_parent=_fake_response_parent())
    with patch.object(wrapped, "__wrapped__", original):
        asyncio.run(wrapped(resp, "x", ephemeral=True, delete_after=15))
    _, kwargs = original.await_args
    assert kwargs["delete_after"] == 15


def test_ephemeral_view_response_binds_interaction_not_delete_after():
    """الرد المؤقت بواجهة أزرار: بدون delete_after، والتفاعل يرتبط بالواجهة للحذف عند المهلة."""
    wrapped = discord.InteractionResponse.send_message
    original = AsyncMock(return_value=MagicMock())
    resp = SimpleNamespace(_parent=_fake_response_parent())
    view = bot._SafeView(timeout=180)
    with patch.object(wrapped, "__wrapped__", original):
        asyncio.run(wrapped(resp, "اختر", view=view, ephemeral=True))
    _, kwargs = original.await_args
    assert "delete_after" not in kwargs
    assert view._ephemeral_interaction is resp._parent


def test_ephemeral_persistent_view_never_bound():
    """الواجهة الثابتة (timeout=None — لوحات أساسية) لا تُربط ولا تُحذف أبدًا."""
    wrapped = discord.InteractionResponse.send_message
    original = AsyncMock(return_value=MagicMock())
    resp = SimpleNamespace(_parent=_fake_response_parent())
    view = bot._SafeView(timeout=None)
    view.timeout = None
    with patch.object(wrapped, "__wrapped__", original):
        asyncio.run(wrapped(resp, "لوحة", view=view, ephemeral=True))
    _, kwargs = original.await_args
    assert "delete_after" not in kwargs
    assert view._ephemeral_interaction is None


def test_safe_view_timeout_deletes_bound_message():
    """انتهاء مهلة الواجهة يحذف الرسالة المؤقتة المرتبطة بسكوت تام."""
    view = bot._SafeView(timeout=10)
    msg = MagicMock()
    msg.delete = AsyncMock()
    view._ephemeral_message = msg
    asyncio.run(view.on_timeout())
    msg.delete.assert_awaited_once()
    assert view._ephemeral_message is None


def test_safe_view_timeout_deletes_bound_interaction_original():
    """الواجهة المرتبطة بالرد الأصلي تحذفه عند المهلة وتتجاهل فشل الحذف المتوقع."""
    view = bot._SafeView(timeout=10)
    interaction = SimpleNamespace(
        delete_original_response=AsyncMock(side_effect=discord.NotFound(MagicMock(), MagicMock())))
    view._ephemeral_interaction = interaction
    asyncio.run(view.on_timeout())  # لا استثناء — الفشل المتوقع مسكت
    interaction.delete_original_response.assert_awaited_once()


def test_webhook_wrapper_skips_channel_webhooks():
    """ويبهوك قناة عادي (غير application) يمر دون أي لمس — حتى لو ephemeral بالخطأ."""
    wrapped = discord.Webhook.send
    original = AsyncMock(return_value=MagicMock())
    wh = MagicMock()
    wh.type = discord.WebhookType.incoming
    with patch.object(wrapped, "__wrapped__", original):
        asyncio.run(wrapped(wh, "hi", ephemeral=True))
    original.assert_awaited_once_with(wh, "hi", ephemeral=True)


def test_webhook_wrapper_schedules_delete_for_ephemeral_followup():
    """الـ followup المؤقت عبر ويبهوك البوت يُجدول حذفه بعد EPHEMERAL_MSG_TTL."""
    wrapped = discord.Webhook.send
    message = MagicMock()
    message.delete = AsyncMock()
    original = AsyncMock(return_value=message)
    wh = MagicMock()
    wh.type = discord.WebhookType.application
    captured = {}

    def _fake_spawn(coro):
        captured["coro"] = coro

    with (patch.object(wrapped, "__wrapped__", original),
          patch.object(bot.C, "EPHEMERAL_MSG_TTL", 0.01),
          patch.object(bot, "_spawn_auto_clean", _fake_spawn)):
        result = asyncio.run(wrapped(wh, "تم!", ephemeral=True))
    assert result is message
    original.assert_awaited_once_with(wh, "تم!", ephemeral=True)
    # ننفّذ الكوروتين المجدول يدويًا لنؤكد أنه يحذف الرسالة فعليًا
    asyncio.run(captured["coro"])
    message.delete.assert_awaited_once()


def test_webhook_wrapper_ephemeral_view_binds_message():
    """الـ followup المؤقت بواجهة: الرسالة تُربط بالواجهة لحذفها عند المهلة."""
    wrapped = discord.Webhook.send
    message = MagicMock()
    original = AsyncMock(return_value=message)
    wh = MagicMock()
    wh.type = discord.WebhookType.application
    view = bot._SafeView(timeout=30)
    with patch.object(wrapped, "__wrapped__", original):
        asyncio.run(wrapped(wh, "قائمة", view=view, ephemeral=True))
    assert view._ephemeral_message is message
    assert view._ephemeral_interaction is None


def test_delete_when_expired_swallows_expected_failures():
    """فشل الحذف المتوقع (توكن منتهي/رسالة مفقودة) لا يرفع أي استثناء."""
    msg = MagicMock()
    msg.delete = AsyncMock(side_effect=discord.NotFound(MagicMock(), MagicMock()))
    asyncio.run(bot._delete_when_expired(lambda: msg.delete(), 0))
    msg.delete.assert_awaited_once()


def test_spawn_auto_clean_without_loop_closes_coroutine():
    """بدون حلقة أحداث: الكوروتين يُغلق بأمان ولا يُنشأ task."""
    async def _inner():
        pass

    coro = _inner()
    assert coro.cr_frame is not None
    bot._spawn_auto_clean(coro)  # خارج asyncio.run — لا حلقة → إغلاق آمن
    assert coro.cr_frame is None
