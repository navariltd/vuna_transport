"""Hub custody receipts for already-posted customer Delivery Notes.

No inventory document is created here. Original notes, item identities and
customer PODs remain the accounting and fulfilment records.
"""

import math
from html import escape

import frappe
from frappe import _
from frappe.utils import add_to_date, flt, now_datetime

from vuna_transport.services.execution.dispatch_guard_service import lock_document
from vuna_transport.services.shared.security_service import (
	require_doctype_permission,
	require_document_permission,
)


def lock_receipt(name):
	trip = frappe.db.get_value("Transport Handover", name, "incoming_trip")
	lock_document("Delivery Trip", trip)
	lock_document("Transport Handover", name)
	return frappe.get_doc("Transport Handover", name)


def pending_notes(trip):
	if trip.docstatus != 1 or not trip.get("vuna_actual_start") or trip.get("vuna_actual_completion"):
		frappe.throw(_("Hub handover requires a started, active Delivery Trip."))
	if trip.get("vuna_task_based"):
		frappe.throw(
			_("Hub handover currently supports customer Delivery Note trips, not transfer or pickup tasks.")
		)
	if trip.get("vuna_hub_handover"):
		frappe.throw(_("This Delivery Trip has already handed over its goods."))
	if frappe.db.exists(
		"Transport Trip Task", {"delivery_trip": trip.name, "status": ["not in", ["Completed", "Cancelled"]]}
	):
		frappe.throw(_("Complete the trip's collection and transfer tasks before a hub handover."))
	if frappe.db.exists(
		"Return Request",
		{
			"delivery_trip": trip.name,
			"docstatus": ["!=", 2],
			"status": ["not in", ["Resolved", "Closed", "Cancelled"]],
		},
	):
		frappe.throw(_("Resolve the trip's return cases before handing over its remaining Delivery Notes."))
	stops = [row for row in trip.delivery_stops if not row.visited]
	if not stops or any(not row.delivery_note for row in stops):
		frappe.throw(_("Hub handover needs outstanding customer Delivery Notes."))
	names = [row.delivery_note for row in stops]
	if len(names) != len(set(names)):
		frappe.throw(_("Each Delivery Note must appear on exactly one stop."))
	notes = []
	for name in sorted(names):
		lock_document("Delivery Note", name)
		note = frappe.get_doc("Delivery Note", name)
		note.check_permission("read")
		if note.docstatus != 1 or note.is_return or note.company != trip.company:
			frappe.throw(_("Only submitted customer Delivery Notes in the trip company can be handed over."))
		if frappe.db.exists("Shipment Diversion", {"onward_delivery_note": name, "docstatus": ["!=", 2]}):
			frappe.throw(_("Complete the shipment diversion workflow before handing over these goods."))
		if frappe.db.exists("Proof of Delivery", {"delivery_note": name, "docstatus": ["!=", 2]}):
			frappe.throw(
				_(
					"Delivery Note {0} already has a Proof of Delivery. Resolve it before hub handover."
				).format(name)
			)
		if frappe.db.exists("Delivery Note", {"return_against": name, "docstatus": ["!=", 2]}):
			frappe.throw(
				_("Delivery Note {0} has a return; resolve that return before hub handover.").format(name)
			)
		if not note.get("vuna_delivery_load") or any(
			not item.get("vuna_delivery_load_order")
			and not (note.get("vuna_delivery_order") and item.so_detail)
			for item in note.items
		):
			frappe.throw(_("Hub handover requires Delivery Notes with complete Transport Load item lineage."))
		notes.append(note)
	return notes


def snapshot_items(notes):
	return [
		{
			"delivery_note": note.name,
			"delivery_note_item": item.name,
			"item_code": item.item_code,
			"item_name": item.item_name,
			"expected_qty": flt(item.qty),
			"received_qty": flt(item.qty),
			"uom": item.uom,
			"stock_uom": item.stock_uom,
			"conversion_factor": flt(item.conversion_factor) or 1,
			"batch_no": item.batch_no,
			"serial_no": item.serial_no,
			"serial_and_batch_bundle": item.get("serial_and_batch_bundle"),
		}
		for note in notes
		for item in note.items
	]


@frappe.whitelist(methods=["POST"])
def make_handover(delivery_trip: str) -> dict:
	require_doctype_permission("Transport Handover", "create")
	lock_document("Delivery Trip", delivery_trip)
	trip = frappe.get_doc("Delivery Trip", delivery_trip)
	require_document_permission(trip, "write")
	if frappe.db.exists("Transport Handover", {"incoming_trip": trip.name, "docstatus": ["!=", 2]}):
		frappe.throw(_("An active Transport Handover already exists for this trip."))
	doc = frappe.new_doc("Transport Handover")
	doc.incoming_trip, doc.company = trip.name, trip.company
	doc.incoming_vehicle = trip.get("vuna_current_vehicle") or trip.vehicle
	doc.incoming_driver = trip.get("vuna_current_driver") or trip.driver
	doc.set("items", snapshot_items(pending_notes(trip)))
	return doc.as_dict()


