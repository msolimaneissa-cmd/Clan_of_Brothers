"""No network: synthetic inputs for conservative content policy."""
import unittest
from datetime import UTC, datetime

import content_validation as validation


class ContentValidationTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2030, 1, 1, tzinfo=UTC)
        self.offer = {'source': 'gamerpower', 'external_id': '123', 'title': 'A game',
                      'kind': 'game_giveaway', 'status': 'active',
                      'ends_at': '2030-01-02T00:00:00Z',
                      'source_url': 'https://www.gamerpower.com/giveaway/123',
                      'store_url': 'https://store.steampowered.com/app/123/'}

    def test_valid_synthetic_record(self):
        self.assertIsNotNone(validation.validate_offer(self.offer, now=self.now))
        self.assertEqual(validation.gamerpower_source_url(
            'https://www.gamerpower.com/free-game-example-123'),
            'https://www.gamerpower.com/free-game-example-123')

    def test_gamerpower_paths_and_store_links_reject_ambiguous_hosts_and_backslashes(self):
        for source_url in ('https://www.gamerpower.com/api/giveaways',
                           'https://www.gamerpower.com/giveaway/a\\@evil.example/',
                           'https://gamerpower.com/free-game-a\\@evil.example/'):
            self.assertIsNone(validation.gamerpower_source_url(source_url))
        for store_url in ('https://store.steampowered.com/app/123/a\\@evil.example/',
                          'https://store.steampowered.com/', 'https://store.steampowered.com/app/not-a-number/'):
            self.assertIsNone(validation.storefront_url(store_url))

    def test_expired_unknown_end_and_wrong_category_are_rejected(self):
        for patch in ({'ends_at': '2030-01-01T00:00:00Z'}, {'ends_at': None},
                      {'ends_at': '2030-01-02T00:00:00'}, {'kind': 'dlc'}, {'status': 'expired'}):
            self.assertIsNone(validation.validate_offer({**self.offer, **patch}, now=self.now))

    def test_bad_hosts_userinfo_and_schemes_are_rejected(self):
        for url in ('http://store.steampowered.com/app/123',
                    'https://store.steampowered.com.evil.example/app/123',
                    'https://x@store.steampowered.com/app/123',
                    'https://store.steampowered.com:444/app/123',
                    'https://127.0.0.1/app/123', 'https://store.steampowered.com\\@evil.example/'):
            self.assertIsNone(validation.validate_offer({**self.offer, 'store_url': url}, now=self.now))

    def test_hidden_direction_and_control_characters_rejected_before_normalization(self):
        for title in ('A\u202egame', 'A\u200bgame', 'A\ngame', 'A\tgame', 'A\x00game'):
            with self.subTest(title=title):
                self.assertIsNone(validation.validate_offer({**self.offer, 'title': title}, now=self.now))
        self.assertIsNotNone(validation.validate_offer({**self.offer, 'title': 'لعبة آمنة'}, now=self.now))
