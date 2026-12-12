"""Refresh derived statuses only; never create, submit or cancel return documents."""

import frappe


def execute():
	from vuna_transport.services.execution.return_service import get_return_request_state

	if not frappe.db.table_exists("Return Request"):
		return
	start = 0
	while names := frappe.get_all(
		"Return Request", filters={"docstatus": 1}, pluck="name", order_by="name", start=start, limit=200
	):
		for name in names:
			request = frappe.get_doc("Return Request", name)
			status = get_return_request_state(request)["status"]
			if status != request.status:
				frappe.db.set_value("Return Request", name, "status", status, update_modified=False)
		start += len(names)
