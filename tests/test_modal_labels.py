"""Modal label serialization and synthetic submissions, without Discord access."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-modal-tests-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')
C = importlib.import_module('config')

features = bot.F


def submit_values(modal, values):
    """Exercise discord.py's nested Label submission dispatch locally."""
    payload = []
    for label, value in zip(modal.children, values, strict=True):
        payload.append({"type": 18, "component": {
            "type": 4, "custom_id": label.component.custom_id, "value": value,
        }})
    modal._refresh(None, payload, {})


class ModalLabelTests(unittest.IsolatedAsyncioTestCase):
    async def test_bot_modal_serializes_and_submits_label_component(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            modal = bot.TicketPrincessModal()
            self.assertIsInstance(modal.about, discord.ui.Label)
            self.assertEqual(modal.about.text, "عرّفي بنفسك | About you")
            self.assertIsInstance(modal.about.component, discord.ui.TextInput)
            payload = modal.to_components()
            self.assertEqual(payload[0]["type"], 18)
            self.assertEqual(payload[0]["component"]["type"], 4)
            submit_values(modal, ["اختبار"])
            interaction = SimpleNamespace()
            with patch.object(bot, "_create_ticket", new=AsyncMock()) as create:
                await modal.on_submit(interaction)
            self.assertEqual(create.await_args.kwargs["intro"], "اختبار")
            self.assertFalse([w for w in caught if issubclass(w.category, DeprecationWarning)])

    async def test_features_modal_preserves_labels_and_submits_both_values(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            modal = features.QuickWhenModal()
            self.assertEqual([item.text for item in modal.children],
                             ["اسم اللعبة | Game Name", "الساعة بتوقيت مصر | Time (Cairo)"])
            self.assertTrue(all(item["type"] == 18 for item in modal.to_components()))
            submit_values(modal, ["Game", "22:30"])
            interaction = SimpleNamespace()
            with patch.object(features, "_create_scheduled_session", new=AsyncMock()) as create:
                await modal.on_submit(interaction)
            create.assert_awaited_once_with(interaction, "Game", "22:30")
            self.assertFalse([w for w in caught if issubclass(w.category, DeprecationWarning)])

    def test_formatting_reaches_label_and_nested_placeholder_and_default(self):
        modal = bot.StreamerConnectModal(7, {"youtube": "Example User"})
        first = modal.children[0]
        text, placeholder, default = first.text, first.component.placeholder, first.component.default
        original_id = first.component.custom_id
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            bot._format_outgoing_modal(modal)
        self.assertEqual(first.text, C.bidi_fix(text))
        self.assertEqual(first.component.placeholder, C.bidi_fix(placeholder))
        self.assertEqual(first.component.default, C.bidi_fix(default))
        self.assertEqual(first.component.custom_id, original_id)
        self.assertFalse([w for w in caught if issubclass(w.category, DeprecationWarning)])

    def test_captcha_input_stays_nested_and_persistent_gate_id_is_unchanged(self):
        modal = bot.CaptchaModal(7, "challenge")
        self.assertEqual(modal.to_components()[0]["type"], 18)
        self.assertEqual(modal.code_input.component.max_length, 5)
        self.assertEqual(bot.GateView().children[0].custom_id, "gate_verify")
