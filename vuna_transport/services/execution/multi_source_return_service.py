"""Source-specific return drafts and aggregate progress, without automatic posting.

Only original voucher children and reverse-linked ERPNext documents authorize
stock. Return Documents is a derived, replaceable navigation index.
"""

import math
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt

from vuna_transport.services.execution import return_service as returns
from vuna_transport.services.execution.return_reference_service import resolve_source_documents, source_keys
from vuna_transport.services.execution.return_source_items_service import SOURCE_FIELDS, _source_rows
from vuna_transport.services.execution.transfer_proof_service import stock_identities
from vuna_transport.services.shared.security_service import (
	require_doctype_permission,
	require_document_permission,
)


def is_multi_source(request):
	sources = getattr(request, "source_documents", None)
	return isinstance(sources, list | tuple) and len(sources) > 1


def uses_document_workflow(request):
	"""Receipt decisions may require several physical receipts for one sales source."""
	if request is None:
		return False
	outcomes = request.get("receipt_outcomes")
	return is_multi_source(request) or (isinstance(outcomes, list | tuple) and bool(outcomes))


def is_manual_depot_return(request):
	return (
		request.get("return_context") == "Depot"
		and not request.get("proof_of_delivery")
		and not request.get("shipment_diversion")
	)


def require_single_source_workflow(request):
	if uses_document_workflow(request):
		frappe.throw(_("Choose an individual source using Resolve a Source on this Return Request."))


def request_view(request, source, rows):
	from copy import copy

	view = copy(request)
	view.items = rows
	view.delivery_note = source.name if source.doctype == "Delivery Note" else None
	view.sales_invoice = source.name if source.doctype == "Sales Invoice" else None
	view.source_stock_entry = source.name if source.doctype == "Stock Entry" else None
	return view


def validate_approved_sources(request):
	previous = request.get_doc_before_save()
	if previous and previous.docstatus == 1:
		if any(
			previous.get(field) != request.get(field)
			for field in (
				"company",
				"customer",
				"return_context",
				"source_warehouse",
				"return_warehouse",
				"process_version",
				"pickup_address",
			)
		):
			frappe.throw(
				_("Approved return company, customer, context and warehouses cannot change after submission.")
			)
		fields = (
			"delivery_note_item",
			"sales_invoice_item",
			"stock_entry_detail",
			"batch_no",
			"serial_no",
			"requested_return_qty",
			"uom",
			"stock_uom",
			"conversion_factor",
		)
		old = {row.name: row for row in previous.items}
		if (
			source_keys(previous) != source_keys(request)
			or len(old) != len(request.items)
			or any(
				row.name not in old or any(row.get(field) != old[row.name].get(field) for field in fields)
				for row in request.items
			)
		):
			frappe.throw(
				_("Approved return sources, items, quantities and UOMs cannot change after submission.")
			)
	from vuna_transport.services.execution.return_pickup_address_service import guard_approved_addresses

	guard_approved_addresses(request)


def linked_documents(request, *, omit=None):
	"""Read live reverse links, never trust a browser-provided document table."""
	documents = []
	if request.is_new():
		return documents
	if request.get("receipt_outcomes"):
		from vuna_transport.services.execution.return_receipt_outcome_service import receipt_documents

		return receipt_documents(request, exclude=omit)
	for kind in ("Delivery Note", "Sales Invoice", "Stock Entry"):
		for name in frappe.get_all(
			kind,
			filters={"vuna_return_request": request.name, "docstatus": ["!=", 2]},
			pluck="name",
			order_by="creation asc",
		):
			if (kind, name) != omit:
				doc = frappe.get_doc(kind, name)
				if kind == "Sales Invoice" and doc.get("vuna_return_purpose") == "Credit":
					continue
				if kind == "Stock Entry" and doc.get("add_to_transit"):
					continue
				documents.append(doc)
	return documents


