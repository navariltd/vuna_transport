"""Recompute legacy cases from actual receipts; preserve all recorded history."""

import frappe


def execute():
	from vuna_transport.services.execution.return_service import recalculate_return_request

	if not frappe.db.table_exists("Return Receipt Outcome"):
		return
	parents = frappe.get_all(
		"Return Receipt Outcome",
		filters={"parenttype": "Return Request", "parentfield": "receipt_outcomes"},
		pluck="parent",
		distinct=True,
	)
	for name in sorted({name for name in parents if name}):
		if frappe.db.exists("Return Request", name):
			recalculate_return_request(name)
