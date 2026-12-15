"""Source and document provenance for the staged multi-voucher return workflow.

The new tables are derived metadata during phase 1, not posting authority.
Legacy fields continue to drive execution until all downstream consumers have
been migrated. Never trust the document mirror for quantities or docstatus.
"""

from collections import deque

import frappe
from frappe import _
from frappe.utils import flt

from vuna_transport.services.shared.security_service import (
	require_company_access,
	require_document_permission,
)


def legacy_source_key(request):
	for doctype, field in (
		("Delivery Note", "delivery_note"),
		("Stock Entry", "source_stock_entry"),
		("Sales Invoice", "sales_invoice"),
	):
		if request.get(field):
			return doctype, request.get(field)
	# Unplanned depot cases intentionally have no source_stock_entry: their
	# submitted collection proof is custody evidence, not an in-transit voucher.
	if request.get("proof_of_delivery"):
		try:
			proof = frappe.get_doc("Proof of Delivery", request.proof_of_delivery)
		except frappe.DoesNotExistError:
			return None
		kind, name = proof.get("collection_reference_doctype"), proof.get("collection_reference_name")
		if kind in ("Delivery Note", "Stock Entry") and name:
			return kind, name
	return None


def source_keys(request):
	rows = request.get("source_documents") or []
	keys = [(row.get("document_type"), row.get("source_document")) for row in rows]
	if not keys:
		key = legacy_source_key(request)
		keys = [key] if key else []
	if any(
		not isinstance(kind, str)
		or kind not in ("Delivery Note", "Sales Invoice", "Stock Entry")
		or not isinstance(name, str)
		or not name.strip()
		for kind, name in keys
	):
		frappe.throw(_("Select a supported return source type and document."))
	if len(keys) != len(set(keys)):
		frappe.throw(_("Select each return source document only once."))
	return keys


def _validate_selected_source(request, kind, doc, depot):
	if doc.company != request.company or doc.docstatus != 1 or doc.get("is_return"):
		frappe.throw(_("Every source must be submitted, non-return and in the Return Request company."))
	if not depot and doc.customer != request.customer:
		frappe.throw(_("All source documents must belong to the same customer."))
	if kind == "Sales Invoice" and not doc.get("update_stock"):
		frappe.throw(_("For invoices without Update Stock, select the original Delivery Notes instead."))
	if depot and (
		doc.get("add_to_transit")
		or not any(
			row.get("t_warehouse") == request.source_warehouse and flt(row.get("transfer_qty")) > 0
			for row in doc.items
		)
	):
		frappe.throw(_("Select incoming Stock Entries that received goods into the selected pickup depot."))


def invoice_delivery_notes(request, invoice, *, lock=False):
	"""An invoice is a lookup reference; submitted Delivery Notes own the stock."""
	require_document_permission(invoice, "read")
	if (
		invoice.docstatus != 1
		or invoice.get("is_return")
		or invoice.company != request.company
		or invoice.customer != request.customer
	):
		frappe.throw(_("Select a submitted non-return Sales Invoice for this customer and company."))
	if lock:
		frappe.db.get_value("Sales Invoice", invoice.name, "name", for_update=True)
		invoice.reload()
		if (
			invoice.docstatus != 1
			or invoice.get("is_return")
			or invoice.company != request.company
			or invoice.customer != request.customer
		):
			frappe.throw(_("The selected invoice changed. Refresh the return sources."))
	names = list(dict.fromkeys(row.get("delivery_note") for row in invoice.items if row.get("delivery_note")))
	# Also support Delivery Notes created from an already-issued invoice.
	for name in frappe.get_all(
		"Delivery Note Item",
		filters={"against_sales_invoice": invoice.name, "docstatus": 1},
		pluck="parent",
		order_by="parent, idx",
	):
		if name not in names:
			names.append(name)
	notes = []
	for name in names:
		note = frappe.get_doc("Delivery Note", name)
		require_document_permission(note, "read")
		if note.company != request.company or note.customer != request.customer:
			frappe.throw(_("An invoice-linked Delivery Note belongs to another customer or company."))
		if note.docstatus != 1 or note.get("is_return"):
			continue
		notes.append(note)
	if not notes:
		frappe.throw(_("This invoice has no submitted Delivery Notes to return stock against."))
	return notes


