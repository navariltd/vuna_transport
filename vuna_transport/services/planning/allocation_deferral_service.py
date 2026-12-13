"""Explicit, transactional release of exact customer load rows before departure."""

import math
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import escape_html, flt, now_datetime

from vuna_transport.services.execution.delivery_note_transporter_service import has_departed
from vuna_transport.services.execution.lineage_service import get_delivery_notes_for_loads
from vuna_transport.services.fleet.vehicle_allocation_service import ACTIVE_STATUSES, get_allocation_loads
from vuna_transport.services.routing.allocation_route_service import fingerprint
from vuna_transport.services.shared.security_service import require_document_permission

EPSILON = 1e-6


def _context(name, lock=False):
	allocation = frappe.get_doc("Vehicle Allocation", name, for_update=lock)
	require_document_permission(allocation, "write")
	if (
		allocation.docstatus != 1
		or allocation.status not in ACTIVE_STATUSES
		or allocation.status == "In Transit"
		or allocation.get("transport_handover")
	):
		frappe.throw(_("Select an active, submitted customer Vehicle Allocation."))
	loads = get_allocation_loads(allocation, lock=lock)
	if any(load.active_vehicle_allocation != name or load.docstatus != 1 for load in loads):
		frappe.throw(_("The allocation is no longer current for all its loads. Refresh and try again."))
	for load in loads:
		require_document_permission(load, "write")
		if load.company != allocation.company:
			frappe.throw(_("Allocation and loads must belong to the same company."))
	notes = [
		frappe.get_doc("Delivery Note", value, for_update=lock)
		for value in sorted(get_delivery_notes_for_loads([load.name for load in loads]))
	]
	for note in notes:
		require_document_permission(note, "read")
		if note.company != allocation.company:
			frappe.throw(_("Delivery Notes must belong to the allocation company."))
	stamp = fingerprint(
		[
			str(allocation.modified),
			[
				(
					load.name,
					str(load.modified),
					[(row.name, row.allocated_quantity) for row in load.delivery_orders],
				)
				for load in loads
			],
			[
				(
					note.name,
					str(note.modified),
					note.docstatus,
					[
						(row.name, row.get("vuna_delivery_load_order"), row.qty, row.conversion_factor)
						for row in note.items
					],
				)
				for note in notes
			],
		]
	)
	return allocation, loads, notes, stamp


def _load_block(load):
	if load.movement_type != "Customer Delivery":
		return _("Only customer delivery items can be deferred here.")
	if load.status in (
		"Dispatched",
		"Completed",
		"Completed with Exceptions",
		"Exception Resolution",
		"Cancelled",
	):
		return _("This load has departed or is closed.")
	if load.pick_list and frappe.db.get_value("Pick List", load.pick_list, "docstatus") != 2:
		return _("Cancel or delete the Pick List first.")
	trip, stop = frappe.qb.DocType("Delivery Trip"), frappe.qb.DocType("Delivery Stop")
	if (
		frappe.qb.from_(stop)
		.join(trip)
		.on(stop.parent == trip.name)
		.select(trip.name)
		.where(
			(stop.parenttype == "Delivery Trip")
			& (stop.vuna_delivery_load == load.name)
			& (trip.docstatus != 2)
		)
		.limit(1)
		.run()
	) or (load.delivery_trip and frappe.db.get_value("Delivery Trip", load.delivery_trip, "docstatus") != 2):
		return _("Cancel or delete the Delivery Trip first.")
	if frappe.db.exists("Stock Entry", {"vuna_transport_load": load.name, "docstatus": ["!=", 2]}):
		return _("Resolve the linked Stock Entry first.")
	return None


def _note_rows(notes, key):
	return [
		(note, item)
		for note in notes
		if not note.is_return and note.docstatus != 2
		for item in note.items
		if item.get("vuna_delivery_load_order") == key
	]


def _row_block(load, row, notes):
	if reason := _load_block(load):
		return reason
	linked = _note_rows(notes, row.name)
	for note, item in linked:
		if note.docstatus != 0 or has_departed(note):
			return _("Delivery Note {0} is submitted or has departed; cancel/amend it first.").format(
				note.name
			)
		if item.get("serial_and_batch_bundle") or item.get("serial_no") or item.get("quality_inspection"):
			return _(
				"Resolve serial/batch assignments or Quality Inspection on Delivery Note {0} first."
			).format(note.name)
	if (
		linked
		and abs(
			sum(flt(item.qty) * (flt(item.conversion_factor) or 1) for _, item in linked)
			- flt(row.allocated_quantity) * (flt(row.conversion_factor) or 1)
		)
		> EPSILON
	):
		return _("Draft Delivery Note quantities do not match this load row. Reconcile them first.")
	return None