def posted_stock(request, *, excluding=None):
	totals = defaultdict(float)
	for doc in linked_documents(request, omit=excluding):
		if doc.docstatus != 1:
			continue
		for row in doc.items:
			if doc.doctype == "Stock Entry":
				key = row.get("vuna_return_request_item")
				if (
					row.t_warehouse != request.return_warehouse and not doc.get("vuna_transport_proof")
				) or doc.add_to_transit:
					continue
			else:
				if not doc.is_return:
					continue
				key = row.get("dn_detail" if doc.doctype == "Delivery Note" else "sales_invoice_item")
			totals[key] += abs(
				flt(row.get("transfer_qty") if doc.doctype == "Stock Entry" else row.get("stock_qty"))
			)
	return totals


def state(request):
	if request.docstatus == 0:
		expected = sum(flt(row.requested_return_qty) for row in request.items)
		return {
			"status": "Draft",
			"expected_return_qty": expected,
			"returned_qty": 0,
			"return_difference_qty": expected,
			"returned_by_item": {},
			"returned_stock_by_item": {},
			"return_docstatus": None,
			"inspection_complete": False,
			"commercial_complete": False,
		}
	depot = request.get("return_context") == "Depot"
	docs = linked_documents(request)
	totals = posted_stock(request)
	stock_by_item, returned = {}, {}
	for row in request.items:
		key = row.name if depot else row.get("delivery_note_item") or row.get("sales_invoice_item")
		stock_by_item[key] = flt(totals.get(key))
		returned[key] = stock_by_item[key] / (flt(row.conversion_factor) or 1)
	expected, received = sum(flt(row.requested_return_qty) for row in request.items), sum(returned.values())
	from vuna_transport.services.execution.return_receipt_outcome_service import totals as receipt_totals

	decisions = receipt_totals(request)
	complete = bool(expected) and all(
		flt(
			returned[row.name if depot else row.get("delivery_note_item") or row.get("sales_invoice_item")]
			- flt(row.requested_return_qty)
			+ decisions[row.name]["declined"],
			row.precision("requested_return_qty"),
		)
		>= 0
		for row in request.items
	)
	from vuna_transport.services.execution.return_followup_service import source_commercial_complete

	commercial = all(source_commercial_complete(request, row) for row in request.source_documents)
	from vuna_transport.services.execution.return_followup_service import inspection_progress

	quality = inspection_progress(request, docs)
	inspected, disposed = quality["complete"], quality["disposed"]
	status = (
		"Draft"
		if request.docstatus == 0
		else "Cancelled"
		if request.docstatus == 2
		else "Awaiting Return Submission"
		if not complete and any(doc.docstatus == 0 for doc in docs)
		else ("Awaiting Receipt" if depot else "Awaiting Sales Return")
		if not complete
		else "Awaiting Inspection"
		if not inspected
		else "Awaiting Disposition"
		if not disposed
		else ("Closed" if request.status == "Closed" else "Resolved")
		if commercial
		else "Awaiting Commercial Resolution"
	)
	return {
		"status": status,
		"expected_return_qty": expected,
		"returned_qty": received,
		"return_difference_qty": max(expected - received, 0),
		"returned_by_item": returned,
		"returned_stock_by_item": stock_by_item,
		"return_docstatus": 1 if complete else 0 if docs else None,
		"inspection_complete": inspected and complete,
		"commercial_complete": commercial,
		"accepted_by_item": quality["accepted"],
		"rejected_by_item": quality["rejected"],
	}


