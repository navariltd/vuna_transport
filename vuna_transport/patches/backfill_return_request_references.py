"""Introduce return provenance without replaying returns or changing submitted records."""

import frappe

from vuna_transport.services.execution.return_reference_service import persist_legacy_reference_metadata


def execute():
	result = {"requests": 0, "changed": 0, "warnings": []}
	if not frappe.db.table_exists("Return Request"):
		return result
	start = 0
	while True:
		names = frappe.get_all("Return Request", pluck="name", order_by="name", start=start, limit=500)
		if not names:
			break
		for name in names:
			request = frappe.get_doc("Return Request", name)
			changes = persist_legacy_reference_metadata(request)
			result["requests"] += 1
			result["changed"] += changes["changed"]
			if changes["warnings"]:
				result["warnings"].append({"return_request": name, "messages": changes["warnings"]})
		start += len(names)
	if result["warnings"]:
		frappe.log_error(
			title=frappe._("Return Request source metadata requires review"),
			message=frappe.as_json(result["warnings"]),
		)
	return result
