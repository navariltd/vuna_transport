"""Resolve redelivery review policy from the rejected goods' actual source history."""

import frappe
from frappe import _
from frappe.utils import cint


def redelivery_review_reasons(diversion):
	"""Return flagged reasons by selected diversion row, never by the whole shipment."""
	cache = {}

	def read(doctype, name):
		key = (doctype, name)
		if key not in cache:
			cache[key] = frappe.get_doc(doctype, name)
		return cache[key]

	def proof_reasons(proof, row):
		if row.get("rejection_reason"):
			return [row.rejection_reason]
		return [reason.rejection_reason for reason in proof.get("rejection_reasons") or []]

	request = read("Return Request", diversion.return_request)
	proof = read("Proof of Delivery", diversion.proof_of_delivery)
	request_rows = {row.name: row for row in request.items}
	proof_rows = {row.name: row for row in proof.items}
	result = {}
	for selected in diversion.items:
		original = proof_rows.get(selected.proof_of_delivery_item)
		request_row = request_rows.get(selected.return_request_item)
		if not original or not request_row:
			frappe.throw(_("The rejected item source is missing. Review the diversion's source documents."))
		reasons = set(proof_reasons(proof, original))
		if request_row.get("return_reason"):
			reasons.add(request_row.return_reason)
		elif not original.get("rejection_reason"):
			reasons.update(reason.rejection_reason for reason in request.get("return_reasons") or [])

		# A later commercial rejection must not erase an earlier quality concern.
		current, row, seen = diversion, selected, set()
		while current.get("previous_diversion"):
			if current.name in seen or len(seen) >= 20:
				frappe.throw(_("The diversion review history is cyclic or too long."))
			seen.add(current.name)
			previous = read("Shipment Diversion", current.previous_diversion)
			latest = read("Proof of Delivery", current.previous_proof_of_delivery)
			actual = next(
				(item for item in latest.items if item.source_row == row.get("source_diversion_item")),
				None,
			)
			parent_row = next(
				(item for item in previous.items if item.name == row.get("source_diversion_item")), None
			)
			if (
				not actual
				or not parent_row
				or previous.return_request != diversion.return_request
				or latest.docstatus != 1
				or latest.transport_trip_task != previous.execution_task
			):
				frappe.throw(_("The latest rejection does not match this diversion's source goods."))
			reasons.update(proof_reasons(latest, actual))
			current, row = previous, parent_row

		result[selected.name] = sorted(
			reason
			for reason in reasons
			if cint(read("Rejection Reason", reason).get("requires_redelivery_review"))
		)
	return result
