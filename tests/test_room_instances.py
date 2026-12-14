"""Team-room instance ledger tests on synthetic SQLite databases only."""
import concurrent.futures
import sqlite3
from pathlib import Path

import pytest

from db import room_instances
from db.schema import initialize_schema


def _database(tmp_path: Path) -> Path:
    path = tmp_path / "rooms.sqlite3"
    with sqlite3.connect(path) as db:
        initialize_schema(db, {})
    return path


def _room(guild_id: int, owner_id: int, channel_id: int, game: str) -> dict:
    return {
        "guild_id": guild_id,
        "owner_id": owner_id,
        "channel_id": channel_id,
        "game": game,
        "emoji": "🎮",
        "mode": "trio",
        "limit_n": 3,
        "locked": False,
        "name_pinned": False,
        "status_text": "Team room",
        "panel_msg_id": 0,
        "lfg_msg_id": 0,
        "lfg_channel_id": 0,
        "permitted_ids": [],
        "blocked_ids": [],
        "peak": 0,
        "joined_ever": False,
        "empty_since": 0.0,
        "created_at": 1_800_000_000.0,
    }


def _create(path: Path, guild_id: int, owner_id: int, channel_id: int, game: str) -> str:
    attempt = room_instances.reserve(
        str(path), guild_id, owner_id, game,
        channel_count=10, max_channels=475, max_active=400,
    )
    room_instances.begin_create(str(path), guild_id, owner_id, attempt)
    room_instances.record_created(
        str(path), guild_id, owner_id, attempt,
        _room(guild_id, owner_id, channel_id, game),
    )
    return attempt


def test_many_teams_can_create_separate_rooms_for_the_same_game(tmp_path):
    path = _database(tmp_path)
    first = _create(path, 1, 11, 101, "Rocket League")
    second = _create(path, 1, 12, 102, "Rocket League")

    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id,game,channel_id FROM game_rooms ORDER BY owner_id"
        ).fetchall() == [(11, "Rocket League", 101), (12, "Rocket League", 102)]
        assert db.execute(
            "SELECT state,channel_id FROM room_instance_intents ORDER BY owner_id"
        ).fetchall() == [("recorded", 101), ("recorded", 102)]
    assert first != second


def test_owner_is_locked_across_games_and_legacy_room_tables(tmp_path):
    path = _database(tmp_path)
    _create(path, 1, 11, 101, "Rocket League")
    with pytest.raises(room_instances.RoomInstanceConflict, match="active or unresolved"):
        room_instances.reserve(
            str(path), 1, 11, "Valorant", channel_count=11,
            max_channels=475, max_active=400,
        )

    # A legacy smart room and a legacy temporary voice both keep their owner
    # reserved; the new room flow must not create across those systems.
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO smart_rooms (guild_id,category_id,chat_id,voice_ids,owner_id,kind,game,created_at) "
            "VALUES (1,201,202,'[203,204]',13,'game','Valorant',1)"
        )
        db.execute("INSERT INTO temp_voices VALUES (1,205,14,1)")
    for owner_id in (13, 14):
        with pytest.raises(room_instances.RoomInstanceConflict, match="legacy room system"):
            room_instances.reserve(
                str(path), 1, owner_id, "Valorant", channel_count=12,
                max_channels=475, max_active=400,
            )


def test_unknown_create_is_a_permanent_no_retry_fence(tmp_path):
    path = _database(tmp_path)
    attempt = room_instances.reserve(
        str(path), 1, 11, "Fortnite", channel_count=10,
        max_channels=475, max_active=400,
    )
    room_instances.begin_create(str(path), 1, 11, attempt)
    room_instances.mark_create_unknown(str(path), 1, 11, attempt, channel_id=101)

    observed = room_instances.for_channel(str(path), 1, 101)
    assert observed == {
        "guild_id": 1, "owner_id": 11, "attempt_nonce": attempt,
        "game": "Fortnite", "state": "unknown", "channel_id": 101,
    }
    with pytest.raises(room_instances.RoomInstanceConflict, match="active or unresolved"):
        room_instances.reserve(
            str(path), 1, 11, "Fortnite", channel_count=10,
            max_channels=475, max_active=400,
        )