@frappe.whitelist()
def get_deferral_context(allocation_name: str) -> dict:
	_allocation, loads, notes, stamp = _context(allocation_name)
	rows = []
	for load in loads:
		for row in load.delivery_orders:
			if load.movement_type != "Customer Delivery":
				continue
			if row.sales_order:
				require_document_permission(frappe.get_doc("Sales Order", row.sales_order), "read")
			rows.append(
				{
					"load_item": row.name,
					"transport_load": load.name,
					"customer_destination": " — ".join(
						[value for value in (row.customer, row.delivery_address) if value]
					),
					"sales_order": row.sales_order,
					"item_code": row.item_code,
					"item_name": row.item_name,
					"uom": row.uom,
					"planned_qty": row.allocated_quantity,
					"defer_qty": 0,
					"blocked_reason": _row_block(load, row, notes),
				}
			)
	return {"rows": rows, "fingerprint": stamp, "can_defer": any(not row["blocked_reason"] for row in rows)}


def _selection(rows, loads):
	if not isinstance(rows, list) or not rows or len(rows) > 500:
		frappe.throw(_("Select between 1 and 500 item rows to defer."))
	by_key = {
		row.name: row
		for load in loads
		for row in load.delivery_orders
		if load.movement_type == "Customer Delivery"
	}
	result = {}
	for value in rows:
		if not isinstance(value, dict) or not isinstance(value.get("load_item"), str):
			frappe.throw(_("Select valid allocated item rows."))
		key = value["load_item"]
		if key not in by_key or key in result:
			frappe.throw(_("Select each item row once from this allocation."))
		row = by_key[key]
		try:
			if isinstance(value.get("defer_qty"), bool):
				raise ValueError
			qty = float(value.get("defer_qty"))
		except (TypeError, ValueError, OverflowError):
			frappe.throw(_("Enter a valid quantity to defer."))
		if not math.isfinite(qty) or qty <= 0 or qty > flt(row.allocated_quantity) + EPSILON:
			frappe.throw(_("Deferred quantities must be positive and cannot exceed the planned quantity."))
		qty = flt(qty, row.precision("allocated_quantity"))
		if qty <= 0 or (
			frappe.get_cached_value("UOM", row.uom, "must_be_whole_number") and not qty.is_integer()
		):
			frappe.throw(_("Enter a quantity supported by this item's UOM and precision."))
		stock_qty = flt(qty * (flt(row.conversion_factor) or 1), row.precision("allocated_stock_qty"))
		if (
			row.get("stock_uom")
			and frappe.get_cached_value("UOM", row.stock_uom, "must_be_whole_number")
			and abs(stock_qty - round(stock_qty)) > EPSILON
		):
			frappe.throw(_("The deferred quantity must convert to a whole number in the stock UOM."))
		result[key] = min(qty, flt(row.allocated_quantity))
	return result


def _note_plan(notes, selected, row_map):
	plans = {}
	for key, qty in selected.items():
		remaining = qty * (flt(row_map[key].conversion_factor) or 1)
		for note, item in reversed(_note_rows(notes, key)):
			if remaining <= EPSILON:
				break
			factor = flt(item.conversion_factor) or 1
			take = min(remaining, flt(item.qty) * factor)
			plans.setdefault(note.name, {})[item.name] = max(flt(item.qty) - take / factor, 0)
			remaining -= take
	return plans


@contextmanager
def _editing_notes(names):
	previous = frappe.flags.get("vuna_deferral_note_names")
	frappe.flags.vuna_deferral_note_names = set(names)
	try:
		yield
	finally:
		frappe.flags.vuna_deferral_note_names = previous


def guard_delivery_note_edits(doc, method=None):
	"""Client-supplied Document.flags never authorize coordinated reductions."""
	if (
		getattr(doc, "is_new", lambda: True)()
		or doc.is_return
		or doc.name in (frappe.flags.get("vuna_deferral_note_names") or set())
	):
		return
	previous = doc.get_doc_before_save() or frappe.get_doc("Delivery Note", doc.name)
	current = {row.name: row for row in doc.items}
	for old in previous.items:
		if not old.get("vuna_delivery_load_order"):
			continue
		new = current.get(old.name)
		if (
			new
			and new.get("vuna_delivery_load_order") == old.vuna_delivery_load_order
			and flt(new.qty) * (flt(new.conversion_factor) or 1) + EPSILON
			>= flt(old.qty) * (flt(old.conversion_factor) or 1)
		):
			continue
		load_name = frappe.db.get_value("Transport Load Item", old.vuna_delivery_load_order, "parent")
		allocation = (
			frappe.db.get_value("Transport Load", load_name, "active_vehicle_allocation")
			if load_name
			else None
		)
		if allocation and frappe.db.get_value("Vehicle Allocation", allocation, "docstatus") == 1:
			frappe.throw(
				_(
					"Use Defer Items on Vehicle Allocation {0} to remove or reduce allocated items. This releases the quantity back to planning."
				).format(allocation)
			)


