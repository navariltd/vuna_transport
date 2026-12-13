"""Allocate whole hub-held Delivery Notes without rebundling their loads."""

import copy

import frappe
from frappe import _
from frappe.utils import add_to_date, flt, get_datetime, now_datetime

from vuna_transport.services.execution import transport_handover_service as hub
from vuna_transport.services.execution.dispatch_guard_service import lock_document


def selected_notes(allocation):
	names = [row.delivery_note for row in allocation.get("handover_notes") or []]
	if not names or not all(names) or len(names) != len(set(names)):
		frappe.throw(_("Select each onward Delivery Note once; keep each note on one vehicle."))
	return names


def note_load_names(names):
	if not names:
		return []
	parents = frappe.get_all("Delivery Note", filters={"name": ["in", names]}, pluck="vuna_delivery_load")
	item, load_item = frappe.qb.DocType("Delivery Note Item"), frappe.qb.DocType("Transport Load Item")
	parents += (
		frappe.qb.from_(item)
		.join(load_item)
		.on(item.vuna_delivery_load_order == load_item.name)
		.select(load_item.parent)
		.where(item.parent.isin(names))
		.distinct()
		.run(pluck=True)
	)
	return sorted({name for name in parents if name})


def validate_selection(allocation):
	receipt = hub.lock_receipt(allocation.transport_handover)
	receipt.check_permission("read")
	if receipt.docstatus != 1:
		frappe.throw(_("Submit the hub receipt before allocating onward vehicles."))
	if (
		allocation.get("delivery_loads")
		or allocation.get("delivery_load")
		or allocation.get("replacement_of")
	):
		frappe.throw(
			_("Onward allocations select hub Delivery Notes, not new loads or replacement allocations.")
		)
	names = selected_notes(allocation)
	eligible = set(hub.available_notes(receipt, exclude=allocation.name))
	if not set(names).issubset(eligible):
		frappe.throw(
			_("A selected Delivery Note is held for review or already reserved by another onward allocation.")
		)
	allocation.company = receipt.company
	for row in allocation.handover_notes:
		lock_document("Delivery Note", row.delivery_note)
		note = frappe.get_doc("Delivery Note", row.delivery_note)
		note.check_permission("read")
		if note.docstatus != 1 or note.is_return or note.company != receipt.company:
			frappe.throw(
				_("Onward dispatch requires the original submitted Delivery Notes in the hub company.")
			)
		row.customer = note.customer
	return receipt


def cargo_loads(allocation):
	"""Read-only load projections restricted to the selected original DN items.

	These retain source row identities for compatibility, costing and routing,
	but never write to the original load or change its active allocation.
	"""
	receipt = frappe.get_doc("Transport Handover", allocation.transport_handover)
	receipt.check_permission("read")
	loads = {}
	for name in selected_notes(allocation):
		note = frappe.get_doc("Delivery Note", name)
		note.check_permission("read")
		for item in note.items:
			load_item = item.get("vuna_delivery_load_order")
			if not load_item:
				order_item = frappe.db.get_value(
					"Delivery Order Item",
					{"parent": note.get("vuna_delivery_order"), "sales_order_item": item.so_detail},
					"name",
				)
				load_item = (
					frappe.db.get_value(
						"Transport Load Item",
						{"parent": note.get("vuna_delivery_load"), "delivery_order_item": order_item},
						"name",
					)
					if order_item
					else None
				)
			if not load_item:
				frappe.throw(_("Delivery Note {0} has no authoritative transport item lineage.").format(name))
			source_row = frappe.get_doc("Transport Load Item", load_item)
			if source_row.parent not in loads:
				source = frappe.get_doc("Transport Load", source_row.parent)
				source.check_permission("read")
				projection = frappe.get_doc(copy.deepcopy(source.as_dict()))
				projection.set("delivery_orders", [])
				projection.source_warehouse = receipt.hub_warehouse
				for field in ("total_weight", "total_volume", "total_pallets", "total_cases", "total_crates"):
					projection.set(field, 0)
				projection.planned_departure = allocation.planned_reporting_time
				projection.planned_arrival = allocation.get("planned_completion_time")
				loads[source.name] = projection
			load = loads[source_row.parent]
			stock_qty = flt(item.stock_qty) or flt(item.qty) * (flt(item.conversion_factor) or 1)
			source_stock = flt(source_row.get("allocated_stock_qty")) or flt(
				source_row.allocated_quantity
			) * (flt(source_row.conversion_factor) or 1)
			if source_stock <= 0 or stock_qty <= 0:
				frappe.throw(_("Onward cargo must have positive, traceable stock quantities."))
			ratio = stock_qty / source_stock
			row = source_row.as_dict()
			row["allocated_quantity"] = flt(source_row.allocated_quantity) * ratio
			row["allocated_stock_qty"] = stock_qty
			row["delivery_address"] = note.shipping_address_name or source_row.delivery_address
			for field, total in (
				("weight", "total_weight"),
				("volume", "total_volume"),
				("pallets", "total_pallets"),
				("cases", "total_cases"),
				("crates", "total_crates"),
			):
				row[field] = flt(row.get(field)) * ratio
				load.set(total, flt(load.get(total)) + row[field])
			load.append("delivery_orders", row)
	for load in loads.values():
		load.total_stops = len({row.delivery_address for row in load.delivery_orders})
	return list(loads.values())


