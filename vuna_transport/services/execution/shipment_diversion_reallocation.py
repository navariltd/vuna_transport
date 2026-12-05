"""Explicit custody handover after a trip's allocation changes; never posts stock."""

import json
import math
from collections import defaultdict
from copy import copy
from html import escape

import frappe
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from frappe import _
from frappe.utils import cint, flt, get_datetime, now_datetime

from vuna_transport.services.execution.allocation_transfer_service import resolve_vehicle_transit_warehouse
from vuna_transport.services.execution.transfer_proof_service import stock_identities
from vuna_transport.services.execution.vehicle_inventory_service import (
	FIELD,
	TARGET_FIELD,
	dimensioned_warehouse,
)
from vuna_transport.services.shared.security_service import require_document_permission

AUDIT = "Shipment Diversion Reallocation"
RESOURCES = ("vehicle", "driver", "vehicle_warehouse")


def _manifest(doc):
	return sorted(
		[
			{
				"row": row.name,
				"item_code": row.item_code,
				"batch_no": row.get("batch_no") or "",
				"serials": sorted(get_serial_nos(row.get("serial_no") or "")),
				"stock_qty": flt(row.stock_qty),
			}
			for row in doc.items
		],
		key=lambda row: row["row"],
	)


def execution_view(doc):
	"""Keep approval fields in storage; use only a verified handover for execution."""
	if not doc.get("execution_reallocation") or doc.get("_execution_view"):
		return doc
	log = frappe.get_doc(AUDIT, doc.execution_reallocation)
	origin = doc
	if doc.get("previous_diversion"):
		from vuna_transport.services.execution.shipment_diversion_followup import root_diversion

		origin = root_diversion(doc)
	if (
		log.docstatus != 1
		or log.shipment_diversion != origin.name
		or log.company != doc.company
		or log.delivery_trip != doc.delivery_trip
		or json.loads(log.manifest) != _manifest(origin)
		or origin.get("execution_reallocation") != log.name
	):
		frappe.throw(_("The diversion handover no longer matches its approved cargo."))
	if (
		log.transfer_stock_entry
		and frappe.db.get_value("Stock Entry", log.transfer_stock_entry, "docstatus") != 1
	):
		frappe.throw(_("The vehicle handover Stock Entry must remain submitted."))
	view = copy(doc)
	view._execution_view = True
	for field in RESOURCES:
		setattr(view, "_approved_" + field, doc.get(field))
		setattr(view, field, log.get("to_" + field))
	return view


def source_context(doc, *, for_update=True, reconciling=False):
	from vuna_transport.services.execution.shipment_diversion_service import _get_shipment_diversion_context

	args = {"for_update": for_update}
	if doc.get("previous_diversion"):
		args["allow_resolved"] = True
	if doc.get("execution_reallocation") or reconciling:
		if doc.get("execution_reallocation"):
			execution_view(doc)
		args["resource_snapshot"] = {field: doc.get(field) for field in RESOURCES}
	return _get_shipment_diversion_context(doc.return_request, **args)


def _read(name, *, lock=False):
	from vuna_transport.services.execution.shipment_diversion_service import _lock_diversion_source

	doc = frappe.get_doc("Shipment Diversion", name)
	require_document_permission(doc, "write")
	if lock:
		_lock_diversion_source(doc.return_request)
		doc = frappe.get_doc("Shipment Diversion", name, for_update=True)
	if (
		doc.docstatus != 1
		or doc.get("execution_task")
		or doc.status in ("Completed", "Needs Review", "Cancelled")
	):
		frappe.throw(_("Only an approved diversion without a trip assignment can be reconciled."))
	if doc.get("previous_diversion"):
		frappe.throw(_("Reconcile the original diversion before creating a follow-up diversion."))
	return doc


def _replacement(doc, *, lock=False):
	trip = frappe.get_doc("Delivery Trip", doc.delivery_trip, for_update=lock)
	require_document_permission(trip, "write")
	if trip.docstatus != 1 or trip.status == "Cancelled" or trip.company != doc.company:
		frappe.throw(_("Select a submitted original trip in the diversion company."))
	name = trip.get("vuna_current_vehicle_allocation") or trip.get("vuna_vehicle_allocation")
	if not name:
		frappe.throw(_("The original trip has no replacement allocation."))
	allocation = frappe.get_doc("Vehicle Allocation", name, for_update=lock)
	require_document_permission(allocation, "read")
	if (
		allocation.docstatus != 1
		or allocation.company != doc.company
		or allocation.status in ("Cancelled", "Replaced", "Completed")
		or allocation.vehicle != (trip.get("vuna_current_vehicle") or trip.vehicle)
		or allocation.driver != (trip.get("vuna_current_driver") or trip.driver)
		or not allocation.driver
	):
		frappe.throw(_("The replacement allocation must match the trip's current vehicle and driver."))
	before = execution_view(doc)
	ancestor = allocation
	seen = set()
	found = False
	while ancestor.get("replacement_of") and ancestor.name not in seen and len(seen) < 100:
		seen.add(ancestor.name)
		ancestor = frappe.get_doc("Vehicle Allocation", ancestor.replacement_of)
		if ancestor.company != doc.company or ancestor.docstatus != 1:
			break
		if doc.get("execution_reallocation"):
			previous = frappe.get_doc(AUDIT, doc.execution_reallocation)
			found = ancestor.name == previous.to_allocation
		else:
			found = ancestor.vehicle == before.vehicle and ancestor.driver == before.driver
		if found:
			break
	if not found:
		frappe.throw(_("The current allocation must replace the diversion's previously approved allocation."))
	warehouse = resolve_vehicle_transit_warehouse(allocation)
	if (before.vehicle, before.driver, before.vehicle_warehouse) == (
		allocation.vehicle,
		allocation.driver,
		warehouse,
	):
		frappe.throw(_("This diversion already uses the trip's current vehicle and driver."))
	return trip, allocation, ancestor, before, warehouse


