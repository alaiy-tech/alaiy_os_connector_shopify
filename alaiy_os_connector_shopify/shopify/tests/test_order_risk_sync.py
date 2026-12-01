"""Shopify's fraud verdict reaches the Sales Order.

The order is created by the orders/create webhook, whose payload has no risk block,
and the pull that does carry it skips an order that already exists, so an order made
by webhook never had a verdict stored and the fraud hold never saw a risky one. The
poll that already runs every few minutes now writes it. The real functions are lifted
out of order/utils.py and order/delivery_status.py and run against stand-ins.

    python alaiy_os_connector_shopify/shopify/tests/test_order_risk_sync.py
"""

import ast
import pathlib
import sys
import types
import unittest

_ORDER = pathlib.Path(__file__).resolve().parents[1] / "order"


def _tree(name):
    return ast.parse((_ORDER / name).read_text(encoding="utf-8"))


def _pick(tree, functions=(), assigns=()):
    return [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in functions)
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") in assigns for t in n.targets))]


def _load_utils():
    ns = {}
    body = _pick(_tree("utils.py"), ("_risk_from_node", "_format_risk_detail"), ("_RISK_ORDER",))
    exec(compile(ast.Module(body=body, type_ignores=[]), "utils", "exec"), ns)
    return ns


def _assessment(level, provider="Shopify", facts=()):
    return {"riskLevel": level, "provider": {"title": provider}, "facts": list(facts)}


class RiskFromNodeTest(unittest.TestCase):
    def setUp(self):
        self.risk = _load_utils()["_risk_from_node"]

    def test_the_worst_assessment_sets_the_level(self):
        out = self.risk({"recommendation": "ACCEPT",
                         "assessments": [_assessment("LOW"), _assessment("HIGH", "Filter"), _assessment("MEDIUM")]})
        self.assertEqual((out["risk_level"], out["risk_recommendation"]), ("HIGH", "ACCEPT"))
        self.assertEqual(len(out["risk_assessments"]), 3)

    def test_pending_ranks_below_every_real_verdict(self):
        self.assertEqual(self.risk({"assessments": [_assessment("PENDING"), _assessment("LOW")]})["risk_level"], "LOW")
        self.assertEqual(self.risk({"assessments": [_assessment("PENDING")]})["risk_level"], "PENDING")

    def test_an_order_shopify_has_not_assessed_gives_blanks(self):
        for risk in (None, {}, {"assessments": []}):
            out = self.risk(risk)
            self.assertEqual((out["risk_level"], out["risk_recommendation"], out["risk_assessments"]), ("", "", []))

    def test_levels_and_recommendation_are_upper_cased(self):
        out = self.risk({"recommendation": "investigate", "assessments": [_assessment("medium")]})
        self.assertEqual((out["risk_level"], out["risk_recommendation"]), ("MEDIUM", "INVESTIGATE"))

    def test_a_provider_with_no_title_is_kept_blank(self):
        out = self.risk({"assessments": [{"riskLevel": "LOW", "provider": None}]})
        self.assertEqual(out["risk_assessments"][0]["provider"], "")


class _Frappe:
    def __init__(self, current=None, has_column=True):
        self.current, self.writes, self.commits = current or {}, [], 0
        self.db = types.SimpleNamespace(
            has_column=lambda doctype, column: has_column,
            get_value=lambda doctype, name, fields, as_dict=False: self.current.get(name),
            set_value=lambda doctype, name, values, update_modified=True: self.writes.append((name, values, update_modified)),
            commit=self._commit)

    def _commit(self):
        self.commits += 1


def _load_sync(frappe):
    utils = _load_utils()
    module = types.ModuleType("alaiy_os_connector_shopify.shopify.order.utils")
    module._risk_from_node, module._format_risk_detail = utils["_risk_from_node"], utils["_format_risk_detail"]
    sys.modules.setdefault("alaiy_os_connector_shopify", types.ModuleType("alaiy_os_connector_shopify"))
    sys.modules.setdefault("alaiy_os_connector_shopify.shopify", types.ModuleType("alaiy_os_connector_shopify.shopify"))
    sys.modules.setdefault("alaiy_os_connector_shopify.shopify.order", types.ModuleType("alaiy_os_connector_shopify.shopify.order"))
    sys.modules["alaiy_os_connector_shopify.shopify.order.utils"] = module
    ns = {"frappe": frappe}
    exec(compile(ast.Module(body=_pick(_tree("delivery_status.py"), ("_sync_risk",)), type_ignores=[]), "ds", "exec"), ns)
    return ns["_sync_risk"]


def _node(risk, legacy="1001"):
    node = {"legacyResourceId": legacy}
    if risk is not ...:
        node["risk"] = risk
    return node


