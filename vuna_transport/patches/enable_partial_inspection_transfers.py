"""Install lineage before evaluating existing inspections; preserve original vouchers."""

import frappe


def execute():
	from vuna_transport.install import ensure_inspection_transfer_fields
	from vuna_transport.services.execution.inspection_transfer_service import refresh_progress

	ensure_inspection_transfer_fields()
	frappe.reload_doc("vuna_transport", "doctype", "return_inspection_result")
	for name in frappe.get_all("Return Inspection", filters={"docstatus": 1}, pluck="name"):
		refresh_progress(frappe.get_doc("Return Inspection", name))
