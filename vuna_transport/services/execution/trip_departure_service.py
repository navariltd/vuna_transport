"""One departure clock shared by gate dispatch and authenticated driver actions."""

import frappe
from frappe import _


def validate_departure(trip):
	if trip.docstatus != 1:
		frappe.throw(_("Submit Delivery Trip {0} before recording departure.").format(trip.name))
	if trip.status in ("Completed", "Cancelled") or trip.vuna_actual_completion:
		frappe.throw(_("Delivery Trip {0} is already completed or cancelled.").format(trip.name))


def start_delivery_trip(trip, started_on, audit_message):
	"""Caller authorizes the action; a current locked document prevents resetting departure."""
	trip = frappe.get_doc("Delivery Trip", trip.name, for_update=True)
	validate_departure(trip)
	if trip.vuna_actual_start:
		return trip, False
	from vuna_transport.services.execution.transfer_execution_service import require_dispatch_stock_posted

	require_dispatch_stock_posted(trip)
	frappe.db.set_value(
		"Delivery Trip",
		trip.name,
		{"vuna_actual_start": started_on, "status": "In Transit"},
		update_modified=True,
	)
	trip.reload()
	if isinstance(trip.get("vuna_transport_handover"), str) and trip.vuna_transport_handover:
		from vuna_transport.services.execution.handover_allocation_service import sync_trip

		sync_trip(trip)
	if trip.get("vuna_task_based"):
		from vuna_transport.services.execution.trip_task_service import sync_task_execution

		sync_task_execution(trip)
	from vuna_transport.services.fleet.fleet_service import sync_related_vehicle_snapshots
	from vuna_transport.services.fleet.vehicle_allocation_service import (
		sync_allocation_execution_status_for_delivery_trip,
	)

	sync_allocation_execution_status_for_delivery_trip(trip)
	sync_related_vehicle_snapshots(trip)
	trip.add_comment("Info", audit_message)
	from vuna_transport.services.planning.source_transport_progress_service import sync_document

	sync_document(trip)
	return trip, True