class SyncRiskTest(unittest.TestCase):
    BY_ID = {"1001": "SO-1"}

    def _run(self, node, current=None, has_column=True):
        frappe = _Frappe({"SO-1": current} if current is not None else {}, has_column)
        summary = {}
        _load_sync(frappe)(node, self.BY_ID, summary)
        return frappe, summary

    def test_a_webhook_created_order_gets_its_verdict(self):
        frappe, summary = self._run(
            _node({"recommendation": "ACCEPT", "assessments": [_assessment("LOW")]}),
            current={"sh_risk_level": "", "sh_risk_recommendation": ""})
        name, values, update_modified = frappe.writes[0]
        self.assertEqual((name, values["sh_risk_level"], values["sh_risk_recommendation"]), ("SO-1", "LOW", "ACCEPT"))
        self.assertIn("LOW -- Shopify", values["sh_risk_detail"])
        self.assertFalse(update_modified)
        self.assertEqual((frappe.commits, summary["risk_updated"]), (1, 1))

    def test_a_verdict_that_has_not_changed_writes_nothing(self):
        frappe, summary = self._run(
            _node({"recommendation": "ACCEPT", "assessments": [_assessment("LOW")]}),
            current={"sh_risk_level": "LOW", "sh_risk_recommendation": "ACCEPT"})
        self.assertEqual((frappe.writes, summary), ([], {}))

    def test_a_pending_verdict_is_replaced_by_the_real_one(self):
        frappe, _ = self._run(
            _node({"recommendation": "INVESTIGATE", "assessments": [_assessment("HIGH")]}),
            current={"sh_risk_level": "PENDING", "sh_risk_recommendation": ""})
        self.assertEqual(frappe.writes[0][1]["sh_risk_level"], "HIGH")

    def test_an_order_that_turns_risky_after_it_looked_safe_is_updated(self):
        frappe, _ = self._run(
            _node({"recommendation": "CANCEL", "assessments": [_assessment("HIGH")]}),
            current={"sh_risk_level": "LOW", "sh_risk_recommendation": "ACCEPT"})
        self.assertEqual(frappe.writes[0][1]["sh_risk_recommendation"], "CANCEL")

    def test_an_order_shopify_has_not_assessed_is_left_alone(self):
        for risk in (None, {}, {"assessments": []}):
            frappe, summary = self._run(_node(risk), current={"sh_risk_level": "", "sh_risk_recommendation": ""})
            self.assertEqual((frappe.writes, summary), ([], {}))

    def test_a_verdict_already_stored_is_never_erased_by_an_empty_answer(self):
        for risk in (None, {}, {"assessments": []}):
            frappe, _ = self._run(_node(risk), current={"sh_risk_level": "HIGH", "sh_risk_recommendation": "CANCEL"})
            self.assertEqual(frappe.writes, [])

    def test_a_poll_whose_query_did_not_ask_for_risk_writes_nothing(self):
        frappe, _ = self._run(_node(...), current={"sh_risk_level": "", "sh_risk_recommendation": ""})
        self.assertEqual(frappe.writes, [])

    def test_a_node_for_no_known_order_writes_nothing(self):
        frappe, _ = self._run(_node({"recommendation": "ACCEPT", "assessments": [_assessment("LOW")]}, legacy="9"))
        self.assertEqual(frappe.writes, [])

    def test_a_site_without_the_risk_fields_writes_nothing(self):
        frappe, _ = self._run(_node({"recommendation": "ACCEPT", "assessments": [_assessment("LOW")]}),
                              current={}, has_column=False)
        self.assertEqual(frappe.writes, [])


class WiringTest(unittest.TestCase):
    def _function(self, name, source):
        return next(n for n in ast.walk(_tree(source)) if isinstance(n, ast.FunctionDef) and n.name == name)

    def _calls(self, fn, called):
        return any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == called for n in ast.walk(fn))

    def test_the_status_poll_records_the_verdict(self):
        self.assertTrue(self._calls(self._function("_sync_order_status_for", "delivery_status.py"), "_sync_risk"))

    def test_the_poll_asks_shopify_for_the_risk_block(self):
        source = (_ORDER / "delivery_status.py").read_text(encoding="utf-8")
        query = source.split('_ORDER_STATUS_QUERY = """', 1)[1].split('"""', 1)[0]
        self.assertIn("risk {", query)
        self.assertIn("riskLevel", query)

    def test_the_pull_shape_still_carries_the_three_risk_values(self):
        fn = self._function("_order_node_to_rest_shape", "utils.py")
        self.assertTrue(self._calls(fn, "_risk_from_node"))
        returned = " ".join(ast.unparse(n) for n in ast.walk(fn) if isinstance(n, ast.Return))
        for key in ("'risk_level'", "'risk_recommendation'", "'risk_assessments'"):
            self.assertIn(key, returned)


if __name__ == "__main__":
    unittest.main()
