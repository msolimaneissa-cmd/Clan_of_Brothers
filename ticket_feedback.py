"""Discord delivery wrapper for private, one-click ticket rating requests."""
import asyncio
import logging
import sqlite3
import time

import discord

from db import ticket_ratings

log = logging.getLogger(__name__)


async def send_rating_request(guild, *, path, channel_id, user_id, service_id, seller_id,
                              kind, view):
    """Send at most one private rating prompt after a ticket is confirmed closed.

    Request state is reserved before the DM. Any send or persistence ambiguity
    is fenced as unknown and is never retried automatically.
    """
    if kind not in ("ticket", "deal"):
        raise ValueError("Unsupported ticket rating context")
    member = guild.get_member(user_id) if guild is not None else None
    if member is None or getattr(member, "bot", True):
        return False
    try:
        token = await asyncio.to_thread(
            ticket_ratings.create_request, path, guild.id, channel_id, user_id,
            service_id, seller_id, created_at=time.time(),
        )
    except (sqlite3.Error, OSError, ValueError, TypeError, ticket_ratings.TicketRatingConflict):
        log.warning("Ticket rating request could not be recorded; no prompt sent")
        return False
    if token is None:
        return False
    label = "تذكرة الدعم" if kind == "ticket" else "صفقة المتجر"
    storage_note = ("سيُحفظ التقييم كمؤشر مجمّع لجودة الدعم." if kind == "ticket"
                    else "سيُحفظ التقييم في سجل تزكية الخدمة.")
    english_note = ("Your support rating is stored as an aggregate service metric."
                    if kind == "ticket" else "Your rating is stored in the service vouch ledger.")
    try:
        message = await member.send(
            f"⭐ أُغلقت {label} في {guild.name}. اختر تقييمًا من 1 إلى 5 نجوم؛ {storage_note}\n"
            f"{english_note} Tap one star rating; no written comment is collected.",
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
            delete_after=1800,  # [إصلاح F-18] طلب التقييم مؤقت — نافذة 30 دقيقة للتصويت
        )
        message_id = getattr(message, "id", None)
        if type(message_id) is not int or message_id <= 0:
            raise ValueError("Rating prompt send could not be verified")
    except Exception:
        try:
            await asyncio.to_thread(ticket_ratings.mark_unknown, path, token)
        except (sqlite3.Error, OSError, ValueError, ticket_ratings.TicketRatingConflict):
            log.warning("Uncertain ticket rating prompt remains locked for review")
        log.info("Ticket rating DM unavailable or uncertain; no resend will be attempted")
        return False
    try:
        await asyncio.to_thread(ticket_ratings.mark_sent, path, token, message_id)
    except (sqlite3.Error, OSError, ValueError, TypeError, ticket_ratings.TicketRatingConflict):
        # The DM may already exist. Try to fence the row as unknown; neither an
        # unknown send nor a lost receipt may trigger a replacement DM.
        try:
            await asyncio.to_thread(ticket_ratings.mark_unknown, path, token)
        except (sqlite3.Error, OSError, ValueError, TypeError, ticket_ratings.TicketRatingConflict):
            log.warning("Uncertain ticket rating DM remains locked for review")
        log.warning("Ticket rating DM sent but could not be linked; no resend will be attempted")
        return False
    return True