def _expand_invoice_sources(request, keys, *, lock=False):
	if (
		request.get("docstatus") != 0
		or request.get("return_context") == "Depot"
		or request.get("proof_of_delivery")
		or request.get("shipment_diversion")
	):
		return
	selected_invoices = [name for kind, name in keys if kind == "Sales Invoice"]
	references = [row.get("sales_invoice") for row in request.get("invoice_references") or []]
	if not selected_invoices and not references:
		return
	if any(not isinstance(name, str) or not name.strip() for name in references):
		frappe.throw(_("Invoice references must be Sales Invoice document names."))
	invoices, notes = {}, {}
	for name in sorted(set(selected_invoices + references)):
		previous_mute = frappe.flags.mute_messages
		if name not in selected_invoices:
			frappe.flags.mute_messages = True
		try:
			invoice = frappe.get_doc("Sales Invoice", name)
			require_document_permission(invoice, "read")
			if not invoice.get("update_stock"):
				resolved_notes = invoice_delivery_notes(
					request, invoice, lock=lock and name in selected_invoices
				)
				if name in selected_invoices:
					from vuna_transport.services.execution.return_source_items_service import _available_items

					resolved_notes = [
						note
						for note in resolved_notes
						if next(iter(_available_items(request, note)), None) is not None
					]
					if not resolved_notes:
						frappe.throw(
							_("This invoice has no remaining returnable stock in its Delivery Notes.")
						)
				invoices[name], notes[name] = invoice, resolved_notes
		except (frappe.ValidationError, frappe.PermissionError, frappe.DoesNotExistError):
			if name in selected_invoices:
				raise
			# Previously resolved invoice references are optional draft context,
			# not a new prerequisite for returning valid Delivery Note stock.
		finally:
			frappe.flags.mute_messages = previous_mute
	# Preserve existing Delivery Note row identities and pickup-address edits.
	existing = {
		(row.document_type, row.source_document): row for row in request.get("source_documents") or []
	}
	resolved, seen = [], set()
	for kind, name in keys:
		physical = (
			[("Delivery Note", doc.name) for doc in notes[name]]
			if name in notes and kind == "Sales Invoice"
			else [(kind, name)]
		)
		for key in physical:
			if key in seen:
				continue
			seen.add(key)
			resolved.append(existing.get(key) or {"document_type": key[0], "source_document": key[1]})
	kept = [
		name
		for name in dict.fromkeys(references + selected_invoices)
		if name in invoices and any(("Delivery Note", note.name) in seen for note in notes[name])
	]
	request.set("source_documents", [])
	for row in resolved:
		request.append("source_documents", row)
	request.set("invoice_references", [])
	for name in kept:
		request.append("invoice_references", {"sales_invoice": name})


def resolve_source_documents(request, *, lock=False):
	"""Validate manual source selection for the upcoming Get Items workflow."""
	require_company_access(request.company)
	keys = source_keys(request)
	_expand_invoice_sources(request, keys, lock=lock)
	keys = source_keys(request)
	if not keys:
		frappe.throw(_("Add at least one source document."))
	if request.get("proof_of_delivery") and len(keys) > 1:
		frappe.throw(_("A proof-linked return must retain its original source document."))
	depot = request.get("return_context") == "Depot"
	if depot and not request.get("source_warehouse"):
		frappe.throw(_("Select the pickup depot before adding source Stock Entries."))
	if depot:
		warehouse = frappe.get_doc("Warehouse", request.source_warehouse)
		require_document_permission(warehouse, "read")
		if (
			warehouse.company != request.company
			or warehouse.get("disabled")
			or warehouse.get("is_group")
			or warehouse.get("warehouse_type") == "Transit"
		):
			frappe.throw(_("Select an active, non-transit pickup depot in the Return Request company."))
	if not depot and not request.get("customer"):
		frappe.throw(_("Select the customer before adding source documents."))
	documents = []
	for kind, name in keys:
		if (kind == "Stock Entry") != depot:
			frappe.throw(_("Keep customer sales returns and depot stock returns in separate requests."))
		doc = frappe.get_doc(kind, name)
		require_document_permission(doc, "read")
		_validate_selected_source(request, kind, doc, depot)
		documents.append(doc)
	# Authorize before locking, then recheck refreshed vouchers in case one was
	# cancelled while waiting. Stable lock order avoids cross-request deadlocks.
	if lock:
		for kind, name in sorted(keys):
			frappe.db.get_value(kind, name, "name", for_update=True)
		for (kind, _name), doc in zip(keys, documents, strict=True):
			doc.reload()
			_validate_selected_source(request, kind, doc, depot)
	return documents


