"""Source-specific inspections and explicit commercial decisions for multi-source returns."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import add_days, flt, now_datetime, nowdate

from vuna_transport.services.execution.multi_source_return_service import (
	posted_stock,
	uses_document_workflow,
)
from vuna_transport.services.execution.return_reference_service import resolve_source_documents, source_keys
from vuna_transport.services.execution.return_source_items_service import SOURCE_FIELDS, _source_rows
from vuna_transport.services.shared.security_service import (
	require_doctype_permission,
	require_document_permission,
)

DECISIONS = ("Credit Customer", "Replacement", "Refund", "No Further Action")


def linked_documents(request, **kwargs):
	from vuna_transport.services.execution.multi_source_return_service import (
		linked_documents as get_documents,
	)

	return get_documents(request, **kwargs)


def inspection_filter(doc):
	return {
		"Stock Entry": "receiving_stock_entry",
		"Sales Invoice": "sales_return_invoice",
		"Delivery Note": "sales_return",
	}[doc.doctype]


def receipt_source_key(request, doc):
	if doc.get("vuna_return_source_type") and doc.get("vuna_return_source"):
		return doc.vuna_return_source_type, doc.vuna_return_source
	if doc.doctype != "Stock Entry":
		return doc.doctype, doc.get("return_against")
	rows = {row.name: row for row in request.items}
	keys = {
		(
			rows[row.vuna_return_request_item].source_document_type,
			rows[row.vuna_return_request_item].source_document,
		)
		for row in doc.items
		if row.get("vuna_return_request_item") in rows
	}
	if len(keys) == 1:
		return next(iter(keys))
	names = {row.get("against_stock_entry") for row in doc.items}
	return ("Stock Entry", next(iter(names))) if len(names) == 1 else (None, None)


def inspections(request):
	if request.is_new():
		return []
	return [
		frappe.get_doc("Return Inspection", name)
		for name in frappe.get_all(
			"Return Inspection",
			filters={"return_request": request.name, "docstatus": ["!=", 2]},
			pluck="name",
			order_by="creation asc",
		)
	]


def indexed_documents(request, *, omit=None):
	result, seen = [], set()
	physical = linked_documents(request)
	for doc in physical + commercial_documents(request):
		if (doc.doctype, doc.name) in seen or (doc.doctype, doc.name) == omit:
			continue
		seen.add((doc.doctype, doc.name))
		role = {
			"Delivery Note": "Sales Return",
			"Sales Invoice": "Credit Note",
			"Stock Entry": "Stock Movement",
			"Sales Order": "Replacement",
			"Payment Entry": "Refund",
		}[doc.doctype]
		result.append((doc, role, receipt_source_key(request, doc)))
	by_name = {(doc.doctype, doc.name): doc for doc in physical}
	for inspection in inspections(request):
		kind = (
			"Stock Entry"
			if inspection.get("receiving_stock_entry")
			else "Sales Invoice"
			if inspection.get("sales_return_invoice")
			else "Delivery Note"
		)
		receipt = by_name.get((kind, inspection.get(inspection_filter(frappe._dict(doctype=kind)))))
		key = receipt_source_key(request, receipt) if receipt else (None, None)
		if ("Return Inspection", inspection.name) != omit:
			result.append((inspection, "Return Inspection", key))
		if (
			inspection.get("stock_entry")
			and ("Stock Entry", inspection.stock_entry) not in seen
			and ("Stock Entry", inspection.stock_entry) != omit
		):
			doc = frappe.get_doc("Stock Entry", inspection.stock_entry)
			if doc.docstatus != 2:
				seen.add((doc.doctype, doc.name))
				result.append((doc, "Stock Movement", key))
	return result


def commercial_documents(request):
	if request.is_new():
		return []
	result = []
	for kind in ("Sales Invoice", "Sales Order", "Payment Entry"):
		for name in frappe.get_all(
			kind,
			filters={"vuna_return_request": request.name, "docstatus": ["!=", 2]},
			pluck="name",
			order_by="creation asc",
		):
			doc = frappe.get_doc(kind, name)
			if kind != "Sales Invoice" or doc.get("vuna_return_purpose") == "Credit":
				result.append(doc)
	return result


def inspection_progress(request, receipts=None):
	receipts = receipts if receipts is not None else linked_documents(request)
	accepted, rejected = defaultdict(float), defaultdict(float)
	complete = disposed = True
	for doc in receipts:
		if doc.docstatus != 1:
			continue
		name = frappe.db.get_value(
			"Return Inspection", {inspection_filter(doc): doc.name, "docstatus": 1}, "name"
		)
		if not name:
			complete = disposed = False
			continue
		inspection = frappe.get_doc("Return Inspection", name)
		disposed = disposed and bool(
			inspection.stock_entry
			and frappe.db.get_value("Stock Entry", inspection.stock_entry, "docstatus") == 1
		)
		physical = {row.name: row for row in doc.items}
		for result in inspection.results:
			ref = (
				result.get("stock_entry_detail")
				or result.get("sales_invoice_item")
				or result.get("delivery_note_item")
			)
			row = physical.get(ref)
			if not row:
				continue
			key = (
				row.get("vuna_return_request_item")
				if doc.doctype == "Stock Entry"
				else row.get("dn_detail" if doc.doctype == "Delivery Note" else "sales_invoice_item")
			)
			(accepted if result.result == "Accepted" else rejected)[key] += flt(result.inspection_qty)
	return {"complete": complete, "disposed": disposed, "accepted": accepted, "rejected": rejected}


@frappe.whitelist(methods=["POST"])
def create_inspections(return_request: str) -> list[dict]:
	request = frappe.get_doc("Return Request", return_request)
	require_document_permission(request, "write")
	require_doctype_permission("Return Inspection", "create")
	frappe.db.get_value("Return Request", request.name, "name", for_update=True)
	request.reload()
	if request.docstatus != 1 or request.status in ("Closed", "Cancelled"):
		frappe.throw(_("Use a submitted, open Return Request."))
	from vuna_transport.services.execution.depot_return_inspection_service import create_inspection
	from vuna_transport.services.execution.return_v2_service import (
		_create_sales_inspection,
		sales_return_is_diverted,
	)

	result = []
	frappe.db.savepoint("return_inspections")
	try:
		from vuna_transport.services.execution.return_action_service import _receipts

		for doc in _receipts(request):
			if doc.docstatus != 1:
				continue
			if doc.doctype == "Delivery Note" and sales_return_is_diverted(doc.name):
				continue  # A diversion's vehicle receipt must not be disposed again.
			require_document_permission(doc, "read")
			name = (
				create_inspection(doc.name, request.name)
				if doc.doctype == "Stock Entry"
				else _create_sales_inspection(doc.doctype, doc.name)
			)
			result.append({"doctype": "Return Inspection", "name": name})
		refresh_followups(request)
	except Exception:
		frappe.db.rollback(save_point="return_inspections")
		raise
	return result


@frappe.whitelist()
def get_sales_inspection_items(
	sales_return: str | None = None,
	sales_return_invoice: str | None = None,
	item_code: str | None = None,
	batch_no: str | None = None,
) -> list[dict]:
	kind, name = (
		("Sales Invoice", sales_return_invoice) if sales_return_invoice else ("Delivery Note", sales_return)
	)
	doc = frappe.get_doc(kind, name)
	require_document_permission(doc, "read")
	if doc.docstatus != 1 or not doc.is_return or (kind == "Sales Invoice" and not doc.update_stock):
		frappe.throw(_("Select a submitted physical return receipt."))
	return [
		dict(
			name=row.name,
			item_code=row.item_code,
			item_name=row.item_name,
			stock_uom=row.stock_uom,
			stock_qty=row.stock_qty,
			batch_no=row.batch_no,
			serial_no=row.serial_no,
			serial_and_batch_bundle=row.serial_and_batch_bundle,
		)
		for row in doc.items
		if flt(row.stock_qty) < 0
		and (not item_code or row.item_code == item_code)
		and (not batch_no or row.batch_no == batch_no)
	]


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def inspection_item_query(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | str | None = None
) -> list:
	filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	if not (filters.get("sales_return") or filters.get("sales_return_invoice")):
		return []
	rows = get_sales_inspection_items(
		filters.get("sales_return"), filters.get("sales_return_invoice"), filters.get("item_code")
	)
	values = {
		(row["batch_no"], row["batch_no"]) if doctype == "Batch" else (row["item_code"], row["item_name"])
		for row in rows
	}
	return [
		row
		for row in sorted(values, key=lambda value: value[0] or "")
		if row[0] and txt.casefold() in row[0].casefold()
	][max(start, 0) : max(start, 0) + min(max(page_len, 1), 100)]


def source_returned_rows(request, key):
	rows = [
		row for row in request.items if (row.get("source_document_type"), row.get("source_document")) == key
	]
	if not request.get("receipt_outcomes"):
		return rows
	from copy import copy

	from vuna_transport.services.execution.return_receipt_outcome_service import totals

	decisions = totals(request)
	result = []
	for row in rows:
		view = copy(row)
		view.requested_return_qty = max(flt(row.requested_return_qty) - decisions[row.name]["declined"], 0)
		result.append(view)
	return result


def collection_stock(request):
	"""None means a manual warehouse return; an empty mapping means no confirmed pickup."""
	if request.is_new():
		return None
	proofs = frappe.get_all(
		"Proof of Delivery",
		filters={"return_request": request.name, "proof_type": "Return Pickup", "docstatus": 1},
		pluck="name",
	)
	assigned = frappe.db.exists(
		"Transport Trip Task", {"return_request": request.name, "status": ["!=", "Cancelled"]}
	)
	if request.get("return_context") == "Depot" and not assigned:
		assigned = frappe.db.exists(
			"Transport Demand",
			{"source_document_type": "Return Request", "source_document": request.name, "docstatus": 1},
		)
	if not proofs and not assigned:
		return None
	quantities = defaultdict(float)
	if proofs:
		for row in frappe.get_all(
			"Proof of Delivery Item",
			filters={"parent": ["in", proofs], "parenttype": "Proof of Delivery"},
			fields=["source_row", "stock_qty"],
		):
			quantities[row.source_row] += max(flt(row.stock_qty), 0)
	return quantities


def source_complete(request, key, stock=None):
	stock = stock if stock is not None else posted_stock(request)
	rows = source_returned_rows(request, key)
	return bool(rows) and all(
		flt(stock.get(row.name if key[0] == "Stock Entry" else row.get(SOURCE_FIELDS[key[0]]))) + 1e-6
		>= flt(row.requested_return_qty) * flt(row.conversion_factor)
		for row in rows
	)


def _credit_quantities(request, key):
	quantities = defaultdict(float)
	physical = {
		doc.name: doc
		for doc in linked_documents(request)
		if doc.doctype == "Delivery Note" and doc.docstatus == 1 and receipt_source_key(request, doc) == key
	}
	for doc in commercial_documents(request):
		if (
			doc.doctype != "Sales Invoice"
			or doc.docstatus != 1
			or (doc.get("vuna_return_source_type"), doc.get("vuna_return_source")) != key
		):
			continue
		for row in doc.items:
			receipt = physical.get(row.get("delivery_note"))
			original = (
				next((item for item in receipt.items if item.name == row.get("dn_detail")), None)
				if receipt
				else None
			)
			if original:
				quantities[original.dn_detail] += abs(
					flt(row.stock_qty or flt(row.qty) * flt(row.conversion_factor))
				)
	if key[0] == "Sales Invoice":
		for doc in linked_documents(request):
			if (
				doc.doctype == "Sales Invoice"
				and doc.docstatus == 1
				and receipt_source_key(request, doc) == key
			):
				for row in doc.items:
					quantities[row.sales_invoice_item] += abs(flt(row.stock_qty))
	return quantities


def source_commercial_complete(request, selected):
	key = selected.document_type, selected.source_document
	if request.return_context == "Depot":
		return True
	decision = selected.get("commercial_resolution")
	if not source_complete(request, key):
		return False
	if request.get("receipt_outcomes") and all(
		not flt(row.requested_return_qty) for row in source_returned_rows(request, key)
	):
		return True  # A manager declined every item; no goods were received or credited.
	if decision == "No Further Action":
		return bool(
			selected.get("resolution_remarks") and selected.get("resolved_by") and selected.get("resolved_on")
		)
	if decision in ("Credit Customer", "Refund"):
		credited = _credit_quantities(request, key)
		if not all(
			flt(credited.get(row.get(SOURCE_FIELDS[key[0]]))) + 1e-6
			>= flt(row.requested_return_qty) * flt(row.conversion_factor)
			for row in source_returned_rows(request, key)
		):
			return False
		if decision == "Refund":
			credits = source_credit_notes(request, key)
			payments = [
				doc
				for doc in commercial_documents(request)
				if doc.doctype == "Payment Entry"
				and doc.docstatus == 1
				and (doc.get("vuna_return_source_type"), doc.get("vuna_return_source")) == key
			]
			return bool(payments) and all(abs(flt(doc.outstanding_amount)) < 0.000001 for doc in credits)
		return True
	if decision == "Replacement":
		totals = defaultdict(float)
		for doc in commercial_documents(request):
			if (
				doc.doctype == "Sales Order"
				and doc.docstatus == 1
				and (doc.get("vuna_return_source_type"), doc.get("vuna_return_source")) == key
			):
				for row in doc.items:
					totals[row.get("vuna_return_request_item")] += flt(
						row.stock_qty or flt(row.qty) * flt(row.conversion_factor)
					)
		return all(
			flt(totals.get(row.name)) + 1e-6 >= flt(row.requested_return_qty) * flt(row.conversion_factor)
			for row in source_returned_rows(request, key)
		)
	return False


def source_credit_notes(request, key):
	return [
		doc
		for doc in linked_documents(request) + commercial_documents(request)
		if doc.doctype == "Sales Invoice" and doc.docstatus == 1 and receipt_source_key(request, doc) == key
	]


def refresh_followups(request):
	from vuna_transport.services.execution.multi_source_return_service import refresh_document_index
	from vuna_transport.services.execution.return_service import recalculate_return_request

	refresh_document_index(request, persist=True)
	for row in request.source_documents:
		if row.name:
			frappe.db.set_value(
				"Return Request Source",
				row.name,
				"commercial_status",
				"Completed" if source_commercial_complete(request, row) else "Pending",
				update_modified=False,
			)
	recalculate_return_request(request.name)


@frappe.whitelist(methods=["POST"])
def resolve_source(
	return_request: str, source_type: str, source_name: str, action: str, remarks: str = ""
) -> list[dict]:
	request = frappe.get_doc("Return Request", return_request)
	require_document_permission(request, "write")
	frappe.db.get_value("Return Request", request.name, "name", for_update=True)
	request.reload()
	key = source_type, source_name
	if (
		not uses_document_workflow(request)
		or request.docstatus != 1
		or request.return_context == "Depot"
		or request.status in ("Closed", "Cancelled")
		or action not in DECISIONS
		or key not in source_keys(request)
	):
		frappe.throw(_("Select an approved customer return source and a supported commercial decision."))
	sources = resolve_source_documents(request, lock=True)
	_source_rows(request, sources)
	selected = next(
		row for row in request.source_documents if (row.document_type, row.source_document) == key
	)
	if not source_complete(request, key):
		frappe.throw(_("Receive all approved goods for this source before resolving its commercial outcome."))
	if action == "No Further Action" and not remarks.strip():
		frappe.throw(_("Explain why no further commercial action is required."))
	old_action = selected.get("commercial_resolution")
	if (
		old_action not in (None, "", "Pending", action)
		and not (old_action == "Credit Customer" and action == "Refund")
		and any(
			(doc.get("vuna_return_source_type"), doc.get("vuna_return_source")) == key
			for doc in commercial_documents(request)
		)
	):
		frappe.throw(
			_("Cancel or delete the existing source follow-up documents before changing its decision.")
		)
	frappe.db.savepoint("return_resolution")
	try:
		result = []
		if action in ("Credit Customer", "Refund"):
			result = _create_credit_notes(request, key)
			if action == "Refund":
				credits = source_credit_notes(request, key)
				if not credits or any(doc.docstatus != 1 for doc in result):
					frappe.throw(_("Submit the source credit notes before creating its refund."))
				result = _create_refunds(request, key, credits)
		elif action == "Replacement":
			result = _create_replacement(
				request, next(doc for doc in sources if (doc.doctype, doc.name) == key)
			)
		frappe.db.set_value(
			"Return Request Source",
			selected.name,
			{
				"commercial_resolution": action,
				"resolution_remarks": remarks.strip(),
				"resolved_by": frappe.session.user,
				"resolved_on": now_datetime(),
			},
			update_modified=False,
		)
		request.reload()
		refresh_followups(request)
	except Exception:
		frappe.db.rollback(save_point="return_resolution")
		raise
	return [
		{"doctype": doc.doctype, "name": doc.name, **({"document": doc.as_dict()} if doc.is_new() else {})}
		for doc in result
	]


def _tag(doc, request, key):
	doc.vuna_return_request, doc.vuna_return_source_type, doc.vuna_return_source = (
		request.name,
		key[0],
		key[1],
	)


def _create_credit_notes(request, key):
	if key[0] == "Sales Invoice":
		return [
			doc
			for doc in linked_documents(request)
			if doc.doctype == "Sales Invoice" and receipt_source_key(request, doc) == key
		]
	from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice

	require_doctype_permission("Sales Invoice", "create")
	result = []
	for receipt in linked_documents(request):
		if receipt.docstatus != 1 or receipt_source_key(request, receipt) != key:
			continue
		require_document_permission(receipt, "read")
		existing = [
			doc
			for doc in commercial_documents(request)
			if doc.doctype == "Sales Invoice"
			and any(row.get("delivery_note") == receipt.name for row in doc.items)
		]
		if any(doc.docstatus == 0 for doc in existing):
			for doc in existing:
				require_document_permission(doc, "read")
			result.extend(existing)
			continue
		billed = defaultdict(float)
		for previous in existing:
			if previous.docstatus == 1:
				for row in previous.items:
					billed[row.dn_detail] += abs(flt(row.qty))
		if all(billed[row.name] + 1e-6 >= abs(flt(row.qty)) for row in receipt.items):
			result.extend(existing)
			continue
		doc = make_sales_invoice(receipt.name)
		remaining_rows = []
		physical_rows = {row.name: row for row in receipt.items}
		for row in doc.items:
			left = min(abs(flt(row.qty)), abs(flt(physical_rows[row.dn_detail].qty)) - billed[row.dn_detail])
			if left > 1e-6:
				row.qty = -left
				remaining_rows.append(row)
		if not remaining_rows:
			result.extend(existing)
			continue
		doc.set("items", remaining_rows)
		doc.update_stock, doc.is_pos = 0, 0
		doc.set("payments", [])
		_tag(doc, request, key)
		doc.vuna_return_purpose = "Credit"
		doc.insert()
		result.append(doc)
	return result


def _create_replacement(request, source):
	key = source.doctype, source.name
	require_doctype_permission("Sales Order", "create")
	existing = [
		doc
		for doc in commercial_documents(request)
		if doc.doctype == "Sales Order" and (doc.vuna_return_source_type, doc.vuna_return_source) == key
	]
	if any(doc.docstatus == 0 for doc in existing):
		for doc in existing:
			require_document_permission(doc, "read")
		return existing
	from vuna_transport.services.execution.return_service import RETURN_SALES_ITEM_COMMERCIAL_FIELDS
	from vuna_transport.services.execution.return_uom_service import copy_return_commercial_terms

	doc = frappe.new_doc("Sales Order")
	doc.update(
		{
			"company": request.company,
			"customer": request.customer,
			"transaction_date": nowdate(),
			"delivery_date": add_days(nowdate(), 1),
			"order_type": "Sales",
		}
	)
	for field in (
		"currency",
		"conversion_rate",
		"selling_price_list",
		"price_list_currency",
		"plc_conversion_rate",
		"shipping_address_name",
		"customer_address",
		"taxes_and_charges",
	):
		doc.set(field, source.get(field))
	items = {row.name: row for row in source.items}
	for approved in source_returned_rows(request, key):
		remaining = flt(approved.requested_return_qty) - sum(
			flt(row.qty)
			for prior in existing
			if prior.docstatus == 1
			for row in prior.items
			if row.get("vuna_return_request_item") == approved.name
		)
		if remaining <= 1e-6:
			continue
		original = items[approved.get(SOURCE_FIELDS[source.doctype])]
		row = doc.append(
			"items",
			{
				"item_code": approved.item_code,
				"item_name": approved.item_name,
				"description": original.description,
				"qty": remaining,
				"uom": approved.uom,
				"stock_uom": approved.stock_uom,
				"conversion_factor": approved.conversion_factor,
				"warehouse": original.warehouse,
				"delivery_date": doc.delivery_date,
				"vuna_return_request_item": approved.name,
			},
		)
		copy_return_commercial_terms(row, original, RETURN_SALES_ITEM_COMMERCIAL_FIELDS)
	if not doc.items:
		return existing
	_tag(doc, request, key)
	# Like ERPNext's mapped-document actions, let users complete their site's
	# required payment/approval details. Never invent payment status on a replacement.
	doc.set_missing_values()
	return [doc]


def _create_refunds(request, key, credits):
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	require_doctype_permission("Payment Entry", "create")
	result = []
	for credit in credits:
		require_document_permission(credit, "read")
		existing = [
			doc
			for doc in commercial_documents(request)
			if doc.doctype == "Payment Entry" and doc.get("vuna_return_credit_note") == credit.name
		]
		if any(doc.docstatus == 0 for doc in existing):
			for doc in existing:
				require_document_permission(doc, "read")
			result.extend(existing)
			continue
		if abs(flt(credit.outstanding_amount)) < 0.000001:
			continue
		doc = get_payment_entry("Sales Invoice", credit.name)
		_tag(doc, request, key)
		doc.vuna_return_credit_note = credit.name
		result.append(doc)
	return result


def restore_source_decisions(request):
	"""These audit fields are set only by the permission-checked decision action."""
	fields = (
		"commercial_resolution",
		"resolution_remarks",
		"resolved_by",
		"resolved_on",
		"commercial_status",
	)
	stored = {}
	if not request.is_new():
		for row in frappe.get_all(
			"Return Request Source",
			filters={
				"parent": request.name,
				"parenttype": "Return Request",
				"parentfield": "source_documents",
			},
			fields=["document_type", "source_document", *fields],
		):
			stored[(row.document_type, row.source_document)] = row
	for row in request.source_documents:
		original = stored.get((row.document_type, row.source_document))
		for field in fields:
			row.set(
				field,
				original.get(field)
				if original
				else "Pending"
				if field in ("commercial_resolution", "commercial_status")
				else None,
			)


def validate_commercial_document(doc, request):
	require_document_permission(request, "read")
	frappe.db.get_value("Return Request", request.name, "name", for_update=True)
	key = doc.get("vuna_return_source_type"), doc.get("vuna_return_source")
	if (
		request.docstatus != 1
		or request.return_context == "Depot"
		or key not in source_keys(request)
		or doc.company != request.company
	):
		frappe.throw(
			_("Commercial follow-up must reference one approved same-company customer return source.")
		)
	prior = doc.get_doc_before_save()
	if doc.docstatus == 1:
		selected = next(
			row for row in request.source_documents if (row.document_type, row.source_document) == key
		)
		allowed = {
			"Sales Order": ("Replacement",),
			"Payment Entry": ("Refund",),
			"Sales Invoice": ("Credit Customer", "Refund"),
		}
		if selected.get("commercial_resolution") not in allowed[doc.doctype]:
			frappe.throw(
				_("Choose this commercial decision for the original source before submitting its follow-up.")
			)
	if prior and any(
		prior.get(field) != doc.get(field)
		for field in (
			"vuna_return_request",
			"vuna_return_source_type",
			"vuna_return_source",
			"vuna_return_credit_note",
			"vuna_return_purpose",
		)
	):
		frappe.throw(_("Saved commercial follow-up provenance cannot change."))
	if not source_complete(request, key):
		frappe.throw(_("The source's approved goods must be received before commercial follow-up."))
	if doc.doctype == "Payment Entry":
		_validate_refund(doc, request, key)
		return
	if doc.customer != request.customer:
		frappe.throw(_("Commercial follow-up must retain the Return Request customer."))
	if doc.doctype == "Sales Order":
		_validate_replacement(doc, request, key)
		return
	if doc.doctype != "Sales Invoice" or not doc.is_return or doc.update_stock or doc.is_pos or doc.payments:
		frappe.throw(
			_("Use a credit-only return invoice without POS payments; physical stock is already received.")
		)
	physical = {
		target.name: target
		for target in linked_documents(request)
		if target.doctype == "Delivery Note"
		and target.docstatus == 1
		and receipt_source_key(request, target) == key
	}
	totals = defaultdict(float)
	from vuna_transport.services.execution.return_service import RETURN_SALES_ITEM_COMMERCIAL_FIELDS
	from vuna_transport.services.execution.return_uom_service import copy_return_commercial_terms

	for row in doc.items:
		target = physical.get(row.get("delivery_note"))
		original = (
			next((item for item in target.items if item.name == row.get("dn_detail")), None)
			if target
			else None
		)
		if (
			not original
			or row.item_code != original.item_code
			or row.uom != original.uom
			or flt(row.conversion_factor) != flt(original.conversion_factor)
			or flt(row.qty) >= 0
			or doc.currency != target.currency
		):
			frappe.throw(
				_(
					"Credit rows must reference physical return rows from this source, preserving currency and UOM."
				)
			)
		copy_return_commercial_terms(row, original, RETURN_SALES_ITEM_COMMERCIAL_FIELDS)
		totals[original.name] += abs(flt(row.qty) * flt(row.conversion_factor))
		detail, parent = frappe.qb.DocType("Sales Invoice Item"), frappe.qb.DocType("Sales Invoice")
		prior_stock = (
			frappe.qb.from_(detail)
			.join(parent)
			.on(parent.name == detail.parent)
			.select(detail.qty, detail.conversion_factor)
			.where(
				(parent.docstatus == 1)
				& (parent.is_return == 1)
				& (parent.name != (doc.name or ""))
				& (detail.delivery_note == target.name)
				& (detail.dn_detail == original.name)
			)
		).run(as_dict=True)
		if (
			totals[original.name]
			+ sum(abs(flt(item.qty) * flt(item.conversion_factor)) for item in prior_stock)
			> abs(flt(original.stock_qty)) + 1e-6
		):
			frappe.throw(_("Cumulative credited quantity exceeds its physical Sales Return."))


def _validate_replacement(doc, request, key):
	rows = {row.name: row for row in source_returned_rows(request, key)}
	totals = defaultdict(float)
	for row in doc.items:
		approved = rows.get(row.get("vuna_return_request_item"))
		if (
			not approved
			or row.item_code != approved.item_code
			or row.uom != approved.uom
			or flt(row.conversion_factor) != flt(approved.conversion_factor)
			or flt(row.qty) <= 0
		):
			frappe.throw(_("Replacement rows must retain approved return item references and UOMs."))
		totals[approved.name] += flt(row.qty) * flt(row.conversion_factor)
	for previous in commercial_documents(request):
		if previous.doctype == "Sales Order" and previous.docstatus == 1 and previous.name != doc.name:
			for item in previous.items:
				totals[item.get("vuna_return_request_item")] += flt(
					item.stock_qty or flt(item.qty) * flt(item.conversion_factor)
				)
	for name, amount in totals.items():
		if (
			name in rows
			and amount > flt(rows[name].requested_return_qty) * flt(rows[name].conversion_factor) + 1e-6
		):
			frappe.throw(_("Cumulative replacement quantities exceed this source's approved returns."))


def _validate_refund(doc, request, key):
	credits = {credit.name: credit for credit in source_credit_notes(request, key)}
	credit = credits.get(doc.get("vuna_return_credit_note"))
	if (
		not credit
		or doc.payment_type != "Pay"
		or doc.party_type != "Customer"
		or doc.party != request.customer
		or not doc.references
	):
		frappe.throw(_("Refunds must pay this customer against one submitted source credit note."))
	if (
		any(
			row.reference_doctype != "Sales Invoice" or row.reference_name != credit.name
			for row in doc.references
		)
		or abs(flt(doc.unallocated_amount)) > 1e-6
		or abs(flt(doc.difference_amount)) > 1e-6
	):
		frappe.throw(
			_(
				"Allocate the refund only to its source credit note, without unallocated or unexplained amounts."
			)
		)
	amount = sum(abs(flt(row.allocated_amount)) for row in doc.references)
	if amount <= 0 or amount > abs(flt(credit.outstanding_amount)) + 1e-6:
		frappe.throw(_("Refund allocation cannot exceed the source credit note's outstanding amount."))
