"""Resume draft load planning without releasing its reservations prematurely."""

import frappe
from frappe import _

from vuna_transport.services.shared.security_service import require_document_permission


def editable_load(name, company=None, lock=False):
	load = frappe.get_doc("Transport Load", name, for_update=lock)
	require_document_permission(load, "write")
	if load.docstatus != 0:
		frappe.throw(_("Only draft Transport Loads can be edited in Dispatch Planning."))
	if company and load.company != company:
		frappe.throw(_("The selected Transport Load belongs to a different company."))
	return load


def apply_edit_context(candidate, name):
	if not name:
		return candidate
	load = editable_load(name, candidate.company)
	if load.movement_type != candidate.movement_type:
		frappe.throw(_("Keep the draft load's movement type when editing its items."))
	# Validators exclude this load's own reservation, but still count every other
	# load and live source delivery. Never accept an arbitrary client exclusion.
	candidate.name = load.name
	candidate.source_warehouse = load.source_warehouse
	return candidate


@frappe.whitelist()
def get_draft_plan(transport_load: str) -> dict:
	load = editable_load(transport_load)
	from vuna_transport.services.planning.dispatch_planning_service import (
		_add_delivery_locations,
		get_delivery_order_details,
	)
	from vuna_transport.services.planning.supplier_load_service import available_items
	from vuna_transport.services.planning.transport_load_service import (
		_add_planning_stock_snapshot,
		get_transfer_load_items,
		planning_demand_context,
	)

	rows = load.delivery_orders
	native = all(row.get("transport_demand") for row in rows)
	from vuna_transport.services.planning import customer_planning_source

	if not native and customer_planning_source.doctype() != "Delivery Order":
		frappe.throw(_("Edit this historical load on its form instead of Dispatch Planning."))
	parent = "transport_demand" if native else "delivery_order"
	item = "transport_demand_item" if native else "delivery_order_item"
	names = list(dict.fromkeys(row.get(parent) for row in rows))
	if not names or None in names or len(names) > 100:
		frappe.throw(_("This load cannot be reopened in Dispatch Planning; edit it on the load form."))
	details, movement_items = [], []
	if load.movement_type == "Customer Delivery" or not native:
		for start in range(0, len(names), 50):
			details.extend(get_delivery_order_details(names[start : start + 50], transport_load=load.name))
	else:
		for name in names:
			demand = frappe.get_doc("Transport Demand", name)
			require_document_permission(demand, "read")
			values = (
				available_items(demand, exclude_load=load.name)
				if load.movement_type == "Supplier Pickup"
				else get_transfer_load_items(name, transport_load=load.name)
			)
			for value in values:
				value.update(planning_demand_context(demand))
			movement_items.extend(values)
		if load.movement_type == "Warehouse Transfer":
			_add_planning_stock_snapshot(movement_items, load.company, load.source_warehouse)
		else:
			for row in movement_items:
				row["delivery_address"] = row["source_address"]
			_add_delivery_locations(movement_items)
	return {
		"name": load.name,
		"modified": str(load.modified),
		"company": load.company,
		"source_warehouse": load.source_warehouse,
		"movement_type": load.movement_type,
		"required_vehicle_category": load.required_vehicle_category,
		"details": details,
		"movement_items": movement_items,
		"allocations": [
			{
				"delivery_order": row.get(parent),
				"delivery_order_item": row.get(item),
				"allocated_quantity": row.allocated_quantity,
			}
			for row in rows
		],
	}


@frappe.whitelist(methods=["POST"])
def save_draft_plan(
	transport_load: str,
	allocations: list | str,
	modified: str,
	vehicle_category: str | None = None,
) -> str:
	load = editable_load(transport_load, lock=True)
	if str(load.modified) != modified:
		frappe.throw(_("This Transport Load changed while you were planning. Reopen it before saving."))
	from vuna_transport.services.planning.delivery_load_service import build_delivery_load_from_allocations

	candidate = build_delivery_load_from_allocations(allocations, vehicle_category, load.source_warehouse)
	apply_edit_context(candidate, load.name)
	# Preserve the load header and child identities; document validation rebuilds
	# authoritative item data and checks live balances under the normal locks.
	existing = {
		(row.get("transport_demand_item") or row.get("delivery_order_item")): row
		for row in load.delivery_orders
	}
	load.set("delivery_orders", [])
	for row in candidate.delivery_orders:
		key = row.get("transport_demand_item") or row.get("delivery_order_item")
		values = {
			field: row.get(field)
			for field in (
				"transport_demand",
				"transport_demand_item",
				"delivery_order",
				"delivery_order_item",
				"allocated_quantity",
			)
		}
		values["idx"] = len(load.delivery_orders) + 1
		if key in existing:
			child = existing[key]
			child.update(values)
			load.append("delivery_orders", child)
		else:
			load.append("delivery_orders", values)
	load.required_vehicle_category = vehicle_category
	load.save()
	load.add_comment("Info", _("Draft items updated from Dispatch Planning."))
	return load.name