@frappe.whitelist(methods=["POST"])
def defer_items(
	allocation_name: str,
	rows: list[dict] | str,
	expected_fingerprint: str,
	reason: str,
	delete_empty_notes: bool = False,
) -> dict:
	parsed = frappe.parse_json(rows) if isinstance(rows, str) else rows
	if not reason or not reason.strip():
		frappe.throw(_("Enter a reason for deferring these items."))
	frappe.db.savepoint("allocation_deferral")
	try:
		return _apply(allocation_name, parsed, expected_fingerprint, reason.strip(), delete_empty_notes)
	except Exception:
		frappe.db.rollback(save_point="allocation_deferral")
		raise


def _plan_context(allocation, loads, notes, stamp, rows, expected):
	if stamp != expected:
		frappe.throw(
			_(
				"The allocation or its Delivery Notes changed. Reload Defer Items and review the quantities again."
			)
		)
	selected = _selection(rows, loads)
	row_map = {row.name: row for load in loads for row in load.delivery_orders}
	affected = [load for load in loads if any(row.name in selected for row in load.delivery_orders)]
	for load in affected:
		for row in load.delivery_orders:
			if row.name in selected and (message := _row_block(load, row, notes)):
				frappe.throw(message)
	removed = [
		load
		for load in affected
		if all(
			selected.get(row.name, 0) + EPSILON >= flt(row.allocated_quantity) for row in load.delivery_orders
		)
	]
	if len(removed) == len(loads):
		frappe.throw(
			_("This would empty the allocation. Cancel the allocation and its draft Delivery Notes instead.")
		)
	for load in removed:
		require_document_permission(load, "cancel")
	plans = _note_plan(notes, selected, row_map)
	empty = [
		note.name
		for note in notes
		if note.name in plans
		and all(plans[note.name].get(item.name, flt(item.qty)) <= EPSILON for item in note.items)
	]
	for note in notes:
		if note.name in plans:
			require_document_permission(note, "write")
		if note.name in empty:
			require_document_permission(note, "delete")
	return selected, row_map, affected, removed, plans, empty


@frappe.whitelist()
def preview_deferral(allocation_name: str, rows: list[dict] | str, expected_fingerprint: str) -> dict:
	allocation, loads, notes, stamp = _context(allocation_name)
	parsed = frappe.parse_json(rows) if isinstance(rows, str) else rows
	selected, _rows, _affected, removed, plans, empty = _plan_context(
		allocation, loads, notes, stamp, parsed, expected_fingerprint
	)
	return {
		"deferred_rows": len(selected),
		"updated_notes": list(plans),
		"deleted_notes": empty,
		"cancelled_loads": [load.name for load in removed],
	}


