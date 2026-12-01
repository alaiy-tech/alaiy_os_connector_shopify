"""A stock pull says which items it left alone and why.

An item Shopify reports as negative (oversold) or that is disabled is left out of the
pull on purpose. Left unsaid it simply never matches Shopify and nothing shows it.
The real _skipped_lines is lifted out of inventory_sync; the two places that write a
run's log are checked to use it.

    python alaiy_os_connector_shopify/shopify/tests/test_skipped_stock_report.py
"""

import ast
import pathlib
import unittest

_SOURCE = pathlib.Path(__file__).resolve().parents[1] / "inventory_sync.py"


def _tree():
    return ast.parse(_SOURCE.read_text(encoding="utf-8"))


def _load():
    body = [n for n in _tree().body
            if (isinstance(n, ast.FunctionDef) and n.name == "_skipped_lines")
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "_SKIPPED_SAMPLE" for t in n.targets))]
    ns = {}
    exec(compile(ast.Module(body=body, type_ignores=[]), "inventory_sync", "exec"), ns)
    return ns


class SkippedLinesTest(unittest.TestCase):
    def test_nothing_skipped_says_nothing(self):
        self.assertEqual(_load()["_skipped_lines"]([]), [])

    def test_the_summary_counts_each_reason_most_common_first(self):
        skipped = [("A", "negative qty from Shopify: -1.0"), ("B", "negative qty from Shopify: -5.0"),
                   ("C", "item disabled")]
        first = _load()["_skipped_lines"](skipped)[0]
        self.assertIn("3 item(s)", first)
        self.assertLess(first.index("2 negative qty from Shopify"), first.index("1 item disabled"))

    def test_each_item_is_named_with_its_reason(self):
        lines = _load()["_skipped_lines"]([("A", "negative qty from Shopify: -129.0")])
        self.assertIn("A: negative qty from Shopify: -129.0", lines)

    def test_a_long_list_is_named_only_up_to_the_sample_and_counted_after(self):
        ns = _load()
        sample = ns["_SKIPPED_SAMPLE"]
        skipped = [(f"I{i}", "negative qty from Shopify: -1.0") for i in range(sample + 7)]
        lines = ns["_skipped_lines"](skipped)
        self.assertEqual(len(lines), 1 + sample + 1)
        self.assertEqual(lines[-1], "... and 7 more.")

    def test_a_reason_with_no_text_still_groups(self):
        first = _load()["_skipped_lines"]([("A", "")])[0]
        self.assertIn("no reason given", first)


class CallSitesTest(unittest.TestCase):
    def _calls_skipped_lines(self, function_name):
        fn = next(n for n in ast.walk(_tree()) if isinstance(n, ast.FunctionDef) and n.name == function_name)
        return any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_skipped_lines" for n in ast.walk(fn))

    def test_the_scheduled_pull_reports_what_it_left_alone(self):
        self.assertTrue(self._calls_skipped_lines("scheduled_pull_linked_items"))

    def test_the_full_sweep_reports_what_it_left_alone(self):
        self.assertTrue(self._calls_skipped_lines("_finish_reconcile_log"))

    def test_the_scheduled_pull_counts_them_among_the_items_it_could_not_sync(self):
        fn = next(n for n in ast.walk(_tree()) if isinstance(n, ast.FunctionDef) and n.name == "scheduled_pull_linked_items")
        source = ast.unparse(fn)
        self.assertIn("items_failed = len(result.get('unmapped') or []) + len(skipped)", source)


if __name__ == "__main__":
    unittest.main()
