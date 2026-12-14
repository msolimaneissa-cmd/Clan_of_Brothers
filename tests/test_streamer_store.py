"""Read-only streamer queries against an isolated synthetic database."""
import sqlite3

from db import streamers


def test_lookup_scoping_and_legacy_channel_fallback(tmp_path):
    with sqlite3.connect(tmp_path / 'synthetic.sqlite') as conn:
        conn.executescript('''
            CREATE TABLE streamers (guild_id INTEGER, user_id INTEGER, ch_live INTEGER,
                ch_yt INTEGER, ch_fans INTEGER, platforms TEXT, category_id INTEGER,
                followers_role_id INTEGER, theme_key TEXT);
            CREATE TABLE streamer_channels (guild_id INTEGER, user_id INTEGER,
                channel_id INTEGER, active INTEGER);
            INSERT INTO streamers VALUES (1, 2, 10, 11, 12, '{}', 13, 14, 'platform');
            INSERT INTO streamers VALUES (2, 3, 10, NULL, NULL, '{}', NULL, NULL, NULL);
            INSERT INTO streamer_channels VALUES (1, 4, 10, 1), (1, 4, 11, 0);
        ''')
        assert streamers.is_registered(conn, 1, 2)
        assert not streamers.is_registered(conn, 2, 2)
        assert streamers.channel_owner(conn, 1, 10) == 4
        assert streamers.channel_owner(conn, 1, 11) == 2
        assert streamers.channel_owner(conn, 2, 10) == 3
        assert streamers.channel_owner(conn, 1, 99) is None
        assert streamers.dashboard_record(conn, 1, 2) == ('{}', 13, 14, 'platform')
        assert streamers.dashboard_record(conn, 2, 2) is None