def refresh_document_index(request, *, persist=False, omit=None):
	# Reuse only this parent's stored child identities, never client-provided names.
	existing = {}
	if not request.is_new():
		for name in frappe.get_all(
			"Return Request Document",
			filters={
				"parent": request.name,
				"parenttype": "Return Request",
				"parentfield": "return_documents",
			},
			pluck="name",
		):
			row = frappe.get_doc("Return Request Document", name)
			existing[(row.document_type, row.document_name)] = row
	request.set("return_documents", [])
	from vuna_transport.services.execution.return_followup_service import indexed_documents

	for doc, role, key in indexed_documents(request, omit=omit):
		if doc.company != request.company:
			frappe.throw(_("A linked return document belongs to another company."))
		values = dict(
			document_type=doc.doctype,
			document_name=doc.name,
			document_role=role,
			source_document_type=key[0],
			source_document=key[1],
			document_status="Submitted" if doc.docstatus == 1 else "Draft",
		)
		row = existing.get((doc.doctype, doc.name))
		if row:
			row.update(values)
		request.append("return_documents", row or values)
	if persist:
		kept = []
		for idx, row in enumerate(request.return_documents, 1):
			row.idx, row.docstatus = idx, request.docstatus
			if row.name and frappe.db.exists("Return Request Document", row.name):
				row.db_update()
			else:
				row.name = None
				row.db_insert()
			kept.append(row.name)
		filters = {"parent": request.name, "parenttype": "Return Request", "parentfield": "return_documents"}
		if kept:
			filters["name"] = ["not in", kept]
		frappe.db.delete("Return Request Document", filters)


@frappe.whitelist(methods=["POST"])
def create_return_documents(return_request: str) -> list[dict]:
	request = frappe.get_doc("Return Request", return_request)
	require_document_permission(request, "write")
	frappe.db.get_value("Return Request", request.name, "name", for_update=True)
	request.reload()
	if (
		not (uses_document_workflow(request) or is_manual_depot_return(request))
		or request.docstatus != 1
		or request.status in ("Closed", "Cancelled", "Resolved")
	):
		frappe.throw(_("Select an active, submitted multi-source or depot Return Request."))
	sources = resolve_source_documents(request, lock=True)
	groups = _source_rows(request, sources)
	for kind in {source.doctype for source in sources}:
		require_doctype_permission(kind, "create")
	if request.return_context == "Depot":
		if not is_multi_source(request):
			from vuna_transport.services.execution.return_followup_service import collection_stock

			if collection_stock(request) is not None:
				frappe.throw(
					_(
						"Pickup work already exists. Receive its transit Stock Entry instead of moving depot stock again."
					)
				)
		from vuna_transport.services.execution.multi_return_receiving_service import create_pickup_receipts

		if (receipts := create_pickup_receipts(request)) is not None:
			refresh_document_index(request, persist=True)
			returns.recalculate_return_request(request.name)
			return [{"doctype": doc.doctype, "name": doc.name} for doc in receipts]
	posted = posted_stock(request)
	from vuna_transport.services.execution.return_followup_service import collection_stock

	collected = collection_stock(request) if request.return_context != "Depot" else None
	active = linked_documents(request)
	results = []
	# One transaction/savepoint: permission, mapping or stock errors must not
	# leave half of a multi-voucher batch behind, even for non-HTTP callers.
	frappe.db.savepoint("multi_return_creation")
	try:
		for source in sources:
			rows = groups[(source.doctype, source.name)]
			if not rows:
				continue
			drafts = [
				doc
				for doc in active
				if doc.docstatus == 0
				and doc.doctype == source.doctype
				and (
					doc.get("return_against") == source.name
					if source.doctype != "Stock Entry"
					else any(row.get("against_stock_entry") == source.name for row in doc.items)
				)
			]
			if drafts:
				for doc in drafts:
					require_document_permission(doc, "read")
					results.append({"doctype": doc.doctype, "name": doc.name})
				continue
			remaining = {
				row.name: max(
					flt(row.requested_return_qty) * flt(row.conversion_factor)
					- flt(
						posted.get(
							row.name
							if source.doctype == "Stock Entry"
							else row.get(SOURCE_FIELDS[source.doctype])
						)
					),
					0,
				)
				for row in rows
			}
			if collected is not None:
				for row in rows:
					remaining[row.name] = min(
						remaining[row.name],
						max(
							flt(collected.get(row.name))
							- flt(posted.get(row.get(SOURCE_FIELDS[source.doctype]))),
							0,
						),
					)
			from vuna_transport.services.execution.return_receipt_outcome_service import receipt_stock_limit

			for row in rows:
				limit = receipt_stock_limit(request, row)
				if limit is not None:
					remaining[row.name] = min(
						remaining[row.name],
						max(limit - flt(posted.get(row.get(SOURCE_FIELDS[source.doctype]))), 0),
					)
			if not any(remaining.values()):
				continue
			target = (
				_stock_target(request, source, rows, remaining)
				if source.doctype == "Stock Entry"
				else _sales_target(request, source, rows, remaining)
			)
			target.vuna_return_request = request.name
			target.insert()
			results.append({"doctype": target.doctype, "name": target.name})
		refresh_document_index(request, persist=True)
		if not results and collected is not None and any(flt(row.remaining_qty) > 0 for row in request.items):
			frappe.throw(
				_(
					"No collected quantity is ready for a Sales Return. Record pickup first, including any short collection."
				)
			)
		returns.recalculate_return_request(request.name)
	except Exception:
		frappe.db.rollback(save_point="multi_return_creation")
		raise
	return results