def guard_phase_one_sources(request):
	# Fail closed even for API clients that try to populate hidden child tables.
	if len(request.get("source_documents") or []) > 1:
		frappe.throw(
			_(
				"Multiple-source return execution is not enabled yet. Save this request as a draft; only single-source requests can be submitted for now."
			)
		)


def _read_document(kind, name, cache, warnings):
	key = (kind, name)
	if key not in cache:
		try:
			cache[key] = frappe.get_doc(kind, name)
		except frappe.DoesNotExistError:
			cache[key] = None
			warnings.append(_("Missing {0}: {1}").format(kind, name))
	return cache[key]


def _item_key(row):
	# New child rows do not have database names until the parent is inserted.
	return row.get("name") or row.get("__temporary_name") or id(row)


def build_legacy_reference_metadata(request):
	"""Read existing authorities without changing business data or requiring reapproval."""
	cache, warnings = {}, []
	key = legacy_source_key(request)
	sources, item_sources = [], {}
	if key:
		source = _read_document(*key, cache, warnings)
		if source and source.company != request.company:
			warnings.append(_("The legacy source belongs to another company; its metadata was not inferred."))
			source = None
		if source:
			sources.append(
				{
					"document_type": key[0],
					"source_document": key[1],
					"posting_date": source.get("posting_date"),
					"customer": source.get("customer") if key[0] != "Stock Entry" else None,
					"pickup_warehouse": request.get("source_warehouse") if key[0] == "Stock Entry" else None,
					"shipping_address": source.get("shipping_address_name")
					if key[0] != "Stock Entry"
					else None,
					"pickup_address": (
						request.get("pickup_address")
						or request.get("delivery_address")
						or source.get("shipping_address_name")
					)
					if key[0] != "Stock Entry"
					else None,
				}
			)
			field = {
				"Delivery Note": "delivery_note_item",
				"Sales Invoice": "sales_invoice_item",
				"Stock Entry": "stock_entry_detail",
			}[key[0]]
			original_items = {row.name: row for row in source.items}
			proof_rows = {}
			if request.get("proof_of_delivery") and any(
				not row.get(field) and row.get("source_pod_item") for row in request.items
			):
				proof = _read_document("Proof of Delivery", request.proof_of_delivery, cache, warnings)
				proof_rows = {row.name: row for row in proof.items} if proof else {}
			for row in request.items:
				reference = row.get(field)
				if not reference and row.get("source_pod_item") in proof_rows:
					reference = proof_rows[row.source_pod_item].get("collection_reference_row")
				if reference in original_items:
					item_sources[_item_key(row)] = {
						"source_document_type": key[0],
						"source_document": key[1],
						"source_item": reference,
					}
				else:
					warnings.append(
						_("Return item {0} has no matching original source row.").format(row.name)
					)

	candidates = []
	for kind, field, role in (
		("Delivery Note", "return_stock_document", "Sales Return"),
		("Sales Invoice", "credit_note", "Credit Note"),
		("Sales Order", "replacement_sales_order", "Replacement"),
		("Payment Entry", "refund_payment_entry", "Refund"),
	):
		if request.get(field):
			candidates.append((kind, request.get(field), role))
	# V2 already supports some partial/diversion receipts. Discover all existing
	# reverse-linked documents rather than preserving only the last header link.
	if request.name and not request.is_new():
		for kind, link, role in (
			("Delivery Note", "vuna_return_request", "Sales Return"),
			("Stock Entry", "vuna_return_request", "Stock Movement"),
			("Return Inspection", "return_request", "Return Inspection"),
		):
			filters = {link: request.name}
			if kind == "Delivery Note":
				filters["is_return"] = 1
			for name in frappe.get_all(kind, filters=filters, pluck="name", order_by="creation asc"):
				candidates.append((kind, name, role))
		item_names = [row.name for row in request.items if row.name]
		if item_names:
			for name in frappe.get_all(
				"Stock Entry Detail", filters={"vuna_return_request_item": ["in", item_names]}, pluck="parent"
			):
				candidates.append(("Stock Entry", name, "Stock Movement"))
	documents, seen = [], set()
	pending = deque(candidates)
	while pending:
		kind, name, role = pending.popleft()
		if (kind, name) in seen:
			continue
		seen.add((kind, name))
		doc = _read_document(kind, name, cache, warnings)
		if not doc:
			continue
		if kind in ("Delivery Note", "Sales Invoice") and not doc.get("is_return"):
			warnings.append(_("Linked {0} {1} is not a return document.").format(kind, name))
			continue
		if doc.get("company") and doc.company != request.company:
			warnings.append(_("Linked {0} {1} belongs to another company.").format(kind, name))
			continue
		if kind == "Return Inspection":
			from vuna_transport.services.execution.inspection_transfer_service import transfer_names

			for entry_name in transfer_names(doc):
				pending.append(("Stock Entry", entry_name, "Stock Movement"))
		values = {"document_type": kind, "document_name": name, "document_role": role}
		if (
			sources
			and key
			and (
				(kind in ("Delivery Note", "Sales Invoice") and (kind, doc.get("return_against")) == key)
				or kind not in ("Delivery Note", "Sales Invoice")
			)
		):
			values.update(source_document_type=key[0], source_document=key[1])
		documents.append(values)
	return {"sources": sources, "items": item_sources, "documents": documents, "warnings": warnings}