def validate_quantities(items):
	for row in items:
		qty, expected = flt(row.received_qty), flt(row.expected_qty)
		if (
			not math.isfinite(qty)
			or not math.isfinite(expected)
			or expected <= 0
			or qty < 0
			or qty > expected
		):
			frappe.throw(
				_("Received quantities must be between zero and the expected Delivery Note quantity.")
			)
		if abs(qty - expected) > 0.000001 and not (row.discrepancy_reason or "").strip():
			frappe.throw(_("Enter a discrepancy reason for each quantity difference."))


def held_notes(doc):
	return {
		row.delivery_note
		for row in doc.items
		if abs(flt(row.received_qty) - flt(row.expected_qty)) > 0.000001
	}


def validate_receipt(doc):
	if doc.docstatus == 2:
		return
	lock_document("Delivery Trip", doc.incoming_trip)
	trip = frappe.get_doc("Delivery Trip", doc.incoming_trip)
	require_document_permission(trip, "write")
	if frappe.db.exists(
		"Transport Handover",
		{"incoming_trip": trip.name, "docstatus": ["!=", 2], "name": ["!=", doc.name or ""]},
	):
		frappe.throw(_("An active Transport Handover already exists for this trip."))
	warehouse = frappe.get_doc("Warehouse", doc.hub_warehouse)
	warehouse.check_permission("read")
	if warehouse.disabled or warehouse.is_group or warehouse.company != trip.company:
		frappe.throw(_("The receiving hub must be an active, non-group warehouse in the trip company."))
	expected = {row["delivery_note_item"]: row for row in snapshot_items(pending_notes(trip))}
	keys = [row.delivery_note_item for row in doc.items]
	if len(keys) != len(set(keys)) or set(keys) != set(expected):
		frappe.throw(
			_("Receive every item from the outstanding Delivery Notes; do not split or remove rows.")
		)
	for row in doc.items:
		values = expected[row.delivery_note_item]
		for field, value in values.items():
			if field != "received_qty":
				row.set(field, value)
	validate_quantities(doc.items)
	doc.company = trip.company
	doc.incoming_vehicle = trip.get("vuna_current_vehicle") or trip.vehicle
	doc.incoming_driver = trip.get("vuna_current_driver") or trip.driver
	doc.status = "Draft"
	doc.received_by = doc.received_on = None


def confirm_receipt(doc):
	# validate_receipt holds the incoming-trip lock until transaction end.
	trip = frappe.get_doc("Delivery Trip", doc.incoming_trip)
	now = now_datetime()
	doc.db_set(
		{
			"received_by": frappe.session.user,
			"received_on": now,
			"status": "Needs Review" if held_notes(doc) else "At Hub",
		}
	)
	for stop in trip.delivery_stops:
		if not stop.visited:
			frappe.db.set_value(
				"Delivery Stop",
				stop.name,
				{"vuna_hub_handover": doc.name, "vuna_delivery_status": "Handed Over"},
				update_modified=False,
			)
	# Complete only the transport leg. Do not mark customer stops visited or
	# complete the original loads: they still await actual customer PODs.
	trip.db_set({"vuna_hub_handover": doc.name, "vuna_actual_completion": now, "status": "Completed"})
	allocation = trip.get("vuna_current_vehicle_allocation") or trip.get("vuna_vehicle_allocation")
	if allocation:
		frappe.db.set_value(
			"Vehicle Allocation",
			allocation,
			{"status": "Completed", "effective_to": now},
			update_modified=False,
		)
	trip.add_comment(
		"Info",
		_(
			"Outstanding Delivery Notes handed over at {0} under {1}; customer delivery is still pending."
		).format(doc.hub_warehouse, doc.name),
	)


def note_reservations(handover, *, exclude=None):
	child, parent = frappe.qb.DocType("Transport Handover Note"), frappe.qb.DocType("Vehicle Allocation")
	return (
		frappe.qb.from_(child)
		.join(parent)
		.on(child.parent == parent.name)
		.select(child.delivery_note, parent.name, parent.docstatus.as_("allocation_docstatus"))
		.where(
			(child.parenttype == "Vehicle Allocation")
			& (parent.transport_handover == handover)
			& (parent.docstatus != 2)
			& (parent.name != (exclude or ""))
		)
		.run(as_dict=True)
	)


def available_notes(doc, *, exclude=None):
	reserved = {row.delivery_note for row in note_reservations(doc.name, exclude=exclude)}
	return sorted({row.delivery_note for row in doc.items} - held_notes(doc) - reserved)