def _sales_target(request, source, rows, remaining):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	from vuna_transport.services.execution.return_uom_service import apply_sales_return_uom

	target = make_return_doc(source.doctype, source.name)
	if source.doctype == "Sales Invoice":
		# A partial return is a credit draft, not a replay of the original POS
		# payment or an automatic cash refund for the full original invoice.
		target.is_pos = 0
		target.set("payments", [])
		for field in (
			"paid_amount",
			"base_paid_amount",
			"change_amount",
			"base_change_amount",
			"write_off_amount",
			"base_write_off_amount",
		):
			target.set(field, 0)
	field = "dn_detail" if source.doctype == "Delivery Note" else "sales_invoice_item"
	approved = {row.get(SOURCE_FIELDS[source.doctype]): row for row in rows}
	originals = {row.name: row for row in source.items}
	items = []
	for row in target.items:
		item = approved.get(row.get(field))
		if not item or not remaining[item.name]:
			continue
		stock = min(
			remaining[item.name],
			returns.sales_return_stock_allowance(source.doctype, originals[row.get(field)]),
		)
		apply_sales_return_uom(row, item, returns.RETURN_SALES_ITEM_COMMERCIAL_FIELDS)
		row.qty, row.stock_qty = -stock / row.conversion_factor, -stock
		row.warehouse = request.return_warehouse
		row.batch_no, row.serial_no, row.serial_and_batch_bundle = (
			item.batch_no,
			"\n".join(
				_remaining_serials(item, original=originals[row.get(field)]).splitlines()[: int(stock)]
			),
			None,
		)
		row.use_serial_batch_fields = 1
		if stock > 0:
			items.append(row)
	target.set("items", items)
	if not items:
		frappe.throw(_("No returnable quantity remains for {0}.").format(source.name))
	return target


def _identities(row):
	return stock_identities(
		frappe._dict(
			serial_and_batch_bundle=row.get("serial_and_batch_bundle"),
			serial_no=row.get("serial_no") or "",
			batch_no=row.get("batch_no"),
			transfer_qty=abs(
				flt(
					row.get("stock_qty")
					or row.get("transfer_qty")
					or flt(row.get("qty")) * flt(row.get("conversion_factor"))
				)
			),
		)
	)


def _remaining_serials(item, *, original=None, excluding=None):
	# Posted serials cannot be offered in a second partial receipt.
	serials = set((item.get("serial_no") or "").splitlines())
	if not serials and original:
		serials = {serial for group in _identities(original).values() for serial in group["serials"]}
	if not serials:
		return ""
	used = set()
	for row in _posted_identity_rows(item, excluding=excluding):
		for group in _identities(row).values():
			used.update(group["serials"])
	return "\n".join(sorted(serials - used))


def _posted_identity_rows(item, *, excluding=None):
	kind, field, reference = ("Stock Entry Detail", "vuna_return_request_item", item.name)
	if item.get("delivery_note_item"):
		kind, field, reference = "Delivery Note Item", "dn_detail", item.delivery_note_item
	elif item.get("sales_invoice_item"):
		kind, field, reference = "Sales Invoice Item", "sales_invoice_item", item.sales_invoice_item
	filters = {field: reference, "docstatus": 1}
	if excluding:
		filters["parent"] = ["!=", excluding]
	return frappe.get_all(
		kind,
		filters=filters,
		fields=[
			"serial_no",
			"serial_and_batch_bundle",
			"batch_no",
			"transfer_qty" if kind == "Stock Entry Detail" else "stock_qty",
		],
	)