def apply_legacy_reference_metadata(request):
	"""Refresh read-only mirrors in memory; normal saves still use legacy authorities."""
	metadata = build_legacy_reference_metadata(request)
	for field, values, keys in (
		("source_documents", metadata["sources"], ("document_type", "source_document")),
		("return_documents", metadata["documents"], ("document_type", "document_name")),
	):
		existing = {tuple(row.get(key) for key in keys): row for row in request.get(field) or []}
		request.set(field, [])
		for values_row in values:
			row = existing.get(tuple(values_row.get(key) for key in keys))
			if row:
				if field == "source_documents":
					for address_field in ("shipping_address", "pickup_address"):
						if row.get(address_field):
							values_row[address_field] = row.get(address_field)
				row.update(values_row)
			request.append(field, row or values_row)
	for row in request.items:
		values = metadata["items"].get(_item_key(row), {})
		for field in ("source_document_type", "source_document", "source_item"):
			row.set(field, values.get(field))
	return metadata


def persist_legacy_reference_metadata(request):
	"""Migration-only, append/update derived metadata without saving the request.

	No stock documents are created, no business hooks run, and parent timestamps,
	quantities, UOMs and workflow state are untouched. Never delete metadata on a
	rerun; later phases may already have added additional valid source rows.
	"""
	metadata = build_legacy_reference_metadata(request)
	changed = 0
	for kind, field, values, keys in (
		(
			"Return Request Source",
			"source_documents",
			metadata["sources"],
			("document_type", "source_document"),
		),
		(
			"Return Request Document",
			"return_documents",
			metadata["documents"],
			("document_type", "document_name"),
		),
	):
		existing_rows = frappe.get_all(
			kind,
			filters={"parent": request.name, "parenttype": "Return Request", "parentfield": field},
			fields=["name", "idx", *{key for row in values for key in row}],
		)
		existing = {tuple(row.get(key) for key in keys): row for row in existing_rows}
		index = max((row.idx for row in existing_rows), default=0)
		for row in values:
			old = existing.get(tuple(row.get(key) for key in keys))
			if old:
				updates = {key: value for key, value in row.items() if old.get(key) != value}
				if updates:
					frappe.db.set_value(kind, old.name, updates, update_modified=False)
					changed += 1
				continue
			index += 1
			frappe.get_doc(
				{
					"doctype": kind,
					"parent": request.name,
					"parenttype": "Return Request",
					"parentfield": field,
					"docstatus": request.docstatus,
					"idx": index,
					**row,
				}
			).db_insert()
			changed += 1
	for row in request.items:
		values = metadata["items"].get(_item_key(row))
		if not values:
			continue
		if any(row.get(field) and row.get(field) != value for field, value in values.items()):
			metadata["warnings"].append(
				_("Existing source metadata on item {0} was preserved for review.").format(row.name)
			)
			continue
		updates = {field: value for field, value in values.items() if row.get(field) != value}
		if updates:
			frappe.db.set_value("Return Request Item", row.name, updates, update_modified=False)
			changed += 1
	return {"changed": changed, "warnings": metadata["warnings"]}
