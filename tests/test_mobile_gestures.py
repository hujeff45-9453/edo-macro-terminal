"""Mobile swipe-to-collapse and touch-drag helpers. No network."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


class MobileGestureTests(unittest.TestCase):
    def test_detail_panels_share_left_swipe_dismiss(self):
        self.assertIn("function panelSwipeShouldTrack(", HTML)
        self.assertIn("function panelSwipeShouldClose(", HTML)
        self.assertIn("function beginPanelSwipe(", HTML)
        self.assertIn("PANEL_SWIPE_CHART_SEL", HTML)
        self.assertIn('"chart-modal": () => closeModal()', HTML)
        self.assertIn('"liq-panel": () => closeLiqPanel()', HTML)
        self.assertIn('"jmic-panel": () => closeJmicPanel()', HTML)
        self.assertIn('"gex-panel": () => closeGexPanel()', HTML)
        self.assertIn('"breadth-panel": () => closeBreadthPanel()', HTML)
        self.assertIn("function resetPanelSwipe(", HTML)
        self.assertIn("master-canvas-wrap", HTML)
        self.assertIn("oil-curve-canvas-wrap", HTML)
        self.assertIn("jmic-canvas-wrap", HTML)

    def test_touch_drag_keeps_card_node_and_survives_pointercancel(self):
        self.assertIn("card.setPointerCapture(e.pointerId)", HTML)
        self.assertIn("document.body.appendChild(card)", HTML)
        self.assertNotIn("card.remove();", HTML)
        self.assertIn("state.pointerCancelled = true", HTML)
        self.assertIn('document.addEventListener("touchmove", onCardTouchMove, { capture: true, passive: false })', HTML)
        self.assertIn("let cardLayoutEditing = false", HTML)
        self.assertIn("function enterCardLayoutEdit(", HTML)
        self.assertIn("layoutEditHint", HTML)

    def test_swipe_helpers_prefer_horizontal_left_and_ignore_short_or_vertical(self):
        match = re.search(
            r"const PANEL_SWIPE_START_PX = [\s\S]*?function panelSwipeShouldClose\([\s\S]*?\n\}",
            HTML,
        )
        self.assertIsNotNone(match, "swipe helper block missing from index.html")
        script = f"""
{match.group(0)}
const out = {{
  wait: panelSwipeShouldTrack(4, 3),
  vertical: panelSwipeShouldTrack(-8, 30),
  right: panelSwipeShouldTrack(40, 4),
  left: panelSwipeShouldTrack(-40, 6),
  short: panelSwipeShouldClose(-30, 4, 400, 390),
  far: panelSwipeShouldClose(-120, 10, 280, 390),
  flick: panelSwipeShouldClose(-50, 4, 60, 390),
  down: panelSwipeShouldClose(-90, 140, 200, 390)
}};
process.stdout.write(JSON.stringify(out));
"""
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write(script)
            path = fh.name
        try:
            proc = subprocess.run(["node", path], check=True, capture_output=True, text=True)
        finally:
            Path(path).unlink(missing_ok=True)
        got = json.loads(proc.stdout)
        self.assertEqual(got["wait"], "wait")
        self.assertEqual(got["vertical"], "vertical")
        self.assertEqual(got["right"], "right")
        self.assertEqual(got["left"], "left")
        self.assertFalse(got["short"])
        self.assertTrue(got["far"])
        self.assertTrue(got["flick"])
        self.assertFalse(got["down"])


if __name__ == "__main__":
    unittest.main()