def _apply(name, rows, expected, reason, delete_empty):
	allocation, loads, notes, stamp = _context(name, lock=True)
	selected, row_map, affected, removed, plans, empty = _plan_context(
		allocation, loads, notes, stamp, rows, expected
	)
	if empty and not delete_empty:
		frappe.throw(
			_("This will delete empty draft Delivery Notes: {0}. Confirm deletion in Defer Items.").format(
				", ".join(empty)
			)
		)
	log = _("Items deferred from Vehicle Allocation {0}. Reason: {1}. Rows: {2}").format(
		escape_html(name),
		escape_html(reason),
		escape_html(
			frappe.as_json(
				[
					{
						"load_item": key,
						"quantity": qty,
						"uom": row_map[key].uom,
						"sales_order": row_map[key].sales_order,
						"customer": row_map[key].customer,
					}
					for key, qty in selected.items()
				]
			)
		),
	)
	with _editing_notes(plans):
		for note in notes:
			if note.name not in plans:
				continue
			require_document_permission(note, "write")
			if note.name in empty:
				require_document_permission(note, "delete")
				note.delete()
				continue
			for item in list(note.items):
				if item.name in plans[note.name]:
					item.qty = plans[note.name][item.name]
					if item.qty <= EPSILON:
						note.remove(item)
			remaining_loads = [
				row_map[item.vuna_delivery_load_order].parent
				for item in note.items
				if item.get("vuna_delivery_load_order") in row_map
			]
			if note.vuna_delivery_load not in remaining_loads:
				note.vuna_delivery_load = remaining_loads[0]
			retained = [
				row_map[item.vuna_delivery_load_order]
				for item in note.items
				if item.get("vuna_delivery_load_order") in row_map
			]
			from vuna_transport.services.execution import customer_reference_service as customer

			base = next(row for row in retained if row.parent == note.vuna_delivery_load)
			customer.set_note_reference(
				note, next(load for load in loads if load.name == base.parent), customer.order_name(base)
			)
			note.save()
			note.add_comment("Info", log)
	remaining = [load for load in loads if load not in removed]
	for load in affected:
		if load in removed:
			continue
		for row in list(load.delivery_orders):
			if row.name in selected:
				row.allocated_quantity = max(flt(row.allocated_quantity) - selected[row.name], 0)
				if row.allocated_quantity <= EPSILON:
					load.remove(row)
		load.validate()
		load.flags.ignore_validate_update_after_submit = True
		load.save(ignore_version=False)
		load.add_comment("Info", log)
	_refresh_allocation(allocation, remaining)
	for load in removed:
		load.db_set("active_vehicle_allocation", None, update_modified=False)
		load.cancel()
		load.add_comment("Info", log)
	from vuna_transport.services.planning.demand_lifecycle_service import sync_demand_allocations
	from vuna_transport.services.planning.load_validation_service import sync_delivery_order_allocations
	from vuna_transport.services.planning.source_transport_progress_service import sync_document

	sync_demand_allocations(
		{
			row.transport_demand
			for load in affected
			for row in load.delivery_orders
			if row.get("transport_demand")
		}
		| {row_map[key].transport_demand for key in selected if row_map[key].get("transport_demand")}
	)
	legacy = {row_map[key].delivery_order for key in selected if row_map[key].get("delivery_order")}
	if legacy:
		sync_delivery_order_allocations(legacy)
	for load in affected:
		sync_document(load)
	allocation.add_comment("Info", log)
	return {
		"updated_notes": list(plans),
		"deleted_notes": empty,
		"cancelled_loads": [load.name for load in removed],
		"deferred_rows": len(selected),
	}


def _refresh_allocation(allocation, loads):
	from vuna_transport.services.fleet.allocation_cargo_service import collect_load_items
	from vuna_transport.services.fleet.vehicle_allocation_service import (
		_prepare_allocation_load_rows,
		sync_allocation_execution_status,
	)
	from vuna_transport.services.routing.allocation_route_service import (
		build_manifest,
		clear_road_distance,
		clear_route_costs,
		route_rows,
	)
	from vuna_transport.vuna_transport.doctype.vehicle_allocation.vehicle_allocation import (
		snapshot_transport_cost,
	)

	allocation.set(
		"delivery_loads",
		[row for row in allocation.delivery_loads if row.delivery_load in {load.name for load in loads}],
	)
	_prepare_allocation_load_rows(allocation, loads)
	allocation.set("loaded_items", collect_load_items(loads))
	clear_route_costs(allocation)
	if allocation.route_stops:
		manifest = build_manifest(allocation, loads)
		by_key = {row["stop_key"]: row for row in manifest["stops"]}
		keys = [row.stop_key for row in allocation.route_stops]
		if allocation.route_status != "Approved" or not set(by_key).issubset(keys):
			frappe.throw(_("The route changed outside this deferral. Review the allocation route first."))
		allocation.set("route_stops", route_rows([by_key[key] for key in keys if key in by_key]))
		allocation.route_manifest_fingerprint = manifest["fingerprint"]
		allocation.route_approved_by, allocation.route_approved_on = frappe.session.user, now_datetime()
		clear_road_distance(allocation)
		allocation.cost_warnings = _(
			"Items deferred; stop order retained and empty stops removed. Recalculate road distance and cost on the Delivery Trip."
		)
	else:
		snapshot_transport_cost(allocation)
	if isinstance(allocation.cost_breakdown, (list, dict)):
		allocation.cost_breakdown = frappe.as_json(allocation.cost_breakdown)
	allocation.flags.ignore_validate_update_after_submit = True
	allocation.save(ignore_version=False)
	sync_allocation_execution_status(allocation)
