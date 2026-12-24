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

    def _overlay_history_script(self, body):
        match = re.search(
            r"// BEGIN overlay history\n[\s\S]*?// END overlay history",
            HTML,
        )
        self.assertIsNotNone(match, "overlay history block missing from index.html")
        return f"""
let modalOpen = false;
let liqPanelOpen = false;
let gexPanelOpen = false;
let breadthPanelOpen = false;
let jmicPanelOpen = false;
const pushes = [];
const backs = [];
const history = {{
  pushState(state) {{ pushes.push(state); }},
  back() {{
    backs.push(true);
    onOverlayPopState();
  }}
}};
function openStub(flagSetter, alreadyOpen) {{
  flagSetter(true);
  pushOverlayHistoryIfNeeded(alreadyOpen);
}}
function closeStub(isOpen, flagSetter) {{
  const wasOpen = isOpen();
  flagSetter(false);
  if (wasOpen) unwindOverlayHistoryIfNeeded();
}}
function openLiqPanel() {{
  const alreadyOpen = liqPanelOpen;
  openStub(v => {{ liqPanelOpen = v; }}, alreadyOpen);
}}
function closeLiqPanel() {{
  closeStub(() => liqPanelOpen, v => {{ liqPanelOpen = v; }});
}}
function openModal() {{
  const alreadyOpen = modalOpen;
  openStub(v => {{ modalOpen = v; }}, alreadyOpen);
}}
function closeModal() {{
  closeStub(() => modalOpen, v => {{ modalOpen = v; }});
}}
function openGexPanel() {{
  const alreadyOpen = gexPanelOpen;
  openStub(v => {{ gexPanelOpen = v; }}, alreadyOpen);
}}
function closeGexPanel() {{
  closeStub(() => gexPanelOpen, v => {{ gexPanelOpen = v; }});
}}
function openBreadthPanel() {{
  const alreadyOpen = breadthPanelOpen;
  openStub(v => {{ breadthPanelOpen = v; }}, alreadyOpen);
}}
function closeBreadthPanel() {{
  closeStub(() => breadthPanelOpen, v => {{ breadthPanelOpen = v; }});
}}
function openJmicPanel() {{
  const alreadyOpen = jmicPanelOpen;
  openStub(v => {{ jmicPanelOpen = v; }}, alreadyOpen);
}}
function closeJmicPanel() {{
  closeStub(() => jmicPanelOpen, v => {{ jmicPanelOpen = v; }});
}}
{match.group(0)}
{body}
"""

    def _run_overlay_history(self, body):
        script = self._overlay_history_script(body)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write(script)
            path = fh.name
        try:
            proc = subprocess.run(["node", path], check=True, capture_output=True, text=True)
        finally:
            Path(path).unlink(missing_ok=True)
        return json.loads(proc.stdout)

    def test_overlay_history_wiring_covers_all_expanded_windows(self):
        self.assertIn('window.addEventListener("popstate", onOverlayPopState)', HTML)
        self.assertIn("history.pushState({ edoOverlay: true, depth: overlayHistoryDepth }", HTML)
        for opener, closer in (
            ("openModal", "closeModal"),
            ("openLiqPanel", "closeLiqPanel"),
            ("openGexPanel", "closeGexPanel"),
            ("openBreadthPanel", "closeBreadthPanel"),
            ("openJmicPanel", "closeJmicPanel"),
        ):
            self.assertRegex(HTML, rf"function {opener}\(\) \{{[\s\S]*?pushOverlayHistoryIfNeeded\(alreadyOpen\);")
            self.assertRegex(HTML, rf"function {closer}\(\) \{{[\s\S]*?if \(wasOpen\) unwindOverlayHistoryIfNeeded\(\);")

    def test_opening_overlay_pushes_history_and_popstate_closes_topmost(self):
        got = self._run_overlay_history("""
openModal();
const afterOpen = {
  pushes: pushes.length,
  state: pushes[0],
  modalOpen,
  depth: overlayHistoryDepth
};
const backsBefore = backs.length;
onOverlayPopState();
process.stdout.write(JSON.stringify({
  afterOpen,
  backsDuringPop: backs.length - backsBefore,
  modalOpen,
  depth: overlayHistoryDepth
}));
""")
        self.assertEqual(got["afterOpen"]["pushes"], 1)
        self.assertEqual(got["afterOpen"]["state"], {"edoOverlay": True, "depth": 1})
        self.assertTrue(got["afterOpen"]["modalOpen"])
        self.assertEqual(got["afterOpen"]["depth"], 1)
        self.assertEqual(got["backsDuringPop"], 0)
        self.assertFalse(got["modalOpen"])
        self.assertEqual(got["depth"], 0)

    def test_stacked_liq_and_chart_modal_popstate_closes_one_layer_at_a_time(self):
        got = self._run_overlay_history("""
openLiqPanel();
openModal();
const afterOpen = { pushes: pushes.length, liqPanelOpen, modalOpen, depth: overlayHistoryDepth };
onOverlayPopState();
const afterFirst = { liqPanelOpen, modalOpen, depth: overlayHistoryDepth, backs: backs.length };
onOverlayPopState();
process.stdout.write(JSON.stringify({
  afterOpen,
  afterFirst,
  afterSecond: { liqPanelOpen, modalOpen, depth: overlayHistoryDepth, backs: backs.length }
}));
""")
        self.assertEqual(got["afterOpen"]["pushes"], 2)
        self.assertTrue(got["afterOpen"]["liqPanelOpen"])
        self.assertTrue(got["afterOpen"]["modalOpen"])
        self.assertEqual(got["afterOpen"]["depth"], 2)
        self.assertTrue(got["afterFirst"]["liqPanelOpen"])
        self.assertFalse(got["afterFirst"]["modalOpen"])
        self.assertEqual(got["afterFirst"]["depth"], 1)
        self.assertEqual(got["afterFirst"]["backs"], 0)
        self.assertFalse(got["afterSecond"]["liqPanelOpen"])
        self.assertFalse(got["afterSecond"]["modalOpen"])
        self.assertEqual(got["afterSecond"]["depth"], 0)
        self.assertEqual(got["afterSecond"]["backs"], 0)

    def test_programmatic_close_unwinds_one_history_entry_without_double_close(self):
        got = self._run_overlay_history("""
openLiqPanel();
openModal();
closeModal();
process.stdout.write(JSON.stringify({
  backs: backs.length,
  liqPanelOpen,
  modalOpen,
  depth: overlayHistoryDepth,
  ignore: overlayIgnorePopstate
}));
""")
        self.assertEqual(got["backs"], 1)
        self.assertTrue(got["liqPanelOpen"])
        self.assertFalse(got["modalOpen"])
        self.assertEqual(got["depth"], 1)
        self.assertEqual(got["ignore"], 0)

    def test_duplicate_open_does_not_push_duplicate_history_entries(self):
        got = self._run_overlay_history("""
openModal();
openModal();
openLiqPanel();
openLiqPanel();
process.stdout.write(JSON.stringify({
  pushes: pushes.length,
  depth: overlayHistoryDepth,
  modalOpen,
  liqPanelOpen
}));
""")
        self.assertEqual(got["pushes"], 2)
        self.assertEqual(got["depth"], 2)
        self.assertTrue(got["modalOpen"])
        self.assertTrue(got["liqPanelOpen"])

    def test_popstate_without_open_overlay_does_not_trap_back(self):
        got = self._run_overlay_history("""
onOverlayPopState();
process.stdout.write(JSON.stringify({
  pushes: pushes.length,
  backs: backs.length,
  depth: overlayHistoryDepth
}));
""")
        self.assertEqual(got["pushes"], 0)
        self.assertEqual(got["backs"], 0)
        self.assertEqual(got["depth"], 0)

    def test_chart_modal_close_button_uses_collapse_label(self):
        self.assertIn(
            '<button class="close-btn" onclick="closeModal()" data-i18n="liqClose" data-i18n-title="close" title="關閉 (ESC)">收合</button>',
            HTML,
        )
        self.assertNotIn(">✕</button>", HTML)
        self.assertNotIn(">✖</button>", HTML)
        self.assertNotIn(">✗</button>", HTML)
        close_btn = re.search(r"\.close-btn \{[\s\S]*?\}", HTML)
        self.assertIsNotNone(close_btn, ".close-btn CSS block missing")
        self.assertNotIn("width: 34px", close_btn.group(0))
        self.assertNotIn("height: 34px", close_btn.group(0))
        self.assertIn("width: auto", close_btn.group(0))
        self.assertIn("min-width: 0", close_btn.group(0))
        self.assertIn("height: auto", close_btn.group(0))
        self.assertIn("padding: 6px 10px", close_btn.group(0))
        self.assertIn("font-size: 12px", close_btn.group(0))
        self.assertIn("white-space: nowrap", close_btn.group(0))


if __name__ == "__main__":
    unittest.main()
