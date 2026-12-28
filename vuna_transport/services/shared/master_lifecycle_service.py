"""Prevent retiring operational masters while preserving historical evidence."""

from html import escape

import frappe
from frappe import _
from frappe.utils import cint


def _blocked(master, kind, name, *, cost_structure=False):
	message = (
		_(
			"{0} is still referenced by {1} {2}. Remove this dependency before cancellation or deletion, or disable the structure to retire it without changing history."
		)
		if cost_structure
		else _("{0} is still used by {1} {2}. Finish the work or remove/reassign this reference first.")
	)
	frappe.throw(message.format(escape(master), _(kind), escape(name)))


def _reference(doctype, fields, value, *, closed=None, filters=None):
	criteria = {"docstatus": ["!=", 2], **(filters or {})}
	if closed:
		criteria["status"] = ["not in", closed]
	return frappe.get_all(
		doctype,
		filters=criteria,
		or_filters={field: value for field in fields},
		pluck="name",
		limit_page_length=1,
	)


def _inspection_pending(name):
	from vuna_transport.services.execution.inspection_transfer_service import is_disposed

	inspection = frappe.get_doc("Return Inspection", name)
	return inspection.docstatus == 0 or not is_disposed(inspection)


def guard_warehouse_change(doc, method=None):
	previous = doc.get_doc_before_save()
	if not previous:
		return
	# Clearing the legacy link is allowed; it does not move stock or retire the
	# warehouse. Keep the stock/trip safeguards when assigning a different vehicle.
	if previous.get("vehicle") and doc.get("vehicle") and previous.vehicle != doc.vehicle:
		from vuna_transport.services.execution.vehicle_inventory_service import _has_stock

		if _has_stock(doc.name):
			_blocked(doc.name, "Vehicle", previous.vehicle)
		if names := frappe.get_all(
			"Delivery Trip",
			filters={"docstatus": 1, "status": ["not in", ["Completed", "Cancelled"]]},
			or_filters={"vehicle": previous.vehicle, "vuna_current_vehicle": previous.vehicle},
			pluck="name",
			limit_page_length=1,
		):
			_blocked(doc.name, "Delivery Trip", names[0])
	retiring = (
		(cint(doc.disabled) and not cint(previous.disabled))
		or (cint(doc.is_group) and not cint(previous.is_group))
		or doc.company != previous.company
		or (
			doc.warehouse_type != previous.warehouse_type
			and "Transit" in (doc.warehouse_type, previous.warehouse_type)
		)
	)
	if retiring:
		guard_warehouse_removal(doc)