def _movement_required(before, warehouse, vehicle):
	return warehouse != before.vehicle_warehouse or (
		vehicle != before.vehicle and dimensioned_warehouse(warehouse)
	)


def _check_documents(doc, warehouse, vehicle=None):
	from vuna_transport.services.execution.shipment_diversion_documents import existing_document

	if frappe.db.exists("Shipment Diversion", {"previous_diversion": doc.name, "docstatus": ["!=", 2]}):
		frappe.throw(_("Resolve the active follow-up diversion before reconciling this cargo."))
	before = execution_view(doc)
	if not _movement_required(before, warehouse, vehicle or before.vehicle):
		return
	for kind in ("Delivery Note", "Stock Entry", "Sales Order"):
		if kind == "Sales Order" and doc.get("use_existing_sales_order"):
			continue
		if existing_document(doc, kind):
			frappe.throw(
				_(
					"Cancel or delete the onward {0} using the old vehicle stock before reconciling. Recreate it afterwards."
				).format(kind)
			)


@frappe.whitelist()
def get_reallocation_context(shipment_diversion: str) -> dict:
	doc = _read(shipment_diversion)
	_trip, allocation, _ancestor, before, warehouse = _replacement(doc)
	_check_documents(doc, warehouse, allocation.vehicle)
	return {
		"from_vehicle": before.vehicle,
		"from_driver": before.driver,
		"from_warehouse": before.vehicle_warehouse,
		"to_vehicle": allocation.vehicle,
		"to_driver": allocation.driver,
		"to_warehouse": warehouse,
		"allocation": allocation.name,
		"transfer_required": _movement_required(before, warehouse, allocation.vehicle),
		"modified": str(doc.modified),
	}


def _quantities(manifest):
	quantities, serials = defaultdict(float), defaultdict(set)
	for row in manifest:
		key = (row["item_code"], row["batch_no"])
		quantity = flt(row["stock_qty"])
		if not math.isfinite(quantity) or quantity <= 0:
			frappe.throw(_("The approved diversion must contain positive finite stock quantities."))
		if serials[key].intersection(row["serials"]):
			frappe.throw(_("A serial number cannot occur twice in diverted cargo."))
		quantities[key] += quantity
		serials[key].update(row["serials"])
	return quantities, serials


def _check_transfer(entry, doc, before, warehouse, receipt, vehicle=None):
	require_document_permission(entry, "read")
	if (
		entry.docstatus != 1
		or entry.company != doc.company
		or entry.purpose != "Material Transfer"
		or cint(entry.get("add_to_transit"))
		or entry.get("outgoing_stock_entry")
		or get_datetime(f"{entry.posting_date} {entry.posting_time or '00:00:00'}")
		< get_datetime(f"{receipt.posting_date} {receipt.posting_time or '00:00:00'}")
	):
		frappe.throw(_("Use a submitted direct Material Transfer posted after the vehicle Sales Return."))
	available, serials = defaultdict(float), defaultdict(set)
	for row in entry.items:
		if row.s_warehouse != before.vehicle_warehouse or row.t_warehouse != warehouse:
			continue
		if dimensioned_warehouse(before.vehicle_warehouse) and row.get(FIELD) != before.vehicle:
			continue
		if dimensioned_warehouse(warehouse) and row.get(TARGET_FIELD) != vehicle:
			continue
		for batch, identity in stock_identities(row).items():
			key = (row.item_code, batch or "")
			available[key] += flt(identity["stock_qty"])
			serials[key].update(identity["serials"])
	# Locking the transfer serializes reservations by different diversions.
	for name in frappe.get_all(
		AUDIT, filters={"transfer_stock_entry": entry.name, "docstatus": 1}, pluck="name"
	):
		used, used_serials = _quantities(json.loads(frappe.db.get_value(AUDIT, name, "manifest")))
		for key, qty in used.items():
			available[key] -= qty
			serials[key].difference_update(used_serials[key])
	needed, needed_serials = _quantities(_manifest(doc))
	for key, qty in needed.items():
		if available[key] + 1e-6 < qty or not needed_serials[key].issubset(serials[key]):
			frappe.throw(
				_("The transfer does not cover the diversion's unreserved quantities, batches and serials.")
			)


