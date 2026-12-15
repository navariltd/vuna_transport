"""Close unfulfilled sales demand without abandoning committed transport work."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt, get_link_to_form

EPSILON = 1e-6


def undispatched_loads(graph):
	"""Reconcile each load row in stock units; another row's surplus cannot cover it."""
	departed_notes = {
		row.delivery_note
		for row in graph["trips"]
		if row.docstatus == 1 and (row.vuna_actual_start or row.vuna_actual_completion)
	}
	proved_rows = {row.delivery_note_item for row in graph["proofs"]}
	loads = {row.name: row for row in graph["loads"]}
	executed = defaultdict(float)
	for note in graph["notes"]:
		if note.docstatus != 1 or not (load := loads.get(note.vuna_delivery_load_order)):
			continue
		completed_direct = (
			load.docstatus == 1
			and load.status in ("Completed", "Completed with Exceptions")
			and load.delivery_method
			and frappe.db.get_value("Delivery Method", load.delivery_method, "requires_delivery_trip") == 0
		)
		if (
			note.vuna_dispatch_status == "Dispatched"
			or note.document in departed_notes
			or note.name in proved_rows
			or completed_direct
		):
			executed[load.name] += max(flt(note.stock_qty), 0)
	blocked = {}
	for row in loads.values():
		quantity = flt(row.allocated_stock_qty) or flt(row.allocated_quantity) * (
			flt(row.conversion_factor) or 1
		)
		# A draft remains a reservation even if a stale backlink references its row.
		if quantity - (executed[row.name] if row.docstatus == 1 else 0) > EPSILON:
			blocked[row.document] = row.active_vehicle_allocation
	return blocked


def guard_status_change(doc, method=None):
	"""Both normal saves and ERPNext's direct db_set Close/Re-open path enter here."""
	if doc.docstatus != 1:
		return
	previous = frappe.db.get_value("Sales Order", doc.name, "status", for_update=True)
	doc.flags.vuna_transport_reopening = previous == "Closed" and doc.status != "Closed"
	if doc.status != "Closed" or previous == "Closed":
		return
	from vuna_transport.services.planning.source_transport_progress_service import _graph

	blocked = undispatched_loads(_graph(doc))
	if blocked:
		references = []
		for name, allocation in sorted(blocked.items()):
			link = get_link_to_form("Transport Load", name)
			if allocation:
				link += " ({0})".format(get_link_to_form("Vehicle Allocation", allocation))
			references.append(link)
		frappe.throw(
			_(
				"Release the undispatched quantities from these Transport Loads before closing Sales Order {0}: {1}. "
				"Cancel or adjust their allocations explicitly; dispatched deliveries are not cancelled."
			).format(get_link_to_form("Sales Order", doc.name), ", ".join(references)),
			title=_("Transport Work Still Committed"),
		)


def sync_status_change(doc, method=None):
	"""Status-only refresh: never cancel loads, remove allocations, or change stock."""
	if doc.docstatus != 1 or not (doc.status == "Closed" or doc.flags.get("vuna_transport_reopening")):
		return
	from vuna_transport.services.planning.demand_lifecycle_service import sync_demand_allocations

	names = frappe.get_all(
		"Transport Demand",
		filters={
			"source_document_type": "Sales Order",
			"source_document": doc.name,
			"company": doc.company,
			"docstatus": 1,
		},
		pluck="name",
	)
	if doc.flags.get("vuna_transport_reopening"):
		from vuna_transport.services.demand.sales_transport_demand_service import refresh_sales_demands

		# Re-read live order and posted quantities, rather than reopening a stale balance.
		refresh_sales_demands(doc)
		names = []
	if frappe.db.exists("DocType", "Delivery Order"):
		from vuna_transport.services.demand.delivery_order_service import (
			sync_delivery_order_status_from_sales_order,
		)
		from vuna_transport.services.execution.pod_service import recompute_delivery_order_status
		from vuna_transport.services.planning.load_validation_service import sync_delivery_order_allocations

		orders = frappe.get_all(
			"Delivery Order",
			filters={"sales_order": doc.name, "company": doc.company, "docstatus": 1},
			pluck="name",
		)
		if orders:
			sync_delivery_order_allocations(orders)
			for name in orders:
				recompute_delivery_order_status(name)
				sync_delivery_order_status_from_sales_order(frappe.get_doc("Delivery Order", name), doc)
			names.extend(
				frappe.get_all(
					"Transport Demand",
					filters={
						"source_document_type": "Delivery Order",
						"source_document": ["in", orders],
						"company": doc.company,
						"docstatus": 1,
					},
					pluck="name",
				)
			)
	sync_demand_allocations(names)
	doc.flags.vuna_transport_reopening = False
