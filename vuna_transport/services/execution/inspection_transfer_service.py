"""Partial, reserved and traceable stock disposition of inspected returns."""

import math
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt

from vuna_transport.services.shared.security_service import (
	require_doctype_permission,
	require_document_permission,
)

EPSILON = 1e-6


def _names(doc):
	return sorted({row.get("vuna_return_inspection") for row in doc.get("items") or []} - {None, ""})


def _lock(names):
	for name in sorted(set(names)):
		frappe.db.get_value("Return Inspection", name, "name", for_update=True)


def _movements(names, exclude=None, *, lock=True):
	"""Use locking reads: a waiter must see the reservation committed by its predecessor."""
	if not names:
		return []
	entry = frappe.qb.DocType("Stock Entry")
	item = frappe.qb.DocType("Stock Entry Detail")
	query = (
		frappe.qb.from_(item)
		.join(entry)
		.on((item.parent == entry.name) & (item.parenttype == "Stock Entry"))
		.select(
			item.vuna_return_inspection.as_("inspection"),
			item.vuna_return_inspection_result.as_("result_row"),
			item.transfer_qty,
			item.serial_no,
			item.serial_and_batch_bundle,
			item.t_warehouse,
			entry.name.as_("stock_entry"),
			entry.docstatus,
		)
		.where(item.vuna_return_inspection.isin(names) & (entry.docstatus < 2))
	)
	if exclude:
		query = query.where(entry.name != exclude)
	if lock:
		query = query.for_update()
	return query.run(as_dict=True)


def _serials(row):
	if row.get("serial_and_batch_bundle") and row.get("inspection_qty") is None:
		bundle = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
		return [entry.serial_no for entry in bundle.entries if entry.serial_no]
	return [value.strip() for value in (row.get("serial_no") or "").splitlines() if value.strip()]


def _balances(inspection, movements, exclude=None):
	"""Legacy one-voucher inspections reserve every result until that voucher is cancelled."""
	legacy_status = None
	if inspection.get("stock_entry") and inspection.stock_entry != exclude:
		legacy_status = frappe.db.get_value("Stock Entry", inspection.stock_entry, "docstatus")
	quantities, serials = defaultdict(lambda: [0.0, 0.0]), defaultdict(set)
	for movement in movements:
		if movement.inspection != inspection.name:
			continue
		quantities[movement.result_row][movement.docstatus] += flt(movement.transfer_qty)
		serials[movement.result_row].update(_serials(movement))
	rows = []
	for result in inspection.results:
		reserved, transferred = quantities[result.name]
		if legacy_status in (0, 1):
			reserved, transferred = (
				(flt(result.inspection_qty), 0) if legacy_status == 0 else (0, flt(result.inspection_qty))
			)
			serials[result.name].update(_serials(result))
		rows.append(
			frappe._dict(
				result_row=result.name,
				item_code=result.item_code,
				result=result.result,
				stock_uom=result.stock_uom,
				batch_no=result.batch_no,
				inspected=flt(result.inspection_qty),
				reserved=reserved,
				transferred=transferred,
				pending=max(flt(result.inspection_qty) - transferred, 0),
				available=max(flt(result.inspection_qty) - transferred - reserved, 0),
				used_serials=serials[result.name],
			)
		)
	return rows


def is_disposed(inspection):
	if inspection.get("stock_entry"):
		status = frappe.db.get_value("Stock Entry", inspection.stock_entry, "docstatus")
		if status in (0, 1):
			return status == 1
	rows = _balances(inspection, _movements([inspection.name]))
	return bool(rows) and all(row.pending <= EPSILON for row in rows)


def transfer_names(inspection):
	names = {row.stock_entry for row in _movements([inspection.name])}
	if inspection.get("stock_entry"):
		names.add(inspection.stock_entry)
	return sorted(names)


def _percentage(transferred, inspected):
	if not inspected:
		return 0
	return 100 if inspected - transferred <= EPSILON else min(100, transferred / inspected * 100)