def validate_allocation(allocation):
	receipt = validate_selection(allocation)
	previous = allocation.get_doc_before_save()
	if previous and previous.docstatus == 1:
		return
	from vuna_transport.services.fleet import vehicle_allocation_service as fleet
	from vuna_transport.services.fleet.driver_availability_service import evaluate_driver_availability
	from vuna_transport.services.fleet.vehicle_availability_service import evaluate_vehicle_availability

	if not allocation.vehicle or not allocation.driver:
		frappe.throw(_("Select an onward Vehicle and Driver."))
	if not allocation.planned_reporting_time or not allocation.get("planned_completion_time"):
		frappe.throw(_("Set the onward reporting and planned completion times."))
	start, end = (
		get_datetime(allocation.planned_reporting_time),
		get_datetime(allocation.planned_completion_time),
	)
	if end <= start:
		frappe.throw(_("Planned completion must be after reporting time."))
	if start < get_datetime(receipt.received_on) or end <= now_datetime():
		frappe.throw(_("Plan onward dispatch after the hub receipt, with a completion time in the future."))
	lock_document("Vehicle", allocation.vehicle)
	lock_document("Driver", allocation.driver)
	fleet._derive_vehicle_source(allocation)
	vehicle = frappe.get_doc("Vehicle", allocation.vehicle)
	vehicle.check_permission("read")
	if vehicle.get("company") and vehicle.company != allocation.company:
		frappe.throw(_("The onward vehicle must belong to the hub company."))
	loads = cargo_loads(allocation)
	fleet._validate_selected_load_compatibility(loads)
	fleet._validate_vehicle_category_for_loads(loads, allocation.required_vehicle_category)
	for result in (
		evaluate_vehicle_availability(
			allocation.vehicle,
			start,
			end,
			exclude_allocation=allocation.name,
			refrigeration_required=any(load.refrigeration_required for load in loads),
		),
		evaluate_driver_availability(
			allocation.driver,
			start,
			end,
			exclude_allocation=allocation.name,
			expected_company=allocation.company,
		),
	):
		if not result.dispatch_eligible:
			frappe.throw(_("An onward resource is unavailable: {0}").format(result.primary_reason))
	allocation.allocated_by = allocation.allocated_by or frappe.session.user
	allocation.allocated_on = allocation.allocated_on or now_datetime()
	allocation.assignment_event = "Initial Assignment"
	allocation.effective_from, allocation.effective_to = start, end
	allocation.set(
		"loaded_items",
		[
			{
				"transport_load": load.name,
				"item_code": row.item_code,
				"item_name": row.item_name,
				"qty": row.allocated_quantity,
				"uom": row.uom,
				"weight": row.weight,
				"weight_uom": row.weight_uom,
			}
			for load in loads
			for row in load.delivery_orders
		],
	)


def trip_for_allocation(allocation):
	return frappe.db.get_value(
		"Delivery Trip",
		{"vuna_vehicle_allocation": allocation.name, "docstatus": ["!=", 2]},
		["name", "docstatus", "status"],
		as_dict=True,
	)