def guard_warehouse_removal(doc, method=None):
	from vuna_transport.services.execution.vehicle_inventory_service import WAREHOUSE_FIELD

	for field in ("vuna_default_transit_warehouse", "vuna_default_return_warehouse"):
		if frappe.get_meta("Company").has_field(field):
			companies = frappe.get_all(
				"Company", filters={field: doc.name}, pluck="name", limit_page_length=1
			)
			if companies:
				_blocked(doc.name, "Company", companies[0])
	for field in ("default_transit_warehouse", "default_return_warehouse"):
		if (
			not frappe.get_meta("Company").has_field("vuna_default_transit_warehouse")
			and frappe.get_meta("Transport Settings").has_field(field)
			and frappe.db.get_single_value("Transport Settings", field, cache=False) == doc.name
		):
			_blocked(
				doc.name, "Transport Settings", frappe.get_meta("Transport Settings").get_field(field).label
			)
	if frappe.get_meta("Vehicle").has_field(WAREHOUSE_FIELD):
		if names := frappe.get_all(
			"Vehicle", filters={WAREHOUSE_FIELD: doc.name}, pluck="name", limit_page_length=1
		):
			_blocked(doc.name, "Vehicle", names[0])
	if doc.get("vehicle"):
		_blocked(doc.name, "Vehicle", doc.vehicle)
	previous = doc.get_doc_before_save()
	if previous and previous.get("vehicle"):
		if names := frappe.get_all(
			"Delivery Trip",
			filters={"docstatus": 1, "status": ["not in", ["Completed", "Cancelled"]]},
			or_filters={"vehicle": previous.vehicle, "vuna_current_vehicle": previous.vehicle},
			pluck="name",
			limit_page_length=1,
		):
			_blocked(doc.name, "Delivery Trip", names[0])
	for kind, fields, closed in (
		("Transport Handover", ("hub_warehouse",), ("Redispatched", "Cancelled")),
		("Transport Load", ("source_warehouse",), ("Completed", "Completed with Exceptions", "Cancelled")),
		(
			"Transport Demand",
			("source_warehouse", "destination_warehouse"),
			("Delivered", "Closed", "Cancelled"),
		),
		(
			"Return Request",
			("source_warehouse", "return_warehouse", "rejecting_warehouse"),
			("Resolved", "Closed", "Cancelled"),
		),
	):
		if names := _reference(kind, fields, doc.name, closed=closed):
			_blocked(doc.name, kind, names[0])
	# The approval warehouse on a diverted shipment is historical after handover.
	# Its effective execution warehouse, not that old snapshot, is the live dependency.
	diversion = frappe.qb.DocType("Shipment Diversion")
	handover = frappe.qb.DocType("Shipment Diversion Reallocation")
	from frappe.query_builder.functions import Coalesce

	if names := (
		frappe.qb.from_(diversion)
		.left_join(handover)
		.on(handover.name == diversion.execution_reallocation)
		.select(diversion.name)
		.where(
			(diversion.docstatus != 2)
			& diversion.status.notin(["Completed", "Cancelled"])
			& (
				(diversion.destination_warehouse == doc.name)
				| (Coalesce(handover.to_vehicle_warehouse, diversion.vehicle_warehouse) == doc.name)
			)
		)
		.limit(1)
		.run(pluck=True)
	):
		_blocked(doc.name, "Shipment Diversion", names[0])
	for inspection in frappe.get_all(
		"Return Inspection",
		filters={"docstatus": ["!=", 2]},
		or_filters={
			field: doc.name for field in ("source_warehouse", "accepted_warehouse", "rejected_warehouse")
		},
		fields=["name", "stock_entry"],
	):
		if _inspection_pending(inspection.name):
			_blocked(doc.name, "Return Inspection", inspection.name)
	# Final per-row destinations can override the inspection's default warehouses.
	result = frappe.qb.DocType("Return Inspection Result")
	inspection = frappe.qb.DocType("Return Inspection")
	entry = frappe.qb.DocType("Stock Entry")
	for name in (
		frappe.qb.from_(inspection)
		.join(result)
		.on((result.parent == inspection.name) & (result.parenttype == "Return Inspection"))
		.left_join(entry)
		.on(entry.name == inspection.stock_entry)
		.select(inspection.name)
		.where(
			(inspection.docstatus != 2)
			& (result.target_warehouse == doc.name)
			& (entry.docstatus.isnull() | (entry.docstatus != 1))
		)
		.run(pluck=True)
	):
		if _inspection_pending(name):
			_blocked(doc.name, "Return Inspection", name)
	for kind, child, fields in (
		("Stock Entry", "Stock Entry Detail", ("s_warehouse", "t_warehouse")),
		("Delivery Note", "Delivery Note Item", ("warehouse",)),
		("Purchase Receipt", "Purchase Receipt Item", ("warehouse", "rejected_warehouse")),
	):
		if names := frappe.get_all(
			child,
			filters={"docstatus": 0, "parenttype": kind},
			or_filters={field: doc.name for field in fields},
			pluck="parent",
			limit_page_length=1,
		):
			_blocked(doc.name, kind, names[0])


def guard_cost_structure_removal(doc, method=None):
	if names := frappe.get_all(
		"Vehicle", filters={"vuna_transport_cost_structure": doc.name}, pluck="name", limit_page_length=1
	):
		_blocked(doc.name, "Vehicle", names[0], cost_structure=True)
	for kind, fields in (
		("Transport Cost Structure Assignment", ("cost_structure",)),
		("Vehicle Cost Structure Change", ("previous_cost_structure", "new_cost_structure")),
		("Vehicle Allocation", ("cost_structure",)),
		("Delivery Trip", ("vuna_route_cost_structure",)),
	):
		if names := _reference(kind, fields, doc.name):
			_blocked(doc.name, kind, names[0], cost_structure=True)


def require_active_cost_structure(name, company):
	structure = frappe.db.get_value(
		"Transport Cost Structure", name, ["docstatus", "disabled", "company"], as_dict=True
	)
	if not structure or structure.docstatus != 1 or cint(structure.disabled):
		frappe.throw(
			_(
				"Transport Cost Structure {0} must be submitted and enabled for a new estimate. Select an active structure; saved cost snapshots are unchanged."
			).format(escape(str(name or "")))
		)
	if structure.company and structure.company != company:
		frappe.throw(
			_("Transport Cost Structure {0} does not belong to Company {1}.").format(
				escape(name), escape(company)
			)
		)