def _saved_progress(inspection):
	"""Read the persisted snapshot; opening a form never reconciles stock."""
	return [
		frappe._dict(
			result_row=row.name,
			item_code=row.item_code,
			result=row.result,
			stock_uom=row.stock_uom,
			batch_no=row.batch_no,
			inspected=flt(row.inspection_qty),
			reserved=flt(row.get("reserved_stock_qty")),
			transferred=flt(row.get("transferred_stock_qty")),
			pending=flt(row.get("pending_transfer_stock_qty")),
			available=flt(row.get("available_transfer_stock_qty")),
			percentage=flt(row.get("transferred_percentage")),
		)
		for row in inspection.results
	]


def _progress_groups(rows):
	groups = {}
	for row in rows:
		key = (row.item_code, row.stock_uom, row.result)
		if key not in groups:
			groups[key] = frappe._dict(
				item_code=row.item_code,
				stock_uom=row.stock_uom,
				result=row.result,
				inspected=0,
				transferred=0,
				reserved=0,
				pending=0,
			)
		for field in ("inspected", "transferred", "reserved", "pending"):
			groups[key][field] += row[field]
	for group in groups.values():
		group.percentage = _percentage(group.transferred, group.inspected)
	return [groups[key] for key in sorted(groups)]


@frappe.whitelist()
def get_progress(return_inspection: str) -> dict:
	inspection = frappe.get_doc("Return Inspection", return_inspection)
	require_document_permission(inspection, "read")
	movements = _movements([inspection.name], lock=False)
	rows = _saved_progress(inspection)
	entries = {}
	for movement in movements:
		entries[movement.stock_entry] = {"name": movement.stock_entry, "docstatus": movement.docstatus}
	if inspection.get("stock_entry"):
		status = frappe.db.get_value("Stock Entry", inspection.stock_entry, "docstatus")
		if status in (0, 1):
			entries[inspection.stock_entry] = {"name": inspection.stock_entry, "docstatus": status}
	# Do not expose stock document links the reader cannot open.
	visible = [
		entry for entry in entries.values() if frappe.has_permission("Stock Entry", "read", doc=entry["name"])
	]
	return {"rows": rows, "groups": _progress_groups(rows), "entries": visible}


@frappe.whitelist(methods=["POST"])
def get_transfer_items(
	inspections: list | str, result: str | None = None, stock_entry: str | None = None
) -> list[dict]:
	"""Build standard Stock Entry rows without creating a voucher or posting stock."""
	require_doctype_permission("Stock Entry", "create")
	if isinstance(inspections, str):
		inspections = frappe.parse_json(inspections)
	if not isinstance(inspections, list) or not inspections or len(inspections) > 100:
		frappe.throw(_("Select between one and 100 Return Inspections."))
	if any(not isinstance(name, str) or not name.strip() for name in inspections):
		frappe.throw(_("Select valid Return Inspection names."))
	if result not in (None, "", "All", "Accepted", "Rejected"):
		frappe.throw(_("Select Accepted, Rejected or All."))
	company = None
	if stock_entry:
		doc = frappe.get_doc("Stock Entry", stock_entry)
		require_document_permission(doc, "write")
		if doc.docstatus != 0:
			frappe.throw(_("Use a draft Stock Entry."))
		company = doc.company
	_lock(inspections)
	movements = _movements(inspections, exclude=stock_entry, lock=True)
	items = []
	for name in sorted(set(inspections)):
		inspection = frappe.get_doc("Return Inspection", name, for_update=True)
		require_document_permission(inspection, "read")
		if inspection.docstatus != 1:
			frappe.throw(_("Submit Return Inspection {0} first.").format(name))
		if company and inspection.company != company:
			frappe.throw(_("Select Return Inspections from one company."))
		company = inspection.company
		balances = {row.result_row: row for row in _balances(inspection, movements, exclude=stock_entry)}
		for row in inspection.results:
			balance = balances[row.name]
			if balance.available <= EPSILON or (result in ("Accepted", "Rejected") and row.result != result):
				continue
			serials = [serial for serial in _serials(row) if serial not in balance.used_serials]
			items.append(
				{
					"vuna_return_inspection": name,
					"vuna_return_inspection_result": row.name,
					"item_code": row.item_code,
					"s_warehouse": inspection.source_warehouse,
					"t_warehouse": row.target_warehouse,
					"qty": balance.available,
					"transfer_qty": balance.available,
					"uom": row.stock_uom,
					"stock_uom": row.stock_uom,
					"conversion_factor": 1,
					"use_serial_batch_fields": 1,
					"batch_no": row.batch_no,
					"serial_no": "\n".join(serials),
				}
			)
	return items


