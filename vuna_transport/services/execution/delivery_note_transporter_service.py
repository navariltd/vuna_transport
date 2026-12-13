"""Keep pre-departure transporter details aligned without rewriting departure history."""

import frappe
from frappe import _
from frappe.utils import escape_html, get_link_to_form

TRANSPORT_FIELDS = ("vehicle_no", "driver", "driver_name", "transporter", "transporter_name")


def allocation_values(allocation):
	if not allocation:
		return dict.fromkeys(TRANSPORT_FIELDS)
	vehicle = allocation.vehicle
	driver = allocation.driver
	supplier = allocation.supplier if allocation.allocation_type == "Subcontractor" else None
	return {
		"vehicle_no": (frappe.db.get_value("Vehicle", vehicle, "license_plate") or vehicle)
		if vehicle
		else None,
		"driver": driver,
		"driver_name": frappe.db.get_value("Driver", driver, "full_name") if driver else None,
		"transporter": supplier,
		"transporter_name": frappe.db.get_value("Supplier", supplier, "supplier_name") if supplier else None,
	}


def has_departed(note):
	if note.get("vuna_dispatch_status") == "Dispatched":
		return True
	trip, stop = frappe.qb.DocType("Delivery Trip"), frappe.qb.DocType("Delivery Stop")
	departed = (
		frappe.qb.from_(trip)
		.join(stop)
		.on(stop.parent == trip.name)
		.select(trip.name)
		.where(
			(stop.parenttype == "Delivery Trip")
			& (stop.delivery_note == note.name)
			& (trip.company == note.company)
			& (trip.docstatus == 1)
			& (
				trip.vuna_actual_start.isnotnull()
				| trip.vuna_actual_completion.isnotnull()
				| trip.status.isin(["In Transit", "Completed"])
			)
		)
		.limit(1)
		.run()
	)
	return bool(
		departed
		or frappe.db.exists(
			"Proof of Delivery",
			{
				"delivery_note": note.name,
				"company": note.company,
				"docstatus": 1,
				"proof_type": "Customer Delivery",
			},
		)
	)


def note_loads(note):
	names = {note.get("vuna_delivery_load")} - {None, ""}
	refs = {row.vuna_delivery_load_order for row in note.items if row.get("vuna_delivery_load_order")}
	if refs:
		names.update(
			frappe.get_all("Transport Load Item", filters={"name": ["in", sorted(refs)]}, pluck="parent")
		)
	return names


def sync_allocation_notes(allocation, loads):
	"""Caller holds the load locks and has already installed/restored active allocation links."""
	from vuna_transport.services.execution.lineage_service import get_delivery_notes_for_loads

	load_names = sorted(
		load.name for load in loads if getattr(load, "movement_type", None) in (None, "", "Customer Delivery")
	)
	if not load_names:
		return
	names = get_delivery_notes_for_loads(load_names)
	if not names:
		return
	values = allocation_values(allocation)
	allocation_name = allocation.name if allocation else None
	for name in sorted(set(names)):
		note = frappe.get_doc("Delivery Note", name, for_update=True)
		if note.docstatus == 2 or note.is_return or has_departed(note):
			continue
		linked_loads = note_loads(note)
		current = frappe.get_all(
			"Transport Load",
			filters={"name": ["in", sorted(linked_loads)]},
			fields=["name", "company", "active_vehicle_allocation"],
		)
		if len(current) != len(linked_loads) or any(
			row.company != note.company or (row.active_vehicle_allocation or None) != allocation_name
			for row in current
		):
			frappe.throw(
				_(
					"Delivery Note {0} combines loads that would have different Vehicle Allocations. Reallocate all its loads together, or separate the Delivery Note first."
				).format(get_link_to_form("Delivery Note", note.name))
			)
		changes = {
			field: value for field, value in values.items() if (note.get(field) or None) != (value or None)
		}
		if not changes:
			continue
		old = {field: note.get(field) for field in ("vehicle_no", "driver", "transporter")}
		frappe.db.set_value("Delivery Note", name, changes, update_modified=True)
		for field, value in changes.items():
			setattr(note, field, value)
		note.modified = frappe.db.get_value("Delivery Note", name, "modified")
		note.add_comment(
			"Info",
			_(
				"Transporter Info updated before departure from {0}. Vehicle: {1} → {2}; driver: {3} → {4}; transporter: {5} → {6}."
			).format(
				get_link_to_form("Vehicle Allocation", allocation_name)
				if allocation_name
				else _("allocation cancellation"),
				*[
					escape_html(value or _("Not Set"))
					for field in old
					for value in (old[field], values[field])
				],
			),
		)
		note.notify_update()
