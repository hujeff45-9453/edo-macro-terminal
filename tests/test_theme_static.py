"""Static theme shell checks. No network."""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
BUILD = (ROOT / "build_static.py").read_text(encoding="utf-8")


class ThemeStaticTests(unittest.TestCase):
    def test_service_worker_cache_is_v13(self):
        self.assertIn("const CACHE_NAME = 'edo-macro-v13';", BUILD)
        self.assertNotIn("edo-macro-v12", BUILD)
        self.assertNotIn("edo-macro-v11", BUILD)
        self.assertNotIn("edo-macro-v10", BUILD)
        self.assertNotIn("edo-macro-v9", BUILD)
        self.assertNotIn("edo-macro-v8", BUILD)
        self.assertNotIn("edo-macro-v7", BUILD)

    def test_oil_forward_curve_detail_panel(self):
        self.assertIn('id="oil-curve-panel"', HTML)
        self.assertIn("function renderOilCurvePanel()", HTML)
        self.assertIn("function drawOilCurveChart(", HTML)
        self.assertIn("forward_curve", HTML)
        self.assertIn("近半年期貨曲線", HTML)
        self.assertIn("6-month futures curve", HTML)
        self.assertIn("逆價差", HTML)
        self.assertIn("正價差", HTML)
        self.assertIn("Backwardation", HTML)
        self.assertIn("Contango", HTML)
        self.assertIn('[data-theme="sumi"] .oil-curve-panel', HTML)
        self.assertIn('[data-theme="sumi"] .oil-curve-canvas-wrap', HTML)

    def test_card_layout_reorder_persistence(self):
        self.assertIn('LAYOUT_STORAGE_KEY = "edo-macro-card-order"', HTML)
        self.assertIn("function reconcileCardOrder(", HTML)
        self.assertIn("function applyVisibleReorder(", HTML)
        self.assertIn("function resetCardLayout()", HTML)
        self.assertIn("CARD_HOLD_MS = 2000", HTML)
        self.assertIn("CARD_HOLD_MOVE_PX = 8", HTML)
        self.assertIn('data-card-id', HTML)
        self.assertIn('id="btn-reset-layout"', HTML)
        self.assertIn("重置排版", HTML)
        self.assertIn("Reset Layout", HTML)
        self.assertIn("suppressCardClickUntil", HTML)
        self.assertIn("card-drop-slot", HTML)
        self.assertIn("card-drag-ghost", HTML)
        self.assertIn("card-hold-progress", HTML)
        self.assertIn("is-layout-editing", HTML)
        self.assertIn("pointerCancelled", HTML)
        self.assertIn("touch-action: none", HTML)

    def test_gex_and_breadth_compact_panels(self):
        self.assertIn("function buildGexSummaryCard(", HTML)
        self.assertIn("function buildBreadthSummaryCard(", HTML)
        self.assertIn('id="gex-panel"', HTML)
        self.assertIn('id="breadth-panel"', HTML)
        self.assertIn("function openGexPanel()", HTML)
        self.assertIn("function openBreadthPanel()", HTML)
        self.assertIn('[data-theme="sumi"] .gex-panel-shell', HTML)
        self.assertIn('[data-theme="sumi"] .breadth-panel-shell', HTML)
        self.assertIn("dealer_gex", HTML)
        self.assertIn("spx_breadth_50", HTML)
        self.assertIn("drawGexCurveChart", HTML)
        self.assertIn("drawBreadthChart", HTML)

    def test_jmic_compact_default_and_detail_panel(self):
        # Default JMIC card uses the uniform 196px grid cell (not full-width grid-column: 1 / -1)
        self.assertIn("grid-auto-rows: 196px;", HTML)
        self.assertNotIn("grid-column: 1 / -1;", HTML)
        self.assertIn("function buildJmicSummaryCard(", HTML)
        self.assertIn("metric-card jmic-summary", HTML)
        self.assertIn("card.onclick = () => openJmicPanel();", HTML)
        # Detail modal panel with 1-year step charts, mobile overflow guards, and Sumi theme
        self.assertIn('id="jmic-panel"', HTML)
        self.assertIn("function openJmicPanel()", HTML)
        self.assertIn("function closeJmicPanel()", HTML)
        self.assertIn("function renderJmicPanel()", HTML)
        self.assertIn("function drawJmicStepChart(", HTML)
        self.assertIn("overflow-x: hidden;", HTML)
        self.assertIn("轉折訊號：降至 Substantial", HTML)
        self.assertIn("UKMTO/JMIC", HTML)
        self.assertIn('[data-theme="sumi"] .jmic-panel-shell', HTML)
        self.assertIn('[data-theme="sumi"] .jmic-pinned-box', HTML)

    def test_uso_removed_and_refresh_resilience_present(self):
        self.assertNotIn("United States Oil Fund", HTML)
        self.assertNotIn('session === "uso"', HTML)
        self.assertNotIn("api.allorigins.win", HTML)
        self.assertIn("Promise.any(", HTML)
        self.assertIn("corsproxy.net", HTML)
        self.assertIn("sessionStorage", HTML)
        self.assertIn('id="stale-banner"', HTML)
        self.assertIn('[data-theme="sumi"] .stale-banner', HTML)

    def test_theme_persists_and_paints_before_css(self):
        head, style_tag, rest = HTML.partition("<style>")
        self.assertEqual(style_tag, "<style>")
        self.assertIn('localStorage.getItem("edo-macro-theme")', head)
        self.assertIn('setAttribute("data-theme", theme)', head)
        self.assertIn(":root", rest)
        self.assertNotIn("<style>", head)

    def test_default_palette_unchanged(self):
        self.assertIn("--bg-obsidian: #030308;", HTML)
        self.assertIn("--neon-pink: #ff2a85;", HTML)
        self.assertIn("border: 1.5px solid #FF2E97;", HTML)
        self.assertIn('content="#030308"', HTML)

    def test_sumi_theme_tokens_and_copy(self):
        self.assertIn('[data-theme="sumi"]', HTML)
        self.assertIn("#FAFAF7", HTML)
        self.assertIn("#0ABAB5", HTML)
        self.assertIn("佈景：", HTML)
        self.assertIn("織田", HTML)
        self.assertIn("水墨", HTML)
        self.assertIn('id="sumi-backdrop"', HTML)
        self.assertIn('id="btn-theme"', HTML)
        self.assertIn("function toggleTheme()", HTML)
        self.assertIn("function chartInk(", HTML)

    def test_builder_copies_extra_static_assets(self):
        self.assertIn("def _copy_static_extras()", BUILD)
        self.assertIn("_copy_static_extras()", BUILD)


if __name__ == "__main__":
    unittest.main()
