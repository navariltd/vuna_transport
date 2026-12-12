"""Source-level customer pickup locations and approved item/address grouping."""

import frappe
from frappe import _

from vuna_transport.services.shared.security_service import (
	require_doctype_permission,
	require_document_permission,
)


def has_source_locations(request):
	return request.get("return_context") != "Depot" and any(
		row.get("pickup_address") for row in request.get("source_documents") or []
	)


def source_key(row):
	return row.get("document_type"), row.get("source_document")


def effective_source_address(request, source):
	# The header remains a compatibility snapshot for already-approved returns.
	# New drafts use the per-source pickup address, never a billing fallback.
	if source.get("pickup_address"):
		return source.pickup_address
	if has_source_locations(request):
		return source.get("shipping_address")
	return request.get("pickup_address") or request.get("delivery_address") or source.get("shipping_address")


def item_address(request, item):
	sources = request.get("source_documents") or []
	if not sources:
		return request.get("pickup_address") or request.get("delivery_address")
	key = item.get("source_document_type"), item.get("source_document")
	if key[0] is None and key[1]:
		key = ("Delivery Note" if item.get("delivery_note_item") else "Sales Invoice"), key[1]
	source = next((row for row in sources if source_key(row) == key), None)
	if source is None and len(sources) == 1:
		source = sources[0]
	return effective_source_address(request, source) if source else None


def addresses(request):
	return {item_address(request, row) for row in request.items}


def missing_address(request):
	return (
		request.get("return_context") != "Depot"
		and bool(request.get("source_documents"))
		and (not request.items or None in addresses(request) or "" in addresses(request))
	)


def validate_customer_address(address_name, customer):
	address = frappe.get_doc("Address", address_name)
	require_document_permission(address, "read")
	if not any(row.link_doctype == "Customer" and row.link_name == customer for row in address.links):
		frappe.throw(_("Every pickup address must be linked to the Return Request customer."))


def refresh_source_addresses(request, sources):
	previous_fn = getattr(request, "get_doc_before_save", None)
	previous = previous_fn() if callable(previous_fn) else None
	approved = bool(previous and previous.docstatus == 1)
	checked = set()
	for row, source in zip(request.source_documents, sources, strict=True):
		if source.doctype == "Stock Entry":
			row.shipping_address = row.pickup_address = None
			continue
		if not approved:
			row.shipping_address = source.get("shipping_address_name")
			row.pickup_address = row.get("pickup_address") or row.shipping_address
		if row.get("pickup_address") and row.pickup_address not in checked and not approved:
			validate_customer_address(row.pickup_address, request.customer)
			checked.add(row.pickup_address)


def validate_pickup_locations(request):
	if request.docstatus != 1 or request.get("return_context") == "Depot":
		return
	from vuna_transport.services.demand.delivery_method_service import source_uses_company_transport

	if source_uses_company_transport(request) and missing_address(request):
		frappe.throw(
			_("Set a Pickup Address on each customer source document before submitting company pickup work.")
		)


def guard_approved_addresses(request):
	previous = request.get_doc_before_save()
	if not previous or previous.docstatus != 1:
		return
	old = {source_key(row): row for row in previous.get("source_documents") or []}
	new = {source_key(row): row for row in request.get("source_documents") or []}
	if set(old) != set(new) or any(
		(row.get(field) or "") != (old[key].get(field) or "")
		for key, row in new.items()
		for field in ("shipping_address", "pickup_address")
	):
		frappe.throw(
			_(
				"Approved return sources and pickup addresses cannot change after submission. Cancel and amend the request instead."
			)
		)
	if [row.get("sales_invoice") for row in previous.get("invoice_references") or []] != [
		row.get("sales_invoice") for row in request.get("invoice_references") or []
	]:
		frappe.throw(_("Approved invoice references cannot change. Cancel and amend the request instead."))


@frappe.whitelist(methods=["GET"])
def get_source_pickup_details(document_type: str, source_document: str, customer: str, company: str) -> dict:
	require_doctype_permission("Return Request", "read")
	if document_type not in ("Delivery Note", "Sales Invoice"):
		frappe.throw(_("Select a customer Delivery Note or stock-updating Sales Invoice."))
	source = frappe.get_doc(document_type, source_document)
	require_document_permission(source, "read")
	if source.company != company or source.customer != customer or source.docstatus != 1 or source.is_return:
		frappe.throw(_("Select a submitted stock document for this customer and company."))
	if document_type == "Sales Invoice" and not source.update_stock:
		from vuna_transport.services.execution.return_reference_service import invoice_delivery_notes

		invoice_delivery_notes(frappe._dict(company=company, customer=customer), source)
		# Get Items expands each Delivery Note with its own delivery address.
		return {"shipping_address": None, "pickup_address": None}
	address = source.get("shipping_address_name")
	if address:
		validate_customer_address(address, customer)
	return {"shipping_address": address, "pickup_address": address}


def backfill_source_addresses():
	"""Retain old consolidated pickup approvals; drafts default to their delivery locations."""
	for parent in frappe.get_all(
		"Return Request",
		filters={"return_context": ["!=", "Depot"], "docstatus": ["!=", 2]},
		fields=["name", "docstatus", "pickup_address", "delivery_address"],
	):
		for row in frappe.get_all(
			"Return Request Source",
			filters={
				"parent": parent.name,
				"parenttype": "Return Request",
				"document_type": ["in", ["Delivery Note", "Sales Invoice"]],
			},
			fields=["name", "document_type", "source_document", "shipping_address", "pickup_address"],
		):
			shipping = frappe.db.get_value(row.document_type, row.source_document, "shipping_address_name")
			pickup = (
				row.pickup_address
				or (parent.pickup_address or parent.delivery_address if parent.docstatus == 1 else None)
				or shipping
			)
			frappe.db.set_value(
				"Return Request Source",
				row.name,
				{"shipping_address": row.shipping_address or shipping, "pickup_address": pickup},
				update_modified=False,
			)