def test_owner_transfer_moves_both_ledgers_and_checks_other_room_systems(tmp_path):
    path = _database(tmp_path)
    _create(path, 1, 11, 101, "Rocket League")

    room_instances.transfer_owner(str(path), 1, 101, 11, 12)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id FROM game_rooms WHERE guild_id=1 AND channel_id=101"
        ).fetchone() == (12,)
        assert db.execute(
            "SELECT owner_id,state,channel_id FROM room_instance_intents WHERE guild_id=1"
        ).fetchone() == (12, "recorded", 101)

    with pytest.raises(room_instances.RoomInstanceConflict, match="active or unresolved"):
        room_instances.reserve(
            str(path), 1, 12, "Valorant", channel_count=11,
            max_channels=475, max_active=400,
        )
    # The former owner is no longer the room owner and can create a separate team.
    _create(path, 1, 11, 102, "Valorant")

    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO temp_voices VALUES (1,205,13,1)")
    with pytest.raises(room_instances.RoomInstanceConflict, match="legacy room system"):
        room_instances.transfer_owner(str(path), 1, 101, 12, 13)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id FROM game_rooms WHERE guild_id=1 AND channel_id=101"
        ).fetchone() == (12,)
        assert db.execute(
            "SELECT owner_id FROM room_instance_intents WHERE guild_id=1 AND channel_id=101"
        ).fetchone() == (12,)


def test_legacy_owner_transfers_enforce_the_shared_room_cap(tmp_path):
    path = _database(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO smart_rooms (guild_id,category_id,chat_id,voice_ids,owner_id,kind,game,created_at) "
            "VALUES (1,201,202,'[203,204]',11,'game','Valorant',1)"
        )
        db.execute("INSERT INTO temp_voices VALUES (1,205,12,1)")

    with pytest.raises(room_instances.RoomInstanceConflict, match="another system"):
        room_instances.transfer_legacy_owner(
            str(path), 1, "smart_rooms", 201, 11, 12)
    room_instances.transfer_legacy_owner(
        str(path), 1, "smart_rooms", 201, 11, 13)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id FROM smart_rooms WHERE guild_id=1 AND category_id=201"
        ).fetchone() == (13,)

    _create(path, 1, 14, 101, "Rocket League")
    with pytest.raises(room_instances.RoomInstanceConflict, match="active or unresolved"):
        room_instances.transfer_legacy_owner(
            str(path), 1, "temp_voices", 205, 12, 14)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id FROM temp_voices WHERE guild_id=1 AND channel_id=205"
        ).fetchone() == (12,)


@pytest.mark.parametrize("state", ["dispatching", "unknown", "deleted"])
def test_temp_voice_transfer_is_blocked_by_dispatched_or_unresolved_delete(tmp_path, state):
    path = _database(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO temp_voices VALUES (1,205,11,1)")
        db.execute("CREATE TABLE temp_voice_delete_intents "
                   "(guild_id INTEGER, channel_id INTEGER, state TEXT)")
        db.execute("INSERT INTO temp_voice_delete_intents VALUES (1,205,?)", (state,))

    with pytest.raises(room_instances.RoomInstanceConflict, match="deletion is in progress or unresolved"):
        room_instances.transfer_legacy_owner(str(path), 1, "temp_voices", 205, 11, 12)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id FROM temp_voices WHERE guild_id=1 AND channel_id=205"
        ).fetchone() == (11,)


def test_legacy_game_room_transfer_preserves_exact_recorded_reservation(tmp_path):
    path = _database(tmp_path)
    nonce = "a" * 32
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO game_rooms (channel_id,guild_id,owner_id,game,created_at) "
            "VALUES (101,1,11,'Valorant',1)"
        )
        db.execute("""CREATE TABLE game_room_reservations (
            guild_id INTEGER, game_id TEXT, state TEXT, attempt_nonce TEXT,
            channel_id INTEGER, updated_at REAL, PRIMARY KEY (guild_id,game_id))""")
        db.execute("""CREATE TABLE game_room_owner_reservations (
            guild_id INTEGER, owner_id INTEGER, game_id TEXT, attempt_nonce TEXT,
            PRIMARY KEY (guild_id,owner_id))""")
        db.execute("""CREATE TABLE game_room_creation_guards (
            guild_id INTEGER, game_id TEXT, attempt_nonce TEXT, state TEXT)""")
        db.execute("""CREATE TABLE game_room_cleanup_attempts (
            guild_id INTEGER, game_id TEXT, channel_id INTEGER, owner_id INTEGER,
            reservation_nonce TEXT, attempt_nonce TEXT, state TEXT, updated_at REAL)""")
        db.execute(
            "INSERT INTO game_room_reservations VALUES (1,'valorant','recorded',?,101,1)",
            (nonce,),
        )

    room_instances.transfer_owner(
        str(path), 1, 101, 11, 12, require_legacy_reservation=True)

    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id FROM game_rooms WHERE guild_id=1 AND channel_id=101"
        ).fetchone() == (12,)
        assert db.execute(
            "SELECT state,channel_id,attempt_nonce FROM game_room_reservations "
            "WHERE guild_id=1 AND game_id='valorant'"
        ).fetchone() == ("recorded", 101, nonce)
        assert db.execute("SELECT COUNT(*) FROM room_instance_intents").fetchone() == (0,)


