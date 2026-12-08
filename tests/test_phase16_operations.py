"""Phase 16 counters, ticket state transitions, and wipe coverage on synthetic SQLite only."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import migration_readiness
import ticket_feedback
from db import operations, schema, ticket_lifecycle, ticket_ratings, wipe


_PHASE16 = Path(__file__).resolve().parents[1] / 'migrations' / 'phase16_operations_and_ticket_feedback.sql'


@pytest.fixture
def phase16_db(tmp_path):
    path = str(tmp_path / 'phase16-synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        conn.executescript(_PHASE16.read_text(encoding='utf-8'))
        conn.executescript('''
            CREATE TABLE warnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL, reason TEXT NOT NULL, by_id INTEGER NOT NULL,
                created_at REAL NOT NULL);
            CREATE TABLE vouches (
                guild_id INTEGER NOT NULL, service_id INTEGER NOT NULL,
                seller_id INTEGER NOT NULL, buyer_id INTEGER NOT NULL,
                stars INTEGER NOT NULL, created_at REAL NOT NULL,
                PRIMARY KEY (guild_id, service_id, buyer_id));
        ''')
    return path


def _close_ticket(path, channel_id, *, kind='support', opener_id=2, source_id=0,
                  opened_at=100, attempted_at=110, closed_at=120):
    ticket_lifecycle.record_open(path, 1, channel_id, opener_id, kind,
                                 source_id=source_id, opened_at=opened_at)
    assert ticket_lifecycle.begin_close(path, 1, channel_id, opener_id, kind,
                                        source_id=source_id, attempted_at=attempted_at)
    assert ticket_lifecycle.finish_close(path, 1, channel_id, deleted=True, closed_at=closed_at)


def test_aggregate_counts_use_scoped_day_window_and_lifecycle_states(phase16_db):
    path = phase16_db
    assert operations.record_verification(path, 1, 2, verified_at=100)
    assert not operations.record_verification(path, 1, 2, verified_at=101)
    operations.record_anti_nuke(path, 1, 'infra', created_at=107)
    operations.record_anti_nuke(path, 2, 'mod', created_at=108)
    with sqlite3.connect(path) as conn:
        conn.executemany('INSERT INTO warnings (guild_id,user_id,reason,by_id,created_at) VALUES (?,?,?,?,?)', [
            (1, 2, 'synthetic', 9, 106), (1, 3, 'synthetic', 9, 130),
        ])

    _close_ticket(path, 10, opened_at=101, attempted_at=109, closed_at=111)
    ticket_lifecycle.record_open(path, 1, 11, 3, 'streamer', opened_at=102)
    assert ticket_lifecycle.begin_close(path, 1, 11, 3, 'streamer', attempted_at=112)
    assert ticket_lifecycle.finish_close(path, 1, 11, deleted=False)
    ticket_lifecycle.record_open(path, 1, 12, 4, 'deal', source_id=7, opened_at=103)

    assert operations.read_summary(path, 1, 100, 120) == {
        'verified_new': 1,
        'tickets_opened': 3,
        'tickets_closed': 1,
        'tickets_open_ledger': 1,
        'tickets_unresolved': 1,
        'moderation_warnings': 1,
        'anti_nuke_alerts': 1,
    }
    with pytest.raises(ValueError):
        operations.read_summary(path, 1, 120, 120)


def test_daily_summary_claim_is_concurrent_at_most_once_and_conditionally_finalized(phase16_db):
    path = phase16_db
    with ThreadPoolExecutor(max_workers=8) as pool:
        attempts = list(pool.map(
            lambda _index: operations.claim_daily_summary(path, 1, '2030-01-01', created_at=100),
            range(8),
        ))
    successful = [attempt for attempt in attempts if attempt is not None]
    assert len(successful) == 1
    attempt = successful[0]
    assert len(attempt) == 32
    assert operations.read_daily_summary_receipt(path, 1, '2030-01-01') == 'reserved'
    with pytest.raises(operations.SummaryConflict):
        operations.mark_daily_summary_sent(path, 1, '2030-01-01', 'f' * 32, 900, updated_at=101)
    operations.mark_daily_summary_unknown(path, 1, '2030-01-01', attempt, updated_at=101)
    assert operations.read_daily_summary_receipt(path, 1, '2030-01-01') == 'unknown'
    assert operations.claim_daily_summary(path, 1, '2030-01-01', created_at=102) is None

    second = operations.claim_daily_summary(path, 2, '2030-01-01', created_at=100)
    operations.mark_daily_summary_sent(path, 2, '2030-01-01', second, 901, updated_at=101)
    assert operations.read_daily_summary_receipt(path, 2, '2030-01-01') == 'sent'
    assert operations.claim_daily_summary(path, 2, '2030-01-01', created_at=102) is None
    with pytest.raises(ValueError):
        operations.claim_daily_summary(path, 1, '2030-02-30', created_at=100)


def test_lifecycle_close_is_concurrent_fenced_and_checks_timestamps(phase16_db):
    path = phase16_db
    ticket_lifecycle.record_open(path, 1, 20, 2, 'support', opened_at=100)
    with ThreadPoolExecutor(max_workers=6) as pool:
        started = list(pool.map(
            lambda _index: ticket_lifecycle.begin_close(
                path, 1, 20, 2, 'support', attempted_at=110),
            range(6),
        ))
    assert started.count(True) == 1
    assert started.count(False) == 5
    with pytest.raises(ticket_lifecycle.TicketLifecycleConflict):
        ticket_lifecycle.finish_close(path, 1, 20, deleted=True, closed_at=109)
    assert ticket_lifecycle.finish_close(path, 1, 20, deleted=False)
    assert not ticket_lifecycle.begin_close(path, 1, 20, 2, 'support', attempted_at=120)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT state,closed_at FROM ticket_lifecycle WHERE channel_id=20').fetchone() == (
            'unknown', None)


def test_ticket_ratings_require_confirmed_closure_and_store_one_private_star(phase16_db):
    path = phase16_db
    _close_ticket(path, 30, opened_at=100, attempted_at=110, closed_at=120)
    token = ticket_ratings.create_request(path, 1, 30, 2, -30, 0, created_at=130)
    assert token and len(token) == 32
    assert ticket_ratings.create_request(path, 1, 30, 2, -30, 0, created_at=131) is None
    ticket_ratings.mark_sent(path, token, 930)
    assert ticket_ratings.submit(path, 930, 99, 5, submitted_at=131) == 'forbidden'
    with pytest.raises(ValueError):
        ticket_ratings.submit(path, 930, 2, 0, submitted_at=131)
    assert ticket_ratings.submit(path, 930, 2, 5, submitted_at=131) == 'submitted'
    assert ticket_ratings.submit(path, 930, 2, 4, submitted_at=132) == 'already'
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT seller_id,buyer_id,stars FROM vouches').fetchone() == (0, 2, 5)
        assert conn.execute('SELECT state,stars FROM ticket_rating_requests').fetchone() == ('submitted', 5)

    ticket_lifecycle.record_open(path, 1, 31, 4, 'deal', source_id=71, opened_at=100)
    ticket_lifecycle.begin_close(path, 1, 31, 4, 'deal', source_id=71, attempted_at=110)
    ticket_lifecycle.finish_close(path, 1, 31, deleted=True, closed_at=120)
    service_token = ticket_ratings.create_request(path, 1, 31, 4, 7, 8, created_at=130)
    ticket_ratings.mark_sent(path, service_token, 931)
    assert ticket_ratings.submit(path, 931, 4, 4, submitted_at=131) == 'submitted'

    _close_ticket(path, 32, opener_id=5, opened_at=100, attempted_at=110, closed_at=120)
    expiring = ticket_ratings.create_request(path, 1, 32, 5, -32, 0,
                                            created_at=130, expires_at=131)
    ticket_ratings.mark_sent(path, expiring, 932)
    assert ticket_ratings.submit(path, 932, 5, 3, submitted_at=131) == 'expired'

    ticket_lifecycle.record_open(path, 1, 33, 6, 'support', opened_at=100)
    with pytest.raises(ticket_ratings.TicketRatingConflict):
        ticket_ratings.create_request(path, 1, 33, 6, -33, 0, created_at=130)


@pytest.mark.asyncio
async def test_uncertain_private_rating_dm_is_locked_without_automatic_resend(phase16_db):
    path = phase16_db
    _close_ticket(path, 40, opener_id=5, opened_at=100, attempted_at=110, closed_at=120)
    member = SimpleNamespace(id=5, bot=False, send=AsyncMock(side_effect=TimeoutError('synthetic')))
    guild = SimpleNamespace(id=1, name='Synthetic', get_member=lambda user_id: member if user_id == 5 else None)
    view = object()

    assert not await ticket_feedback.send_rating_request(
        guild, path=path, channel_id=40, user_id=5, service_id=-40, seller_id=0,
        kind='ticket', view=view)
    assert not await ticket_feedback.send_rating_request(
        guild, path=path, channel_id=40, user_id=5, service_id=-40, seller_id=0,
        kind='ticket', view=view)
    member.send.assert_awaited_once()
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT state,message_id FROM ticket_rating_requests').fetchone() == ('unknown', None)


def test_latest_schema_passes_wipe_preflight_and_wipe_clears_rob_run_data(tmp_path):
    path = str(tmp_path / 'synthetic-wipe.sqlite')
    with sqlite3.connect(path) as conn:
        schema.initialize_schema(conn, {'twitch': 'Twitch', 'youtube': 'YouTube'})
        for name in migration_readiness.validate_migration_inventory():
            conn.executescript((Path(__file__).resolve().parents[1] / 'migrations' / name)
                               .read_text(encoding='utf-8'))
        for name in wipe.TABLES:
            conn.execute(f'CREATE TABLE IF NOT EXISTS {name} (guild_id INTEGER)')
        conn.execute('INSERT INTO verification_events VALUES (1,2,100)')
        conn.execute("INSERT INTO anti_nuke_events (guild_id,bucket,created_at) VALUES (1,'infra',101)")
        conn.execute("INSERT INTO admin_daily_summary_receipts VALUES (1,'2030-01-01','sent',?,900,100,100)",
                     ('a' * 32,))
        conn.execute("INSERT INTO ticket_lifecycle VALUES (1,10,2,'support',0,100,'closed',101,102)")
        conn.execute("INSERT INTO ticket_rating_requests VALUES (?,1,10,2,-10,0,103,200,NULL,'reserved',NULL)",
                     ('b' * 32,))
        conn.execute("INSERT INTO rob_run_sync_state "
                     "(guild_id,source_fingerprint,last_attempt_at,last_success_at,consecutive_failures,updated_at) "
                     "VALUES (1,?,104,104,0,104)", ('c' * 64,))
        conn.execute("INSERT INTO rob_run_snapshots "
                     "VALUES (1,'collections',?,?,?, ?,104,104,?)",
                     ('d' * 64, 'Collections', 'approved baseline',
                      'https://docs.example.org/rob-run/collections', None))
        conn.execute("INSERT INTO rob_run_reviews "
                     "(guild_id,section,base_hash,candidate_hash,latest_hash_seen,latest_seen_at,title,"
                     "candidate_text,source_url,diff_summary,state,delivery_state,created_at,review_due_at) "
                     "VALUES (1,'collections',?,?,?,?,?,?,?,?,'pending','ready',105,86505)",
                     ('d' * 64, 'e' * 64, 'e' * 64, 105, 'Collections v2', 'candidate',
                      'https://docs.example.org/rob-run/collections', 'Changed lines +1'))
        conn.execute("INSERT INTO rob_run_snapshot_history "
                     "(guild_id,section,old_hash,new_hash,old_title,new_title,source_url,diff_summary,changed_at,reviewer_id) "
                     "VALUES (1,'collections',?,?,?,?,?,?,106,7)",
                     ('d' * 64, 'e' * 64, 'Collections', 'Collections v2',
                      'https://docs.example.org/rob-run/collections', 'Changed lines +1'))
    wipe.preflight(path)
    wipe.clear(path, 1, 10 << 22)
    with sqlite3.connect(path) as conn:
        for table in ('verification_events', 'anti_nuke_events', 'admin_daily_summary_receipts',
                      'ticket_lifecycle', 'ticket_rating_requests', 'rob_run_sync_state',
                      'rob_run_snapshots', 'rob_run_reviews', 'rob_run_snapshot_history'):
            assert conn.execute(f'SELECT COUNT(*) FROM {table} WHERE guild_id=1').fetchone() == (0,)
        assert conn.execute('SELECT COUNT(*) FROM xp_wipe_epochs WHERE guild_id=1').fetchone() == (1,)