@frappe.whitelist(methods=["POST"])
def make_allocation(handover: str) -> dict:
	require_doctype_permission("Vehicle Allocation", "create")
	doc = lock_receipt(handover)
	require_document_permission(doc, "write")
	if doc.docstatus != 1:
		frappe.throw(_("Submit the hub receipt before allocating onward vehicles."))
	names = available_notes(doc)
	if not names:
		frappe.throw(_("No complete, unallocated Delivery Notes are available for onward dispatch."))
	allocation = frappe.new_doc("Vehicle Allocation")
	allocation.company, allocation.transport_handover = doc.company, doc.name
	allocation.planned_reporting_time = now_datetime()
	for name in names:
		allocation.append(
			"handover_notes",
			{"delivery_note": name, "customer": frappe.db.get_value("Delivery Note", name, "customer")},
		)
	return allocation.as_dict()


@frappe.whitelist()
def get_handover_context(handover: str, allocation: str | None = None) -> dict:
	doc = frappe.get_doc("Transport Handover", handover)
	require_document_permission(doc, "read")
	if allocation:
		frappe.get_doc("Vehicle Allocation", allocation).check_permission("read")
	return {
		"available_notes": available_notes(doc, exclude=allocation),
		"held_notes": sorted(held_notes(doc)),
	}


@frappe.whitelist(methods=["POST"])
def resolve_discrepancy(handover: str, delivery_note: str, explanation: str) -> None:
	doc = lock_receipt(handover)
	require_document_permission(doc, "write")
	if doc.docstatus != 1 or delivery_note not in held_notes(doc) or not explanation.strip():
		frappe.throw(_("Select a held Delivery Note and explain how its missing goods were reconciled."))
	if any(row.delivery_note == delivery_note for row in note_reservations(doc.name)):
		frappe.throw(_("Cancel the onward allocation before reconciling this Delivery Note."))
	changes = []
	for row in doc.items:
		if row.delivery_note == delivery_note:
			changes.append(
				_("{0}: {1} to {2} {3}").format(row.item_code, row.received_qty, row.expected_qty, row.uom)
			)
			row.db_set("received_qty", row.expected_qty, update_modified=False)
	doc.add_comment(
		"Info",
		_("Receipt discrepancy reconciled for {0}: {1}. Quantity changes: {2}").format(
			escape(delivery_note), escape(explanation), escape("; ".join(changes))
		),
	)
	sync_status(doc.name)


def sync_status(name):
	doc = frappe.get_doc("Transport Handover", name)
	if doc.docstatus != 1:
		return
	reservations = note_reservations(name)
	trips = frappe.get_all(
		"Delivery Trip",
		filters={"vuna_transport_handover": name, "docstatus": 1},
		fields=["vuna_vehicle_allocation", "vuna_actual_start", "vuna_actual_completion"],
	)
	dispatched = {
		trip.vuna_vehicle_allocation
		for trip in trips
		if trip.vuna_actual_start or trip.vuna_actual_completion
	}
	trip_count = sum(row.name in dispatched for row in reservations)
	allocated_count = sum(row.allocation_docstatus == 1 for row in reservations)
	total = len({row.delivery_note for row in doc.items})
	status = "Needs Review" if held_notes(doc) else "At Hub"
	if not held_notes(doc) and allocated_count:
		status = "Allocated" if allocated_count == total else "Partially Allocated"
	if not held_notes(doc) and trip_count:
		status = "Redispatched" if trip_count == total else "Partially Redispatched"
	doc.db_set("status", status, update_modified=False)


def cancel_receipt(doc):
	locked = lock_receipt(doc.name)
	if note_reservations(doc.name):
		frappe.throw(_("Cancel the onward allocations and trips before cancelling this hub receipt."))
	from vuna_transport.services.fleet.driver_availability_service import evaluate_driver_availability
	from vuna_transport.services.fleet.vehicle_availability_service import evaluate_vehicle_availability

	now = now_datetime()
	lock_document("Vehicle", locked.incoming_vehicle)
	lock_document("Driver", locked.incoming_driver)
	for result in (
		evaluate_vehicle_availability(locked.incoming_vehicle, now, add_to_date(now, seconds=1)),
		evaluate_driver_availability(locked.incoming_driver, now, add_to_date(now, seconds=1)),
	):
		if not result.dispatch_eligible:
			frappe.throw(
				_(
					"The incoming vehicle or driver is now busy; release it before reopening the incoming trip."
				)
			)
	trip = frappe.get_doc("Delivery Trip", doc.incoming_trip)
	trip.db_set({"vuna_hub_handover": None, "vuna_actual_completion": None, "status": "In Transit"})
	for stop in trip.delivery_stops:
		if stop.get("vuna_hub_handover") == doc.name:
			frappe.db.set_value(
				"Delivery Stop",
				stop.name,
				{"vuna_hub_handover": None, "vuna_delivery_status": "Pending"},
				update_modified=False,
			)
	allocation = trip.get("vuna_current_vehicle_allocation") or trip.get("vuna_vehicle_allocation")
	if allocation:
		frappe.db.set_value(
			"Vehicle Allocation",
			allocation,
			{"status": "In Transit", "effective_to": None},
			update_modified=False,
		)
	doc.status = "Cancelled"


