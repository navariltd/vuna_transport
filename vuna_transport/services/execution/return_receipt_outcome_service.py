"""Compatibility and immutable history for retired receipt-outcome recording."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt


def totals(request):
	"""Retired decisions never reduce requested quantities or authorize stock."""
	return defaultdict(lambda: {"received": 0.0, "refused": 0.0, "open": 0.0, "declined": 0.0})


def receipt_stock_limit(request, item):
	"""Pickup proofs and source balances govern receipt quantities instead."""
	return None


def source_key(item):
	if item.get("delivery_note_item"):
		return "Delivery Note", item.delivery_note_item
	return "Sales Invoice", item.get("sales_invoice_item")


def receipt_documents(request, exclude=None):
	result = []
	for kind, field in (("Delivery Note", "return_stock_document"), ("Sales Invoice", "credit_note")):
		names = set(
			frappe.get_all(
				kind,
				filters={"vuna_return_request": request.name, "docstatus": ["!=", 2], "is_return": 1},
				pluck="name",
			)
		)
		if request.get(field):
			names.add(request.get(field))
		for name in sorted(names):
			if (kind, name) == exclude:
				continue
			doc = frappe.get_doc(kind, name)
			if (
				doc.docstatus == 2
				or not doc.is_return
				or (kind == "Sales Invoice" and not doc.get("update_stock"))
			):
				continue
			if doc.company != request.company or doc.customer != request.customer:
				frappe.throw(_("A linked return receipt belongs to a different company or customer."))
			result.append(doc)
	return result


def committed_stock(request, exclude=None, posted_only=False):
	result = defaultdict(float)
	for doc in receipt_documents(request, exclude):
		if posted_only and doc.docstatus != 1:
			continue
		field = "dn_detail" if doc.doctype == "Delivery Note" else "sales_invoice_item"
		for row in doc.items:
			result[(doc.doctype, row.get(field))] += abs(flt(row.stock_qty))
	return result


def has_receipt_diversion(request):
	"""Share the direct/reverse diversion check between Desk and receipt validation."""
	return bool(
		request.get("shipment_diversion")
		or (
			request.get("name")
			and frappe.db.exists(
				"Shipment Diversion", {"return_request": request.name, "docstatus": ["!=", 2]}
			)
		)
	)


def guard_history(request):
	previous = request.get_doc_before_save()

	def snapshot(rows):
		# Frappe updates these child metadata fields on any normal parent save.
		return [
			{key: value for key, value in row.as_dict().items() if key not in ("modified", "modified_by")}
			for row in rows
		]

	old = snapshot(previous.get("receipt_outcomes") or []) if previous else []
	new = snapshot(request.get("receipt_outcomes") or [])
	# Desk serializes datetimes to strings and whole-valued floats to integers.
	# Compare their canonical values, not their wire representation.
	if frappe.parse_json(frappe.as_json(old)) != frappe.parse_json(frappe.as_json(new)):
		frappe.throw(_("Historical receipt outcomes are read-only and cannot be edited directly."))


def validate_receipt_document(doc, request):
	"""Compatibility hook; normal return validators enforce quantities and sources."""
	return None


def apply_state(request, state):
	"""Old receipt decisions must not close requests or reduce outstanding returns."""
	return state


def _retired():
	frappe.throw(
		_(
			"Receipt outcome recording has been retired. Record the pickup proof and create the Sales Return directly."
		)
	)


@frappe.whitelist(methods=["GET"])
def get_receipt_outcome_context(return_request: str) -> dict:
	_retired()


@frappe.whitelist(methods=["POST"])
def record_receipt_outcome(
	return_request: str,
	return_request_item: str,
	received_qty: float,
	refused_qty: float = 0,
	reason: str | None = None,
	custody: str | None = None,
	vehicle: str | None = None,
	custodian: str | None = None,
	remarks: str | None = None,
	request_id: str | None = None,
) -> str:
	_retired()


@frappe.whitelist(methods=["POST"])
def record_receipt_outcomes(
	return_request: str,
	items: list[dict] | str,
	request_id: str | None = None,
) -> list[str]:
	_retired()


@frappe.whitelist(methods=["POST"])
def review_receipt_outcome(
	return_request: str,
	outcome: str,
	action: str,
	remarks: str,
	custody: str | None = None,
	custodian: str | None = None,
	custody_confirmed: bool = False,
) -> None:
	_retired()