def _stock_target(request, source, rows, remaining):
	target = frappe.new_doc("Stock Entry")
	target.update(
		dict(
			company=request.company,
			purpose="Material Transfer",
			stock_entry_type="Material Transfer",
			from_warehouse=request.source_warehouse,
			to_warehouse=request.return_warehouse,
		)
	)
	for item in rows:
		stock = remaining[item.name]
		if stock <= 0:
			continue
		target.append(
			"items",
			{
				"item_code": item.item_code,
				"qty": stock / item.conversion_factor,
				"uom": item.uom,
				"stock_uom": item.stock_uom,
				"conversion_factor": item.conversion_factor,
				"s_warehouse": request.source_warehouse,
				"t_warehouse": request.return_warehouse,
				"against_stock_entry": source.name,
				"ste_detail": item.stock_entry_detail,
				"vuna_return_request_item": item.name,
				"batch_no": item.batch_no,
				"serial_no": _remaining_serials(item),
				"use_serial_batch_fields": 1,
			},
		)
	return target


def validate_target(doc, request):
	"""Validate one voucher against its own source and all prior partial receipts."""
	if doc.doctype in ("Sales Order", "Payment Entry") or (
		doc.doctype == "Sales Invoice" and doc.get("vuna_return_purpose") == "Credit"
	):
		from vuna_transport.services.execution.return_followup_service import validate_commercial_document

		return validate_commercial_document(doc, request)
	require_document_permission(request, "read")
	frappe.db.get_value("Return Request", request.name, "name", for_update=True)
	if request.get("receipt_outcomes"):
		# Reload under the same lock used by receipt decisions, avoiding stale allowances.
		request.reload()
		from vuna_transport.services.execution.return_receipt_outcome_service import validate_receipt_document

		validate_receipt_document(doc, request)
	if request.docstatus != 1 or request.company != doc.company:
		frappe.throw(_("Return documents require a submitted same-company Return Request."))
	if doc.doctype == "Stock Entry" and doc.get("outgoing_stock_entry"):
		from vuna_transport.services.execution.multi_return_receiving_service import validate_transit_receipt

		return validate_transit_receipt(doc, request)
	sources = resolve_source_documents(request, lock=True)
	groups = _source_rows(request, sources)
	if doc.doctype != "Stock Entry" and (
		not doc.is_return
		or doc.customer != request.customer
		or (doc.doctype == "Sales Invoice" and not doc.update_stock)
	):
		frappe.throw(_("Use a stock-updating return document for the Return Request customer."))
	if doc.doctype == "Stock Entry" and (
		request.return_context != "Depot"
		or doc.purpose != "Material Transfer"
		or doc.add_to_transit
		or doc.outgoing_stock_entry
	):
		frappe.throw(_("Depot returns require an ordinary receiving Material Transfer."))
	if doc.doctype == "Stock Entry":
		from vuna_transport.services.execution.return_followup_service import collection_stock

		if collection_stock(request) is not None:
			frappe.throw(
				_(
					"Pickup work already exists. Receive its transit Stock Entry instead of moving depot stock again."
				)
			)
	keys = {(source.doctype, source.name): source for source in sources}
	key = (doc.doctype, doc.get("return_against"))
	if doc.doctype == "Stock Entry":
		names = {row.get("against_stock_entry") for row in doc.items}
		key = ("Stock Entry", next(iter(names))) if len(names) == 1 else None
	if key not in keys:
		frappe.throw(_("Each return document must reference exactly one selected source."))
	rows = groups[key]
	view = request_view(request, keys[key], rows)
	originals = {row.name: row for row in keys[key].items}
	if doc.doctype == "Delivery Note":
		returns._map_split_sales_return_rows(view, doc)
	elif doc.doctype == "Sales Invoice":
		returns._map_split_credit_note_rows(view, doc)
	by_ref = {
		row.name if doc.doctype == "Stock Entry" else row.get(SOURCE_FIELDS[doc.doctype]): row for row in rows
	}
	posted = posted_stock(request, excluding=(doc.doctype, doc.name))
	from vuna_transport.services.execution.return_followup_service import collection_stock

	collected = collection_stock(request) if doc.doctype != "Stock Entry" else None
	used, serials = defaultdict(float), set()
	batch_totals = defaultdict(float)
	for row in doc.items:
		ref = (
			row.get("vuna_return_request_item")
			if doc.doctype == "Stock Entry"
			else row.get("dn_detail" if doc.doctype == "Delivery Note" else "sales_invoice_item")
		)
		item = by_ref.get(ref)
		if (
			not item
			or row.item_code != item.item_code
			or row.uom != item.uom
			or row.stock_uom != item.stock_uom
			or flt(row.conversion_factor) != flt(item.conversion_factor)
		):
			frappe.throw(_("Return rows must preserve their approved source item and UOM."))
		if (
			row.get("t_warehouse") != request.return_warehouse
			if doc.doctype == "Stock Entry"
			else row.warehouse != request.return_warehouse
		):
			frappe.throw(_("Returned goods must enter the approved Return Warehouse."))
		qty = flt(row.qty)
		if not math.isfinite(qty) or (qty <= 0 if doc.doctype == "Stock Entry" else qty >= 0):
			frappe.throw(_("Enter a valid positive transfer quantity or negative sales return quantity."))
		stock = abs(qty * flt(item.conversion_factor))
		if doc.doctype == "Stock Entry":
			if row.s_warehouse != request.source_warehouse or row.ste_detail != item.stock_entry_detail:
				frappe.throw(_("Depot returns must preserve the original receipt row and pickup warehouse."))
			identities = _identities(row)
			if set(identities) != {item.batch_no or ""}:
				frappe.throw(_("Return batches must match the approved receipt."))
			chosen = {serial for group in identities.values() for serial in group["serials"]}
			if serials.intersection(chosen) or not chosen.issubset(
				set(_remaining_serials(item, excluding=doc.name).splitlines())
			):
				frappe.throw(_("Return serial numbers must be approved and cannot be received twice."))
			serials.update(chosen)
		else:
			original = originals[item.get(SOURCE_FIELDS[doc.doctype])]
			allowed, actual = _identities(original), _identities(row)
			if item.batch_no:
				allowed = {batch: group for batch, group in allowed.items() if batch == item.batch_no}
			chosen = [serial for group in actual.values() for serial in group["serials"]]
			tracking_pending = (
				doc.docstatus == 0
				and not row.get("serial_and_batch_bundle")
				and not row.get("batch_no")
				and not row.get("serial_no")
			)
			if not tracking_pending and (
				not set(actual).issubset(allowed)
				or len(chosen) != len(set(chosen))
				or serials.intersection(chosen)
				or not set(chosen).issubset(
					set(_remaining_serials(item, original=original, excluding=doc.name).splitlines())
				)
			):
				frappe.throw(
					_(
						"Return batch and serial identities must match the original delivery and cannot be received twice."
					)
				)
			serials.update(chosen)
			if not tracking_pending:
				prior_batches = defaultdict(float)
				for prior in _posted_identity_rows(item, excluding=doc.name):
					for batch, group in _identities(prior).items():
						prior_batches[batch] += group["stock_qty"]
				for batch, group in actual.items():
					batch_totals[(ref, batch)] += group["stock_qty"]
					if (
						flt(
							batch_totals[(ref, batch)] + prior_batches[batch] - allowed[batch]["stock_qty"],
							row.precision("qty"),
						)
						> 0
					):
						frappe.throw(
							_("Cumulative batch returns exceed the quantity on the original delivery.")
						)
		used[ref] += stock
		if collected is not None and used[ref] + flt(posted.get(ref)) > flt(collected.get(item.name)) + 1e-6:
			frappe.throw(
				_("Sales Return quantity exceeds the goods actually collected for this source item.")
			)
		if (
			flt(
				used[ref]
				+ flt(posted.get(ref))
				- flt(item.requested_return_qty) * flt(item.conversion_factor),
				row.precision("qty"),
			)
			> 0
		):
			frappe.throw(
				_("Cumulative returned quantity exceeds the approved quantity for {0}.").format(
					item.item_code
				)
			)


