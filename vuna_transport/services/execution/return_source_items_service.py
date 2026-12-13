"""LCV-style source selection and item loading for manual return drafts.

Original voucher child links remain the authority for quantities and UOMs.
"""

from copy import copy

import frappe
from frappe import _
from frappe.utils import flt, nowdate

from vuna_transport.services.execution import return_service as returns
from vuna_transport.services.execution.manual_depot_return_service import (
	source_options,
	validate_manual_depot_return,
)
from vuna_transport.services.execution.return_reference_service import (
	resolve_source_documents,
)
from vuna_transport.services.execution.return_uom_service import return_conversion_factor
from vuna_transport.services.execution.stock_identity_service import get_single_delivery_note_item_batch
from vuna_transport.services.shared.security_service import (
	require_doctype_permission,
	require_document_permission,
)

SOURCE_FIELDS = {
	"Delivery Note": "delivery_note_item",
	"Sales Invoice": "sales_invoice_item",
	"Stock Entry": "stock_entry_detail",
}


def _is_stock_item(item_code):
	return bool(frappe.get_cached_value("Item", item_code, "is_stock_item"))


def _check_draft_access(request):
	if request.docstatus != 0 or request.get("proof_of_delivery") or request.get("shipment_diversion"):
		frappe.throw(_("Get Items is only available for manual draft returns."))
	if request.is_new():
		require_doctype_permission("Return Request", "create")
	else:
		stored = frappe.get_doc("Return Request", request.name)
		require_document_permission(stored, "write")
		if stored.docstatus != 0 or stored.get("proof_of_delivery") or stored.get("shipment_diversion"):
			frappe.throw(_("Only manual draft returns can change their source documents."))


def _source_rows(request, sources):
	"""Derive row ownership from real voucher children, never generic client links."""
	owners = {}
	for source in sources:
		field = SOURCE_FIELDS[source.doctype]
		for original in source.items:
			owners[(field, original.name)] = (source, original)
	groups = {(source.doctype, source.name): [] for source in sources}
	seen = set()
	for row in request.items:
		if row.get("source_pod_item"):
			frappe.throw(_("Manual returns cannot include proof-linked collection items."))
		links = [(field, row.get(field)) for field in SOURCE_FIELDS.values() if row.get(field)]
		if len(links) != 1 or links[0] not in owners:
			frappe.throw(
				_("Each return item must belong to one selected source document. Remove stale items first.")
			)
		source, original = owners[links[0]]
		if source.doctype in ("Delivery Note", "Sales Invoice") and not _is_stock_item(original.item_code):
			frappe.throw(_("Only stock items from the selected delivery documents can be returned."))
		key = (*links[0], (row.get("batch_no") or "") if source.doctype == "Stock Entry" else "")
		if key in seen:
			frappe.throw(
				_(
					"Each source item/batch can appear only once. Change the quantity on the existing return row."
				)
			)
		seen.add(key)
		if row.get("item_code") and row.item_code != original.item_code:
			frappe.throw(
				_("Return item {0} does not match its original source document item.").format(row.item_code)
			)
		row.source_document_type, row.source_document, row.source_item = (
			source.doctype,
			source.name,
			links[0][1],
		)
		groups[(source.doctype, source.name)].append(row)
	return groups


def _refresh_sources(request, sources):
	if not request.get("source_documents"):
		for source in sources:
			request.append(
				"source_documents", {"document_type": source.doctype, "source_document": source.name}
			)
	for row, source in zip(request.source_documents, sources, strict=True):
		row.posting_date = source.get("posting_date")
		row.customer = source.get("customer") if source.doctype != "Stock Entry" else None
		row.pickup_warehouse = request.get("source_warehouse") if source.doctype == "Stock Entry" else None
	from vuna_transport.services.execution.return_pickup_address_service import refresh_source_addresses

	refresh_source_addresses(request, sources)


def _set_legacy_source(request, sources):
	"""Keep single-source integrations working; never choose an arbitrary first voucher."""
	if len(sources) == 1:
		source = sources[0]
		field = {
			"Delivery Note": "delivery_note",
			"Sales Invoice": "sales_invoice",
			"Stock Entry": "source_stock_entry",
		}[source.doctype]
		if request.get(field) != source.name:
			for name in (
				"delivery_note",
				"sales_invoice",
				"source_stock_entry",
				"sales_order",
				"transport_demand",
				"delivery_trip",
				"delivery_address",
			):
				request.set(name, None)
		request.set(field, source.name)
	else:
		for name in (
			"delivery_note",
			"sales_invoice",
			"source_stock_entry",
			"sales_order",
			"transport_demand",
			"delivery_trip",
			"delivery_address",
		):
			request.set(name, None)