def _validate_destination(inspection, result, warehouse):
	from vuna_transport.services.execution.return_v2_service import (
		_validate_rejected_warehouse,
		_validate_warehouse,
	)

	if not warehouse:
		frappe.throw(_("Select a Target Warehouse for each inspection transfer row."))
	_validate_warehouse(warehouse, inspection.company)
	if (
		warehouse == inspection.source_warehouse
		or frappe.db.get_value("Warehouse", warehouse, "warehouse_type") == "Transit"
	):
		frappe.throw(_("Select a distinct non-transit target warehouse for inspected goods."))
	if inspection.get("receiving_stock_entry"):
		if "nl_vms" in frappe.get_installed_apps() and frappe.db.get_value(
			"Warehouse", warehouse, "is_rejected_warehouse"
		):
			frappe.throw(
				_(
					"Use an ordinary holding warehouse; this rejected warehouse automatically writes off stock."
				)
			)
	elif result.result == "Rejected":
		_validate_rejected_warehouse(warehouse)


def validate_transfer(doc, method=None):
	previous = doc.get_doc_before_save()
	old_names = _names(previous) if previous else []
	names = _names(doc)
	marked = doc.get("vuna_inspection_transfer") or names
	if previous and previous.get("vuna_inspection_transfer") and not marked:
		frappe.throw(_("Inspection transfer references cannot be removed from this voucher."))
	if not marked:
		return
	doc.vuna_inspection_transfer = 1
	if doc.purpose != "Material Transfer" or doc.get("add_to_transit") or doc.get("outgoing_stock_entry"):
		frappe.throw(_("Inspection disposition must be a direct Material Transfer."))
	if not names or not doc.items:
		frappe.throw(_("Add inspected return items before saving this transfer."))
	_lock(names + old_names)
	movements = _movements(names, exclude=doc.name, lock=True)
	inspections, balances = {}, {}
	for name in names:
		inspection = frappe.get_doc("Return Inspection", name, for_update=True)
		require_document_permission(inspection, "read")
		if inspection.docstatus != 1 or inspection.company != doc.company:
			frappe.throw(_("Inspection transfers require submitted inspections from the same company."))
		inspections[name] = inspection
		balances[name] = {row.result_row: row for row in _balances(inspection, movements, exclude=doc.name)}
	quantities, used_serials = defaultdict(float), defaultdict(set)
	from vuna_transport.services.execution.transfer_proof_service import stock_identities

	for row in doc.items:
		inspection = inspections.get(row.get("vuna_return_inspection"))
		result = (
			next(
				(
					value
					for value in inspection.results
					if value.name == row.get("vuna_return_inspection_result")
				),
				None,
			)
			if inspection
			else None
		)
		if not result:
			frappe.throw(_("Each transfer row must reference a result from its Return Inspection."))
		if (
			row.item_code != result.item_code
			or row.s_warehouse != inspection.source_warehouse
			or row.stock_uom != result.stock_uom
		):
			frappe.throw(_("Inspection item, source warehouse and stock UOM must match the inspected goods."))
		_validate_destination(inspection, result, row.t_warehouse)
		qty, factor = flt(row.transfer_qty), flt(row.conversion_factor)
		if (
			not math.isfinite(qty)
			or not math.isfinite(factor)
			or qty <= 0
			or factor <= 0
			or abs(flt(row.qty) * factor - qty) > EPSILON
		):
			frappe.throw(_("Inspection transfers require positive quantities and a valid UOM conversion."))
		# Validate selected UOM against the Item, not a client-supplied factor.
		from vuna_transport.services.execution.return_uom_service import return_conversion_factor

		expected = return_conversion_factor(
			frappe._dict(
				item_code=result.item_code,
				stock_uom=result.stock_uom,
				uom=result.stock_uom,
				conversion_factor=1,
			),
			row.uom,
		)
		if not expected or abs(flt(expected) - factor) > EPSILON:
			frappe.throw(_("The transfer UOM conversion must match the Item."))
		key = (inspection.name, result.name)
		quantities[key] += qty
		balance = balances[inspection.name][result.name]
		if quantities[key] > balance.available + EPSILON:
			frappe.throw(
				_("Transfer quantity exceeds the unreserved inspection quantity for {0}.").format(
					row.item_code
				)
			)
		identities = stock_identities(row)
		if row.serial_and_batch_bundle:
			bundle = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
			if (
				bundle.item_code != row.item_code
				or bundle.company != doc.company
				or bundle.warehouse != row.s_warehouse
				or bundle.type_of_transaction != "Outward"
				or bundle.voucher_type != "Stock Entry"
				or bundle.voucher_no not in (None, "", doc.name)
			):
				frappe.throw(_("Use an outward serial/batch bundle for this transfer and inspected item."))
		if (
			set(identities) != {result.batch_no or ""}
			or abs(sum(value["stock_qty"] for value in identities.values()) - qty) > EPSILON
		):
			frappe.throw(_("Transfer batches and quantities must match the inspected lot."))
		serials = [serial for group in identities.values() for serial in group["serials"]]
		allowed = set(_serials(result))
		if (allowed and (len(serials) != len(set(serials)) or len(serials) != qty)) or set(serials) - allowed:
			frappe.throw(_("Select exactly the inspected serial numbers for the transfer quantity."))
		if set(serials) & (balance.used_serials | used_serials[key]):
			frappe.throw(_("An inspected serial number is already reserved or transferred."))
		used_serials[key].update(serials)


