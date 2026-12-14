"""
tests/test_games_page.py
=========================
Structural regression checks for templates/games.html: every Play button must
map to a registered game, the game frame must live inside the modal, the
data-onclick delegate must exist (inline handlers are blocked by CSP), and the
duel script must not re-run on navigation.
"""

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "templates", "games.html")


def _read_template():
    with open(TEMPLATE, encoding="utf-8", errors="replace") as fh:
        return fh.read()


class TestGamesPageStructure(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.html = _read_template()

    def test_every_play_button_maps_to_registered_game(self):
        play_ids = set(re.findall(
            r'data-onclick="playGame"\s+data-onclick-arg="([A-Za-z0-9]+)"', self.html))
        self.assertTrue(play_ids)
        registry = self.html[self.html.index("var GAMES={"):self.html.index("/* active game cleanup helper */")]
        for game_id in play_ids:
            pattern = rf"(?:'{re.escape(game_id)}'|\b{re.escape(game_id)})\s*:\s*\{{\s*title"
            self.assertRegex(registry, pattern, f"Play button '{game_id}' has no GAMES entry")

    def test_game_frame_is_inside_modal(self):
        modal_start = self.html.rfind("<div", 0, self.html.index('id="game-modal"'))
        modal_end = self.html.index('<script nonce', modal_start)
        modal = self.html[modal_start:modal_end]
        self.assertIn('id="game-frame"', modal)
        self.assertIn('id="game-title"', modal)
        self.assertIn('class="gmodal-close"', modal)
        self.assertEqual(modal.count("<div"), modal.count("</div>"))

    def test_data_onclick_delegate_present(self):
        self.assertIn("e.target.closest('[data-onclick]')", self.html)
        self.assertIn("window[el.getAttribute('data-onclick')]", self.html)

    def test_only_duel_script_is_marked_for_reexecution(self):
        self.assertEqual(self.html.count('data-vf-exec="true"'), 1)
        self.assertIn('<script nonce="{{ g.csp_nonce }}" data-vf-exec="true">', self.html)
        self.assertIn('<script nonce="{{ g.csp_nonce }}">\n/* ', self.html)

    def test_duel_script_guards_repeated_timers(self):
        self.assertIn("window._duelPollTimer", self.html)
        self.assertIn("window._duelVisHandler", self.html)


if __name__ == "__main__":
    unittest.main()