def validate_source_draft(request):
	"""Validate each source with the existing business checks, keeping its real child rows."""
	from vuna_transport.services.execution.multi_source_return_service import (
		is_multi_source,
		refresh_document_index,
		state,
		validate_approved_sources,
	)

	if request.docstatus != 0 and not is_multi_source(request):
		frappe.throw(
			_(
				"Multi-source returns can be saved as drafts only until separate downstream documents are enabled."
			)
		)
	if request.docstatus == 0:
		_check_draft_access(request)
	else:
		validate_approved_sources(request)
	from vuna_transport.services.demand.delivery_method_service import validate_source_delivery_method

	validate_source_delivery_method(request)
	sources = resolve_source_documents(request, lock=True)
	groups = _source_rows(request, sources)
	serials = set()
	for row in request.items:
		chosen = [value.strip() for value in (row.get("serial_no") or "").splitlines() if value.strip()]
		if len(chosen) != len(set(chosen)) or serials.intersection(chosen):
			frappe.throw(_("A serial number can be selected only once across all return sources."))
		serials.update(chosen)
	if request.docstatus == 1 and (not request.items or any(not rows for rows in groups.values())):
		frappe.throw(_("Include at least one return item from each selected source before submission."))
	_set_legacy_source(request, sources)
	if len(sources) == 1:
		returns.validate_return_request(request)
	else:
		request.process_version = "Custody and Inspection"
		if any(
			request.get(field)
			for field in (
				"return_stock_document",
				"credit_note",
				"replacement_sales_order",
				"refund_payment_entry",
			)
		):
			frappe.throw(
				_(
					"Use Return Documents for multi-source returns; single-document header links must stay empty."
				)
			)
		returns._validate_return_warehouse(request)
		for source in sources:
			rows = groups[(source.doctype, source.name)]
			if not rows:
				continue
			# A shallow per-voucher view preserves the actual child row objects and
			# request identity for stock reservations without mutating parent links.
			view = copy(request)
			view.items = rows
			view.delivery_note = source.name if source.doctype == "Delivery Note" else None
			view.sales_invoice = source.name if source.doctype == "Sales Invoice" else None
			view.source_stock_entry = source.name if source.doctype == "Stock Entry" else None
			if source.doctype == "Stock Entry":
				validate_manual_depot_return(view, update_state=False)
			else:
				returns._validate_items(view, source, source.doctype)
		request.status = "Draft"
		request.return_source = "Manual"
		request.initiation_date = request.get("initiation_date") or nowdate()
		request.expected_return_qty = sum(flt(row.requested_return_qty) for row in request.items)
		request.returned_qty = request.diverted_qty = 0
		request.return_difference_qty = request.expected_return_qty
		for row in request.items:
			row.received_qty = row.accepted_return_qty = row.rejected_return_qty = row.diverted_qty = 0
			row.remaining_qty = row.requested_return_qty
	_refresh_sources(request, sources)
	if len(sources) > 1:
		from vuna_transport.services.execution.return_followup_service import restore_source_decisions

		restore_source_decisions(request)
	from vuna_transport.services.execution.return_pickup_address_service import validate_pickup_locations

	validate_pickup_locations(request)
	if len(sources) > 1:
		refresh_document_index(request)
		if request.docstatus != 0:
			returns._apply_return_state(request, state(request))
	else:
		request.set("return_documents", [])


def prepare_single_source_submission(request):
	"""Check selected source membership before the legacy single-voucher submission."""
	sources = resolve_source_documents(request, lock=True)
	_source_rows(request, sources)
	_set_legacy_source(request, sources)
	_refresh_sources(request, sources)
	from vuna_transport.services.execution.return_pickup_address_service import validate_pickup_locations

	validate_pickup_locations(request)


def _default_quantity_uom(values):
	# A partial earlier return can leave, for example, one piece of a carton.
	# Default to stock units when the remaining quantity cannot be represented
	# safely at Return Request precision or in a whole-number selling UOM.
	qty, factor = flt(values.requested_return_qty), flt(values.conversion_factor)
	rounded = returns._round_return_request_qty(qty)
	whole = frappe.db.get_value("UOM", values.uom, "must_be_whole_number") == 1
	if abs((rounded - qty) * factor) > 0.000001 or (whole and qty != round(qty)):
		values.uom = values.stock_uom
		values.conversion_factor = 1
		values.requested_return_qty = qty * factor
		values.delivered_qty = flt(values.delivered_qty) * factor
	else:
		values.requested_return_qty = rounded