def guard_inspection_cancellation(inspection):
	_lock([inspection.name])
	if _movements([inspection.name], lock=True):
		frappe.throw(
			_("Cancel or delete the active inspection Stock Entries before cancelling this inspection.")
		)


def lock_transfer(doc, method=None):
	_lock(_names(doc))
	if _names(doc):
		# Request Connections are derived navigation, not stock dependencies.
		frappe.db.delete(
			"Return Request Document",
			{
				"document_type": "Stock Entry",
				"document_name": doc.name,
				"parenttype": "Return Request",
				"parentfield": "return_documents",
			},
		)


def sync_transfer(doc, method=None):
	names = _names(doc)
	# Old one-voucher inspections have only a parent backlink, not item lineage.
	names += frappe.get_all("Return Inspection", filters={"stock_entry": doc.name}, pluck="name")
	previous = doc.get_doc_before_save()
	if previous:
		names += _names(previous)
	if not names:
		return
	_lock(names)
	for name in sorted(set(names)):
		inspection = frappe.get_doc("Return Inspection", name, for_update=True)
		refresh_progress(inspection)


def refresh_progress(inspection):
	if inspection.docstatus != 1:
		return
	rows = _balances(inspection, _movements([inspection.name]))
	for result, balance in zip(inspection.results, rows, strict=True):
		values = {
			"reserved_stock_qty": balance.reserved,
			"transferred_stock_qty": balance.transferred,
			"pending_transfer_stock_qty": balance.pending,
			"available_transfer_stock_qty": balance.available,
			"transferred_percentage": _percentage(balance.transferred, balance.inspected),
		}
		result.update(values)
		frappe.db.set_value("Return Inspection Result", result.name, values, update_modified=False)
	status = (
		"Transferred"
		if rows and all(row.pending <= EPSILON for row in rows)
		else "Partially Transferred"
		if any(row.transferred > EPSILON for row in rows)
		else "Pending Transfer"
	)
	inspection.status = status
	frappe.db.set_value("Return Inspection", inspection.name, "status", status, update_modified=False)
	from vuna_transport.services.execution.return_service import recalculate_return_request

	recalculate_return_request(inspection.return_request)
