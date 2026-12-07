"""Conditional MVP state transitions; no Discord I/O or schema creation.

These operations do not make remote announcements atomic with SQLite.
"""
from contextlib import closing

from db import xp


def _write(path, sql, params):
    with closing(xp.connect(path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            count = conn.execute(sql, params).rowcount
            conn.commit()
            return count == 1
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def bind_channel(path, guild_id, kind, key, channel_id, now):
    return _write(path, "UPDATE mvp_period_runs SET announcement_channel_id=?, "
                  "channel_resolution_required=0, updated_at=? "
                  "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='pending' "
                  "AND send_attempted_at IS NULL AND COALESCE(announcement_channel_id, 0)<=0",
                  (channel_id, now, guild_id, kind, key))


def clear_channel_resolution(path, guild_id, kind, key, channel_id, now):
    return _write(path, "UPDATE mvp_period_runs SET channel_resolution_required=0, updated_at=? "
                  "WHERE guild_id=? AND period_kind=? AND period_key=? "
                  "AND status IN ('pending', 'sending') AND channel_resolution_required=1 "
                  "AND announcement_channel_id=?", (now, guild_id, kind, key, channel_id))


def reconcile_sent(path, guild_id, kind, key, message_id, attempted_at, lease_until, now):
    return _write(path, "UPDATE mvp_period_runs SET status='sent', message_id=?, lease_until=0, updated_at=? "
                  "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='sending' "
                  "AND send_attempted_at=? AND lease_until=?",
                  (message_id, now, guild_id, kind, key, attempted_at, lease_until))


def recover_legacy(path, guild_id, kind, key, message_id, now):
    return _write(path, "UPDATE mvp_period_runs SET status='done', message_id=?, lease_until=0, "
                  "reward_applied=0, legacy_reward_unknown=1, updated_at=? "
                  "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='pending'",
                  (message_id, now, guild_id, kind, key))


def claim_send(path, guild_id, kind, key, now, lease_until):
    return _write(path, "UPDATE mvp_period_runs SET status='sending', send_attempted_at=?, lease_until=?, updated_at=? "
                  "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='pending'",
                  (now, lease_until, now, guild_id, kind, key))


def finalize_send(path, guild_id, kind, key, message_id, attempted_at, now):
    return _write(path, "UPDATE mvp_period_runs SET status='sent', message_id=?, lease_until=0, updated_at=? "
                  "WHERE guild_id=? AND period_kind=? AND period_key=? AND status='sending' "
                  "AND send_attempted_at=?", (message_id, now, guild_id, kind, key, attempted_at))


def mark_done(path, guild_id, kind, key, now):
    return _write(path, "UPDATE mvp_period_runs SET status='done', updated_at=? "
                  "WHERE guild_id=? AND period_kind=? AND period_key=? AND reward_applied=1",
                  (now, guild_id, kind, key))
