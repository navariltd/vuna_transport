"""Preserve free-text reasons before model sync narrows the field to a Link."""

import frappe
from frappe.database.schema import add_column


def _legacy_values(reason, notes, valid_reasons):
	if not reason or reason in valid_reasons:
		return None
	return {
		"return_reason": None,
		"return_reason_notes": notes
		if notes == reason
		else "\n".join(value for value in (notes, reason) if value),
	}


def execute():
	if not frappe.db.table_exists("Return Request Item") or not frappe.db.has_column(
		"Return Request Item", "return_reason"
	):
		return
	if not frappe.db.has_column("Return Request Item", "return_reason_notes"):
		add_column("Return Request Item", "return_reason_notes", "Small Text")
	valid = (
		set(frappe.get_all("Rejection Reason", pluck="name"))
		if frappe.db.table_exists("Rejection Reason")
		else set()
	)
	item = frappe.qb.DocType("Return Request Item")
	start = 0
	while True:
		rows = (
			frappe.qb.from_(item)
			.select(item.name, item.return_reason, item.return_reason_notes)
			.orderby(item.name)
			.limit(500)
			.offset(start)
		).run(as_dict=True)
		if not rows:
			break
		for row in rows:
			values = _legacy_values(row.return_reason, row.return_reason_notes, valid)
			if values:
				(
					frappe.qb.update(item)
					.set(item.return_reason, values["return_reason"])
					.set(item.return_reason_notes, values["return_reason_notes"])
					.where(item.name == row.name)
				).run()
		start += len(rows)
