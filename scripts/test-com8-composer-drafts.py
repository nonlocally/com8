#!/usr/bin/env python3
"""Claude composer inspection and explicit adoption, without tmux or a provider."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import com8_seat


RULE = "──────────"
HELP = "  ? for shortcuts"
DRAFT = ["❯", "   multi-line draft", HELP]


class ComposerDrafts(unittest.TestCase):
    def setUp(self):
        self.driver = com8_seat.SeatDriver()
        fields = {"#{pane_in_mode}": "0", "#{pane_pid}": "100"}
        self.driver._field = lambda seat, key: fields[key]
        self.driver._capture = Mock()
        self.driver._title_animates = Mock(return_value=False)
        self.driver._tmux = Mock(side_effect=AssertionError("unexpected tmux call"))

    def inspect(self, lines):
        self.driver._capture.return_value = lines
        return self.driver.claude_composer("%7")

    def test_empty_prompt_with_direct_or_ruled_footer(self):
        for lines in (["❯ ", HELP], ["❯", "  new task?"], ["❯", "  shift+tab to cycle"],
                      ["❯", "  ⏵⏵ bypass permissions on (shift+tab to cycle)"],
                      ["❯ prior input", "Answer", RULE, "❯ ", RULE, HELP],
                      [RULE, "❯", RULE, "  [model] | main", "  ⏵⏵ bypass permissions on"]):
            with self.subTest(lines=lines):
                self.assertEqual(self.inspect(lines), "ready")

    def test_continuations_are_not_part_of_the_footer(self):
        for lines in (DRAFT, ["❯", "", "   draft", HELP], ["❯", "  ❯", HELP],
                      ["❯", "  [Pasted Content #1]", RULE, HELP],
                      ["❯", RULE, "   unfinished", RULE, HELP],
                      [RULE, "❯", "   unfinished", RULE, "  ⏵⏵ bypass permissions on"],
                      ["❯", "  draft mentioning ? for shortcuts"],
                      ["❯", "  ? for shortcuts", "  still typing"],
                      ["❯", "  shift+tab to cycle", RULE, HELP]):
            with self.subTest(lines=lines):
                self.assertEqual(self.inspect(lines), "unknown")

    def test_draft_appears_while_checking_title(self):
        self.driver._capture.side_effect = [["❯", HELP], DRAFT]
        self.assertEqual(self.driver.claude_composer("%7"), "unknown")

    def test_explicit_adoption_never_sends_rename_into_a_draft(self):
        driver = self.driver
        driver.state = Mock(return_value="idle")
        driver.send = Mock(return_value={"ok": True})
        driver._capture.return_value = DRAFT
        record = dict(pid=101, name="old", sessionId="fixture", messagingSocketPath="/fixture.sock")
        with patch.object(com8_seat, "SeatDriver", return_value=driver), \
                patch.object(com8_seat.subprocess, "run", return_value=Mock(stdout="101 100\n")), \
                patch.object(Path, "glob", return_value=[Path("101.json")]), \
                patch.object(Path, "read_text", return_value=json.dumps(record)):
            with self.assertRaisesRegex(com8_seat.SeatError, "empty Claude composer"):
                com8_seat.adopt_pane("reader", "%7", "/fixture", timeout=0)
        driver.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