def validate_linked_document(doc, method=None):
	previous = doc.get_doc_before_save()
	if (
		previous
		and previous.get("vuna_return_request")
		and previous.get("vuna_return_request") != doc.get("vuna_return_request")
	):
		original_request = frappe.get_doc("Return Request", previous.vuna_return_request)
		if uses_document_workflow(original_request) or is_manual_depot_return(original_request):
			frappe.throw(_("The Return Request link cannot change on a saved return document."))
	name = doc.get("vuna_return_request") or (previous.get("vuna_return_request") if previous else None)
	if not name:
		return
	request = frappe.get_doc("Return Request", name)
	if not uses_document_workflow(request) and not (
		doc.doctype == "Stock Entry"
		and is_manual_depot_return(request)
		and not doc.get("outgoing_stock_entry")
		and not doc.get("add_to_transit")
	):
		return
	if previous and previous.get("vuna_return_request") != doc.get("vuna_return_request"):
		frappe.throw(_("The Return Request link cannot change on a saved return document."))
	validate_target(doc, request)


def sync_document(doc, method=None):
	name = doc.get("vuna_return_request") or (
		doc.get("return_request") if doc.doctype == "Return Inspection" else None
	)
	if not name:
		return
	request = frappe.get_doc("Return Request", name)
	if uses_document_workflow(request) or is_manual_depot_return(request):
		refresh_document_index(request, persist=True)
		returns.recalculate_return_request(request.name)