def make_trip(allocation):
	from vuna_transport.services.fleet.crew_service import copy_allocation_crew
	from vuna_transport.services.routing.allocation_route_service import order_trip_stops

	allocation.check_permission("write")
	frappe.has_permission("Delivery Trip", "create", throw=True)
	validate_selection(allocation)
	if allocation.docstatus != 1:
		frappe.throw(_("Submit the onward allocation before creating its Delivery Trip."))
	if trip_for_allocation(allocation):
		frappe.throw(_("This onward allocation already has a Delivery Trip."))
	trip = frappe.new_doc("Delivery Trip")
	trip.company, trip.vehicle, trip.driver = allocation.company, allocation.vehicle, allocation.driver
	trip.departure_time = allocation.planned_reporting_time
	trip.vuna_hub_planned_completion = allocation.planned_completion_time
	trip.vuna_transport_handover = allocation.transport_handover
	trip.vuna_vehicle_allocation = trip.vuna_current_vehicle_allocation = allocation.name
	trip.vuna_current_vehicle, trip.vuna_current_driver = allocation.vehicle, allocation.driver
	receipt = frappe.get_doc("Transport Handover", allocation.transport_handover)
	incoming = frappe.get_doc("Delivery Trip", receipt.incoming_trip)
	incoming.check_permission("read")
	by_note = {row.delivery_note: row for row in incoming.delivery_stops}
	for name in selected_notes(allocation):
		source = by_note[name]
		trip.append(
			"delivery_stops",
			{
				field: source.get(field)
				for field in (
					"customer",
					"address",
					"contact",
					"delivery_note",
					"grand_total",
					"vuna_delivery_load",
					"vuna_delivery_order",
					"vuna_transport_demand",
				)
			},
		)
	copy_allocation_crew(trip, allocation)
	order_trip_stops(trip, allocation, cargo_loads(allocation))
	return trip


def validate_trip(trip):
	allocation = frappe.get_doc("Vehicle Allocation", trip.vuna_vehicle_allocation)
	allocation.check_permission("read")
	validate_selection(allocation)
	if (
		allocation.docstatus != 1
		or allocation.transport_handover != trip.vuna_transport_handover
		or allocation.company != trip.company
	):
		frappe.throw(_("The onward trip must use its submitted hub Vehicle Allocation."))
	if trip.vehicle != allocation.vehicle or trip.driver != allocation.driver or trip.get("vuna_task_based"):
		frappe.throw(_("The onward vehicle and driver must match the hub allocation."))
	delivery_stops = [row for row in trip.delivery_stops if row.delivery_note]
	if set(row.delivery_note for row in delivery_stops) != set(selected_notes(allocation)) or len(
		delivery_stops
	) != len(selected_notes(allocation)):
		frappe.throw(_("The onward trip must contain exactly its allocated whole Delivery Notes."))
	existing = trip_for_allocation(allocation)
	if existing and existing.name != trip.name:
		frappe.throw(_("This onward allocation already has another Delivery Trip."))
	for row in trip.delivery_stops:
		if not row.delivery_note:
			if not frappe.db.exists(
				"Transport Trip Task",
				{
					"delivery_trip": trip.name,
					"delivery_stop": row.name,
					"return_request": ["is", "set"],
					"task_type": "Return Pickup",
					"address": row.address,
				},
			):
				frappe.throw(_("Additional onward stops must belong to an assigned customer return pickup."))
			continue
		note = frappe.get_doc("Delivery Note", row.delivery_note)
		if row.customer != note.customer or row.address != note.shipping_address_name:
			frappe.throw(_("Onward stops must retain the original customer and shipping address."))
		row.vuna_delivery_load = note.get("vuna_delivery_load")
		row.vuna_delivery_order = note.get("vuna_delivery_order")
		row.vuna_transport_demand = note.get("vuna_transport_demand")
	trip.vuna_current_vehicle_allocation = allocation.name
	trip.vuna_hub_planned_completion = allocation.planned_completion_time
	trip.vuna_current_vehicle, trip.vuna_current_driver = allocation.vehicle, allocation.driver


def validate_cancellation(allocation):
	hub.lock_receipt(allocation.transport_handover)
	if trip_for_allocation(allocation):
		frappe.throw(_("Cancel and remove the onward trip before cancelling its allocation."))


def sync_trip(trip, method=None):
	if trip.get("vuna_transport_handover"):
		hub.sync_status(trip.vuna_transport_handover)