def guard_trip_removal(trip, method=None):
	lock_document("Delivery Trip", trip.name)
	if frappe.db.exists("Transport Handover", {"incoming_trip": trip.name, "docstatus": ["!=", 2]}):
		frappe.throw(_("Cancel or remove the draft hub handover before removing its incoming Delivery Trip."))


def guard_note_removal(note, method=None):
	if note.is_return:
		return
	lock_document("Delivery Note", note.name)
	if frappe.db.exists("Transport Handover Item", {"delivery_note": note.name, "docstatus": ["!=", 2]}):
		frappe.throw(_("Cancel the hub handover before cancelling its Delivery Note."))


def validate_pod_custody(pod):
	if not pod.delivery_trip or not pod.delivery_note:
		return
	lock_document("Delivery Trip", pod.delivery_trip)
	lock_document("Delivery Note", pod.delivery_note)
	if frappe.db.get_value("Delivery Stop", pod.delivery_stop, "vuna_hub_handover"):
		frappe.throw(
			_(
				"These goods were handed over at a hub. Record delivery from the onward trip, not the incoming trip."
			)
		)
	receipt = frappe.db.get_value(
		"Transport Handover", {"incoming_trip": pod.delivery_trip, "docstatus": 1}, "name"
	)
	if receipt and frappe.db.exists(
		"Transport Handover Item", {"parent": receipt, "delivery_note": pod.delivery_note}
	):
		frappe.throw(_("These goods were handed over at a hub. Record delivery from the onward trip."))
	if not frappe.db.exists("Transport Handover Item", {"delivery_note": pod.delivery_note, "docstatus": 1}):
		return
	from vuna_transport.services.execution.handover_allocation_service import note_load_names

	for name in note_load_names([pod.delivery_note]):
		lock_document("Transport Load", name)
	other = frappe.db.exists(
		"Proof of Delivery",
		{"delivery_note": pod.delivery_note, "docstatus": 1, "name": ["!=", pod.name or ""]},
	)
	if other:
		frappe.throw(_("This Delivery Note already has a submitted customer Proof of Delivery."))


def recompute_hub_load(load_name):
	"""Customer fulfilment spans every leg, not just one onward vehicle's stops."""
	from vuna_transport.services.execution.dispatch_guard_service import set_delivery_load_status
	from vuna_transport.services.execution.lineage_service import get_delivery_notes_for_loads

	names = get_delivery_notes_for_loads([load_name], docstatus=1)
	if not names or not frappe.db.exists(
		"Transport Handover Item", {"delivery_note": ["in", names], "docstatus": 1}
	):
		return False
	names = frappe.get_all(
		"Delivery Note", filters={"name": ["in", names], "is_return": 0, "docstatus": 1}, pluck="name"
	)
	lock_document("Transport Load", load_name)
	pods = current_customer_proofs(names)
	if names and {row.delivery_note for row in pods} == set(names):
		target = "Completed" if all(row.status == "Accepted" for row in pods) else "Completed with Exceptions"
		set_delivery_load_status(
			load_name,
			target,
			_("Every customer Delivery Note has a submitted POD across its transport legs."),
		)
	return True


def current_customer_proofs(names):
	# Current locking reads see the other onward vehicle's just-committed POD,
	# even if this request began before it finished.
	proof = frappe.qb.DocType("Proof of Delivery")
	return (
		frappe.qb.from_(proof)
		.select(proof.delivery_note, proof.status)
		.where(proof.delivery_note.isin(names) & (proof.docstatus == 1))
		.for_update()
		.run(as_dict=True)
	)


def reconcile_onward_proof(pod):
	from vuna_transport.services.execution.handover_allocation_service import note_load_names

	for name in note_load_names([pod.delivery_note]):
		recompute_hub_load(name)
	trip = frappe.get_doc("Delivery Trip", pod.delivery_trip)
	if trip.get("vuna_transport_handover"):
		sync_status(trip.vuna_transport_handover)


def validate_trip_custody(trip, method=None):
	"""Keep incoming history closed even when submitted fields are updated."""
	if not trip.name:
		return
	receipt = frappe.db.get_value("Transport Handover", {"incoming_trip": trip.name, "docstatus": 1}, "name")
	if receipt and (trip.get("vuna_hub_handover") != receipt or not trip.get("vuna_actual_completion")):
		frappe.throw(_("Cancel the hub receipt before reopening or changing the incoming trip's custody."))