def _depot_reservations(request, source):
	item, parent = frappe.qb.DocType("Return Request Item"), frappe.qb.DocType("Return Request")
	return (
		frappe.qb.from_(item)
		.join(parent)
		.on(parent.name == item.parent)
		.select(
			item.stock_entry_detail,
			item.batch_no,
			item.serial_no,
			item.requested_return_qty,
			item.conversion_factor,
		)
		.where(
			(parent.docstatus != 2)
			& (parent.source_warehouse == request.source_warehouse)
			& (parent.name != (request.name or ""))
			& item.stock_entry_detail.isin([row.name for row in source.items])
		)
	).run(as_dict=True)


def _available_items(request, source):
	exclude = None if request.is_new() else request.name
	if source.doctype == "Sales Invoice" and source.get("update_stock") == 0:
		from vuna_transport.services.execution.return_reference_service import invoice_delivery_notes

		for note in invoice_delivery_notes(request, source):
			yield from _available_items(request, note)
		return
	if source.doctype == "Stock Entry":
		reserved = _depot_reservations(request, source)
		for option in source_options(source, request.source_warehouse):
			used = [
				row
				for row in reserved
				if row.stock_entry_detail == option.stock_entry_detail
				and (row.batch_no or "") == (option.batch_no or "")
			]
			stock = option.delivered_qty * option.conversion_factor - sum(
				flt(row.requested_return_qty) * (flt(row.conversion_factor) or 1) for row in used
			)
			serials = {serial for row in used for serial in (row.serial_no or "").splitlines()}
			option.serial_no = "\n".join(
				serial for serial in option.serial_no.splitlines() if serial not in serials
			)
			option.requested_return_qty = max(stock, 0) / option.conversion_factor
			if option.requested_return_qty > 0:
				yield option
		return
	for original in source.items:
		if not _is_stock_item(original.item_code):
			continue
		remaining = (
			returns.get_remaining_returnable_quantity(original.name, exclude)
			if source.doctype == "Delivery Note"
			else returns.get_remaining_returnable_sales_invoice_quantity(original.name, exclude)
		)
		if remaining <= 0:
			continue
		yield frappe._dict(
			{
				SOURCE_FIELDS[source.doctype]: original.name,
				"item_code": original.item_code,
				"item_name": original.item_name,
				"delivered_qty": abs(flt(original.qty)),
				"requested_return_qty": remaining,
				"uom": original.uom,
				"stock_uom": original.stock_uom,
				"conversion_factor": return_conversion_factor(original, original.uom),
				"batch_no": get_single_delivery_note_item_batch(original),
			}
		)


def _is_blank_item(row):
	"""Frappe creates a placeholder for mandatory tables on new forms."""
	metadata = {
		"doctype",
		"name",
		"parent",
		"parentfield",
		"parenttype",
		"idx",
		"owner",
		"creation",
		"modified",
		"modified_by",
		"docstatus",
		"__islocal",
		"__unsaved",
		"__checked",
	}
	as_dict = getattr(row, "as_dict", None)
	values = as_dict() if callable(as_dict) else vars(row)
	for field, value in values.items():
		if field in metadata:
			continue
		if field == "conversion_factor" and value in (None, "", 0, 1, "1", "1.0"):
			continue
		if value:
			return False
	return True


def populate_source_items(request):
	"""Append missing source rows; never replace user-entered quantities or reasons."""
	_check_draft_access(request)
	sources = resolve_source_documents(request)
	# Discard only untouched mandatory-table placeholders, not user-entered
	# rows or items from a source the user has since removed.
	request.set("items", [row for row in request.items if not _is_blank_item(row)])
	_source_rows(request, sources)  # Reject removed sources instead of silently deleting edits.
	seen = {
		(row.source_document_type, row.source_document, row.source_item, row.get("batch_no") or "")
		for row in request.items
	}
	added = 0
	for source in sources:
		for values in _available_items(request, source):
			_default_quantity_uom(values)
			reference = values[SOURCE_FIELDS[source.doctype]]
			key = (source.doctype, source.name, reference, values.get("batch_no") or "")
			if key in seen:
				continue
			values.update(
				source_document_type=source.doctype, source_document=source.name, source_item=reference
			)
			request.append("items", values)
			seen.add(key)
			added += 1
	_refresh_sources(request, sources)
	_set_legacy_source(request, sources)
	return added