@frappe.whitelist(methods=["POST"])
def reconcile_reallocation(
	shipment_diversion: str,
	allocation: str,
	modified: str,
	reason: str,
	custody_confirmed: bool = False,
	transfer_stock_entry: str | None = None,
) -> str:
	from vuna_transport.services.execution.shipment_diversion_documents import (
		check_vehicle_stock,
		document_context,
		posted_return,
	)

	doc = _read(shipment_diversion, lock=True)
	if str(doc.modified) != modified:
		frappe.throw(_("The diversion changed. Reopen the reconciliation dialog."))
	if not cint(custody_confirmed) or not (reason or "").strip():
		frappe.throw(_("Confirm custody on the replacement vehicle and record a handover reason."))
	trip, current, ancestor, before, warehouse = _replacement(doc, lock=True)
	if current.name != allocation:
		frappe.throw(_("The trip allocation changed. Reopen the reconciliation dialog."))
	_check_documents(doc, warehouse, current.vehicle)
	validated = document_context(doc.name, reconciling=True)
	receipt = posted_return(validated)
	if _movement_required(before, warehouse, current.vehicle):
		if not transfer_stock_entry:
			frappe.throw(_("Select the submitted transfer into the replacement vehicle warehouse."))
		entry = frappe.get_doc("Stock Entry", transfer_stock_entry, for_update=True)
		_check_transfer(entry, doc, before, warehouse, receipt, current.vehicle)
	elif transfer_stock_entry:
		frappe.throw(_("No stock transfer is needed for a driver-only handover."))
	view = copy(validated)
	view.vehicle, view.driver, view.vehicle_warehouse = current.vehicle, current.driver, warehouse
	if _movement_required(before, warehouse, current.vehicle):
		check_vehicle_stock(view)
	log = frappe.get_doc(
		{
			"doctype": AUDIT,
			"shipment_diversion": doc.name,
			"company": doc.company,
			"delivery_trip": trip.name,
			"previous_reallocation": doc.get("execution_reallocation"),
			"from_allocation": ancestor.name,
			"to_allocation": current.name,
			"from_vehicle": before.vehicle,
			"from_driver": before.driver,
			"from_vehicle_warehouse": before.vehicle_warehouse,
			"to_vehicle": current.vehicle,
			"to_driver": current.driver,
			"to_vehicle_warehouse": warehouse,
			"transfer_stock_entry": transfer_stock_entry,
			"sales_return": receipt.name,
			"reason": reason.strip(),
			"custody_confirmed": 1,
			"recorded_by": frappe.session.user,
			"recorded_on": now_datetime(),
			"manifest": json.dumps(_manifest(doc)),
		}
	)
	log.flags.reallocation_operation = True
	log.flags.ignore_permissions = True
	log.insert(ignore_permissions=True)
	log.submit()
	doc.db_set("execution_reallocation", log.name)
	doc.add_comment(
		"Info",
		_("Custody reconciled from {0} / {1} to {2} / {3}. Transfer: {4}. Reason: {5}").format(
			*[
				escape(str(value or ""))
				for value in (
					before.vehicle,
					before.driver,
					current.vehicle,
					current.driver,
					transfer_stock_entry,
					reason.strip(),
				)
			]
		),
	)
	return log.name


@frappe.whitelist(methods=["POST"])
def undo_reallocation(shipment_diversion: str, reason: str, expected_reallocation: str) -> str:
	doc = _read(shipment_diversion, lock=True)
	if doc.get("execution_reallocation") != expected_reallocation:
		frappe.throw(_("The active handover changed. Reload the diversion before undoing it."))
	if not doc.get("execution_reallocation") or not (reason or "").strip():
		frappe.throw(_("Select an active handover and give a reason for undoing it."))
	log = frappe.get_doc(AUDIT, doc.execution_reallocation, for_update=True)
	if log.shipment_diversion != doc.name or log.docstatus != 1:
		frappe.throw(_("The active handover no longer matches this diversion."))
	# No stock reversal is implied. The operator can cancel the evidence afterwards.
	from vuna_transport.services.execution.shipment_diversion_documents import existing_document

	for kind in ("Delivery Note", "Stock Entry", "Sales Order"):
		if log.from_vehicle_warehouse == log.to_vehicle_warehouse and log.from_vehicle == log.to_vehicle:
			break
		if kind == "Sales Order" and doc.get("use_existing_sales_order"):
			continue
		if existing_document(doc, kind):
			frappe.throw(_("Remove the onward {0} before undoing the handover.").format(kind))
	if frappe.db.exists("Shipment Diversion", {"previous_diversion": doc.name, "docstatus": ["!=", 2]}):
		frappe.throw(_("Remove the follow-up diversion before undoing the handover."))
	log.flags.reallocation_operation = True
	log.flags.ignore_permissions = True
	doc.db_set("execution_reallocation", log.previous_reallocation)
	log.cancel()
	doc.add_comment(
		"Info",
		_("Handover {0} undone without reversing stock: {1}").format(
			escape(log.name), escape(reason.strip())
		),
	)
	return log.name