def test_legacy_game_room_transfer_blocks_missing_or_pending_cleanup_records(tmp_path):
    path = _database(tmp_path)
    nonce = "a" * 32
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO game_rooms (channel_id,guild_id,owner_id,game,created_at) "
            "VALUES (101,1,11,'Valorant',1)"
        )
        db.execute("""CREATE TABLE game_room_reservations (
            guild_id INTEGER, game_id TEXT, state TEXT, attempt_nonce TEXT,
            channel_id INTEGER, updated_at REAL, PRIMARY KEY (guild_id,game_id))""")
        db.execute("""CREATE TABLE game_room_cleanup_attempts (
            guild_id INTEGER, game_id TEXT, channel_id INTEGER, owner_id INTEGER,
            reservation_nonce TEXT, attempt_nonce TEXT, state TEXT, updated_at REAL)""")
        db.execute(
            "INSERT INTO game_room_reservations VALUES (1,'valorant','recorded',?,101,1)",
            (nonce,),
        )
        db.execute(
            "INSERT INTO game_room_cleanup_attempts VALUES "
            "(1,'valorant',101,11,?,'b','dispatching',1)", (nonce,),
        )

    with pytest.raises(room_instances.RoomInstanceConflict, match="cleanup is pending"):
        room_instances.transfer_owner(
            str(path), 1, 101, 11, 12, require_legacy_reservation=True)
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM game_room_cleanup_attempts")
        db.execute("DELETE FROM game_room_reservations")
    with pytest.raises(room_instances.RoomInstanceConflict, match="reviewed reservation"):
        room_instances.transfer_owner(
            str(path), 1, 101, 11, 12, require_legacy_reservation=True)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id FROM game_rooms WHERE guild_id=1 AND channel_id=101"
        ).fetchone() == (11,)


def test_legacy_smart_transfer_moves_only_a_matching_recorded_intent(tmp_path):
    path = _database(tmp_path)
    attempt = "c" * 32
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO smart_rooms "
            "(guild_id,category_id,chat_id,voice_ids,owner_id,kind,game,created_at) "
            "VALUES (1,201,202,'[203,204]',11,'game','Valorant',1)"
        )
        db.execute(
            "INSERT INTO room_instance_intents "
            "(guild_id,owner_id,attempt_nonce,game,state,channel_id,created_at,updated_at) "
            "VALUES (1,11,?,'Valorant','recorded',201,1,1)", (attempt,)
        )

    room_instances.transfer_legacy_owner(str(path), 1, "smart_rooms", 201, 11, 12)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id FROM smart_rooms WHERE guild_id=1 AND category_id=201"
        ).fetchone() == (12,)
        assert db.execute(
            "SELECT owner_id,state,channel_id,attempt_nonce FROM room_instance_intents "
            "WHERE guild_id=1 AND channel_id=201"
        ).fetchone() == (12, "recorded", 201, attempt)

    deletion = room_instances.prepare_smart_delete(str(path), 1, 201, 12)
    assert deletion == attempt
    with pytest.raises(room_instances.RoomInstanceConflict, match="deleting, or unresolved"):
        room_instances.transfer_legacy_owner(str(path), 1, "smart_rooms", 201, 12, 13)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id FROM smart_rooms WHERE guild_id=1 AND category_id=201"
        ).fetchone() == (12,)
        assert db.execute(
            "SELECT owner_id,state FROM room_instance_intents WHERE guild_id=1 AND channel_id=201"
        ).fetchone() == (12, "deleting")


