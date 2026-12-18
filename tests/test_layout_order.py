"""Card layout order reconciliation checks. No network."""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


def reconcile_card_order(default_ids, saved_ids):
    defaults = [x for x in (default_ids or []) if x]
    saved = [x for x in (saved_ids or []) if x]
    default_set = set(defaults)
    result = []
    seen = set()
    for card_id in saved:
        if card_id in default_set and card_id not in seen:
            result.append(card_id)
            seen.add(card_id)
    for card_id in defaults:
        if card_id not in seen:
            result.append(card_id)
            seen.add(card_id)
    return result


def apply_visible_reorder(global_ids, visible_ordered_ids):
    global_list = [x for x in (global_ids or []) if x]
    visible = [x for x in (visible_ordered_ids or []) if x]
    vis = set(visible)
    i = 0
    out = []
    for card_id in global_list:
        if card_id in vis:
            out.append(visible[i])
            i += 1
        else:
            out.append(card_id)
    return out


class LayoutOrderTests(unittest.TestCase):
    def test_reconcile_keeps_saved_and_appends_new(self):
        defaults = ["a", "b", "c", "d"]
        saved = ["c", "a", "gone"]
        self.assertEqual(reconcile_card_order(defaults, saved), ["c", "a", "b", "d"])

    def test_reconcile_empty_saved_returns_defaults(self):
        defaults = ["x", "y"]
        self.assertEqual(reconcile_card_order(defaults, None), ["x", "y"])
        self.assertEqual(reconcile_card_order(defaults, []), ["x", "y"])

    def test_visible_reorder_preserves_hidden_slots(self):
        global_ids = ["a", "b", "c", "d", "e"]
        visible = ["d", "b"]
        self.assertEqual(apply_visible_reorder(global_ids, visible), ["a", "d", "c", "b", "e"])

    def test_js_helpers_match_python(self):
        match = re.search(
            r"function reconcileCardOrder\([\s\S]*?\n\}\n\nfunction applyVisibleReorder\([\s\S]*?\n\}",
            HTML,
        )
        self.assertIsNotNone(match, "reconcile/apply helpers missing from index.html")
        cases = [
            {"defaults": ["a", "b", "c", "d"], "saved": ["c", "a", "gone"]},
            {"defaults": ["x", "y"], "saved": []},
            {"defaults": ["a", "b", "c", "d", "e"], "visible": ["d", "b"]},
        ]
        script = f"""
{match.group(0)}
const cases = {json.dumps(cases)};
const out = [];
out.push(reconcileCardOrder(cases[0].defaults, cases[0].saved));
out.push(reconcileCardOrder(cases[1].defaults, cases[1].saved));
out.push(applyVisibleReorder(cases[2].defaults, cases[2].visible));
process.stdout.write(JSON.stringify(out));
"""
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write(script)
            path = fh.name
        try:
            proc = subprocess.run(
                ["node", path],
                check=True,
                capture_output=True,
                text=True,
            )
        finally:
            Path(path).unlink(missing_ok=True)
        got = json.loads(proc.stdout)
        self.assertEqual(got[0], reconcile_card_order(cases[0]["defaults"], cases[0]["saved"]))
        self.assertEqual(got[1], reconcile_card_order(cases[1]["defaults"], cases[1]["saved"]))
        self.assertEqual(got[2], apply_visible_reorder(cases[2]["defaults"], cases[2]["visible"]))

    def test_inline_script_syntax(self):
        scripts = re.findall(r"<script>([\s\S]*?)</script>", HTML)
        self.assertGreaterEqual(len(scripts), 1)
        main = max(scripts, key=len)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write(main)
            path = fh.name
        try:
            proc = subprocess.run(
                ["node", "--check", path],
                capture_output=True,
                text=True,
            )
        finally:
            Path(path).unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