def prepare_document_removal(doc, method=None):
	name = doc.get("vuna_return_request") or (
		doc.get("return_request") if doc.doctype == "Return Inspection" else None
	)
	if not name:
		return
	if doc.doctype == "Return Inspection":
		# Navigation backlinks do not make the approved request a dependent of
		# its inspection. Real disposition Stock Entries remain cancellation guards.
		frappe.db.delete(
			"Return Request Document",
			{
				"parent": name,
				"parenttype": "Return Request",
				"document_type": doc.doctype,
				"document_name": doc.name,
			},
		)
	request = frappe.get_doc("Return Request", name)
	if not (uses_document_workflow(request) or is_manual_depot_return(request)):
		return
	frappe.db.get_value("Return Request", name, "name", for_update=True)
	field = (
		"sales_return"
		if doc.doctype == "Delivery Note"
		else "receiving_stock_entry"
		if doc.doctype == "Stock Entry"
		else "sales_return_invoice"
		if doc.doctype == "Sales Invoice" and doc.get("update_stock")
		else None
	)
	if field:
		from vuna_transport.services.execution.return_followup_service import (
			commercial_documents,
			receipt_source_key,
		)

		key = receipt_source_key(request, doc)
		if any(
			(target.get("vuna_return_source_type"), target.get("vuna_return_source")) == key
			for target in commercial_documents(request)
		):
			frappe.throw(
				_(
					"Cancel or delete this source's commercial follow-up before cancelling its physical receipt."
				)
			)
	if field and frappe.db.exists("Return Inspection", {field: doc.name, "docstatus": ["!=", 2]}):
		frappe.throw(
			_("Cancel and delete the linked Return Inspection before removing its receiving document.")
		)
	# Derived navigation links must not block cancelling/deleting the voucher.
	refresh_document_index(request, persist=True, omit=(doc.doctype, doc.name))


def guard_request_cancellation(request):
	from vuna_transport.services.execution.return_followup_service import indexed_documents

	if indexed_documents(request):
		frappe.throw(_("Cancel or delete all linked return documents before cancelling this Return Request."))