def test_unresolved_legacy_create_reservation_blocks_new_room(tmp_path):
    path = _database(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE game_room_reservations (
            guild_id INTEGER, game_id TEXT, state TEXT, attempt_nonce TEXT,
            channel_id INTEGER, updated_at REAL, PRIMARY KEY (guild_id,game_id))""")
        db.execute(
            "INSERT INTO game_room_reservations VALUES (1,'valorant','reserved',?,NULL,1)",
            ("a" * 32,),
        )

    with pytest.raises(room_instances.RoomInstanceConflict, match="outcome requires review"):
        room_instances.reserve(
            str(path), 1, 11, "Valorant", channel_count=10,
            max_channels=475, max_active=400,
        )
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM room_instance_intents").fetchone() == (0,)


def test_orphan_legacy_create_guard_blocks_create_and_legacy_transfer(tmp_path):
    path = _database(tmp_path)
    nonce = "a" * 32
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO temp_voices VALUES (1,205,11,1)")
        db.execute("CREATE TABLE game_room_creation_guards "
                   "(guild_id INTEGER, game_id TEXT, attempt_nonce TEXT, state TEXT)")
        db.execute(
            "INSERT INTO game_room_creation_guards VALUES (1,'valorant',?,'dispatching')",
            (nonce,),
        )

    with pytest.raises(room_instances.RoomInstanceConflict, match="create guard requires review"):
        room_instances.reserve(
            str(path), 1, 12, "Valorant", channel_count=10,
            max_channels=475, max_active=400,
        )
    with pytest.raises(room_instances.RoomInstanceConflict, match="create guard requires review"):
        room_instances.transfer_legacy_owner(str(path), 1, "temp_voices", 205, 11, 12)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT owner_id FROM temp_voices WHERE guild_id=1 AND channel_id=205"
        ).fetchone() == (11,)
        assert db.execute("SELECT COUNT(*) FROM room_instance_intents").fetchone() == (0,)


def test_only_confirmed_delete_releases_the_owner(tmp_path):
    path = _database(tmp_path)
    _create(path, 1, 11, 101, "Rocket League")
    attempt = room_instances.prepare_delete(str(path), 1, 101, 11)
    assert attempt
    with pytest.raises(room_instances.RoomInstanceConflict, match="in progress"):
        room_instances.prepare_delete(str(path), 1, 101, 11)
    room_instances.record_deleted(str(path), 1, 11, 101, attempt)

    _create(path, 1, 11, 102, "Valorant")
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT game,channel_id FROM game_rooms WHERE guild_id=1 AND owner_id=11"
        ).fetchall() == [("Valorant", 102)]


def test_smart_room_delete_intent_is_resumable_but_owner_locked_until_confirmed(tmp_path):
    path = _database(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO smart_rooms "
            "(guild_id,category_id,chat_id,voice_ids,owner_id,kind,game,created_at) "
            "VALUES (1,201,202,'[203,204]',11,'game','Valorant',1)"
        )

    attempt = room_instances.prepare_smart_delete(str(path), 1, 201, 11)
    assert len(attempt) == 32
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT state,channel_id FROM room_instance_intents WHERE guild_id=1 AND owner_id=11"
        ).fetchone() == ("deleting", 201)
    with pytest.raises(room_instances.RoomInstanceConflict, match="already in progress"):
        room_instances.prepare_smart_delete(str(path), 1, 201, 11)
    with pytest.raises(room_instances.RoomInstanceConflict, match="active or unresolved"):
        room_instances.reserve(
            str(path), 1, 11, "Fortnite", channel_count=10,
            max_channels=475, max_active=400,
        )

    room_instances.mark_delete_unknown(str(path), 1, 11, 201, attempt)
    resumed = room_instances.prepare_smart_delete(str(path), 1, 201, 11)
    assert resumed == attempt
    with pytest.raises(room_instances.RoomInstanceConflict, match="not confirmed"):
        room_instances.record_smart_deleted(str(path), 1, 201, 11, "b" * 32)
    room_instances.record_smart_deleted(str(path), 1, 201, 11, attempt)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM smart_rooms WHERE guild_id=1").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM room_instance_intents WHERE guild_id=1").fetchone() == (0,)
    _create(path, 1, 11, 301, "Fortnite")


def test_smart_room_delete_needs_exact_owner_and_resource_intent(tmp_path):
    path = _database(tmp_path)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO smart_rooms "
            "(guild_id,category_id,chat_id,voice_ids,owner_id,kind,game,created_at) "
            "VALUES (1,201,202,'[203,204]',11,'game','Valorant',1)"
        )
        db.execute(
            "INSERT INTO room_instance_intents "
            "(guild_id,owner_id,attempt_nonce,game,state,channel_id,created_at,updated_at) "
            "VALUES (1,12,?,'Other','recorded',201,1,1)", ("a" * 32,)
        )
    with pytest.raises(room_instances.RoomInstanceConflict, match="conflicting owner or delete intent"):
        room_instances.prepare_smart_delete(str(path), 1, 201, 11)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT owner_id FROM smart_rooms WHERE category_id=201").fetchone() == (11,)
        assert db.execute("SELECT owner_id FROM room_instance_intents WHERE channel_id=201").fetchone() == (12,)


def test_uncertain_delete_keeps_owner_locked_and_cannot_be_retried(tmp_path):
    path = _database(tmp_path)
    _create(path, 1, 11, 101, "Rocket League")
    attempt = room_instances.prepare_delete(str(path), 1, 101, 11)
    room_instances.mark_delete_unknown(str(path), 1, 11, 101, attempt)

    with pytest.raises(room_instances.RoomInstanceConflict, match="uncertain"):
        room_instances.prepare_delete(str(path), 1, 101, 11)
    with pytest.raises(room_instances.RoomInstanceConflict, match="not confirmed"):
        room_instances.record_deleted(str(path), 1, 11, 101, attempt)
    with pytest.raises(room_instances.RoomInstanceConflict, match="active or unresolved"):
        room_instances.reserve(
            str(path), 1, 11, "Valorant", channel_count=10,
            max_channels=475, max_active=400,
        )


def test_concurrent_attempts_for_same_owner_have_one_winner(tmp_path):
    path = _database(tmp_path)

    def attempt(game):
        try:
            return room_instances.reserve(
                str(path), 1, 11, game, channel_count=10,
                max_channels=475, max_active=400,
            )
        except room_instances.RoomInstanceConflict:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ("Valorant", "Fortnite")))
    assert sum(result is not None for result in results) == 1


def test_global_and_discord_channel_budgets_are_enforced_atomically(tmp_path):
    path = _database(tmp_path)
    with pytest.raises(room_instances.RoomInstanceConflict, match="channel budget"):
        room_instances.reserve(
            str(path), 1, 11, "Valorant", channel_count=475,
            max_channels=475, max_active=400,
        )

    attempt = room_instances.reserve(
        str(path), 1, 100, "Valorant", channel_count=10,
        max_channels=475, max_active=1,
    )
    room_instances.begin_create(str(path), 1, 100, attempt)
    room_instances.record_created(
        str(path), 1, 100, attempt, _room(1, 100, 500, "Valorant"),
    )
    with pytest.raises(room_instances.RoomInstanceConflict, match="capacity reached"):
        room_instances.reserve(
            str(path), 1, 101, "Valorant", channel_count=11,
            max_channels=475, max_active=1,
        )


def test_audit_is_bounded_and_reports_only_unresolved_rows(tmp_path):
    path = _database(tmp_path)
    _create(path, 1, 11, 101, "Rocket League")
    room_instances.reserve(
        str(path), 1, 12, "Valorant", channel_count=11,
        max_channels=475, max_active=400,
    )
    counts, unresolved, truncated = room_instances.audit(str(path), 1, limit=10)
    assert counts["recorded"] == 1
    assert counts["reserved"] == 1
    assert [row["owner_id"] for row in unresolved] == [12]
    assert not truncated


def test_schema_incomplete_fails_closed(tmp_path):
    path = tmp_path / "incomplete.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE room_instance_intents (guild_id INTEGER)")
    with pytest.raises(room_instances.RoomInstanceConflict, match="schema is incomplete"):
        room_instances.reserve(
            str(path), 1, 11, "Valorant", channel_count=10,
            max_channels=475, max_active=400,
        )


def test_identity_change_requires_exact_record_and_no_legacy_conflicts(tmp_path):
    path = _database(tmp_path)
    _create(path, 1, 11, 101, "Unknown game")
    assert room_instances.identity_change_status(str(path), 1, 11, 101) is True
    assert room_instances.identity_change_status(str(path), 1, 12, 101) is False
    assert room_instances.identity_change_status(str(path), 1, 11, 999) is False
    assert room_instances.identity_change_status(str(path), 1, 99, 999) is None
    with sqlite3.connect(path) as db:
        db.executescript(Path('migrations/phase2_room_reservations.sql').read_text())
        db.execute("INSERT INTO game_room_reservations VALUES (1,'valorant','recorded','x',101,1)")
    assert room_instances.identity_change_status(str(path), 1, 11, 101) is False
    with sqlite3.connect(path) as db:
        db.execute('DELETE FROM game_room_reservations')
        db.execute("UPDATE room_instance_intents SET state='deleting' WHERE guild_id=1 AND owner_id=11")
    assert room_instances.identity_change_status(str(path), 1, 11, 101) is False
