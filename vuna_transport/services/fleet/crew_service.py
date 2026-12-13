"""Casual crew assignments and immutable allocation/trip contact snapshots."""

import frappe
from frappe import _


def crew_snapshot(allocation):
	return [
		{
			field: getattr(row, field, None) or ""
			for field in ("crew_member", "crew_member_name", "phone_number")
		}
		for row in getattr(allocation, "crew", None) or []
	]


def validate_allocation_crew(allocation):
	rows = list(allocation.get("crew") or [])
	previous = allocation.get_doc_before_save()
	if allocation.docstatus in (1, 2) and previous and previous.docstatus == 1:
		if crew_snapshot(allocation) != crew_snapshot(previous):
			frappe.throw(
				_("Crew on a submitted allocation cannot be changed. Create a reallocation instead.")
			)
		return
	if not rows:
		return
	seen = set()
	for row in rows:
		if not row.crew_member:
			row.crew_member_name = str(row.crew_member_name or "").strip()
			row.phone_number = str(row.phone_number or "").strip()
			if not row.crew_member_name:
				frappe.throw(_("Enter a Name or select a Crew Member for each crew row."))
			continue
		if row.crew_member in seen:
			frappe.throw(_("Crew Member {0} is already assigned to this allocation.").format(row.crew_member))
		seen.add(row.crew_member)
		member = frappe.get_doc("Transport Crew Member", row.crew_member)
		member.check_permission("read")
		if member.disabled:
			frappe.throw(
				_("Crew Member {0} is disabled. Select an active crew member.").format(row.crew_member)
			)
		row.crew_member_name = member.crew_member_name
		row.phone_number = member.phone_number


def copy_allocation_crew(trip, allocation):
	if trip.meta.has_field("vuna_crew"):
		trip.set("vuna_crew", crew_snapshot(allocation))


def validate_trip_crew(trip, method=None):
	if not trip.meta.has_field("vuna_crew"):
		return
	allocation_name = trip.get("vuna_current_vehicle_allocation") or trip.get("vuna_vehicle_allocation")
	previous = trip.get_doc_before_save()
	previous_allocation = (
		(previous.get("vuna_current_vehicle_allocation") or previous.get("vuna_vehicle_allocation"))
		if previous
		else None
	)
	if previous and allocation_name == previous_allocation:
		# Ordinary trip saves never fetch changed master names/phones or rewrite history.
		fields = ("crew_member", "crew_member_name", "phone_number")
		current = [tuple(row.get(field) or "" for field in fields) for row in trip.get("vuna_crew") or []]
		stored = [tuple(row.get(field) or "" for field in fields) for row in previous.get("vuna_crew") or []]
		if current != stored:
			frappe.throw(_("Trip crew is taken from Vehicle Allocation. Change the allocation instead."))
		return
	if allocation_name:
		allocation = frappe.get_doc("Vehicle Allocation", allocation_name)
		allocation.check_permission("read")
		if allocation.docstatus != 1:
			frappe.throw(_("Submit the Vehicle Allocation before assigning its crew to a trip."))
		if allocation.company != trip.company:
			frappe.throw(_("Crew allocation must belong to the Delivery Trip company."))
		copy_allocation_crew(trip, allocation)
	elif trip.get("vuna_crew"):
		frappe.throw(_("Assign a Vehicle Allocation before adding trip crew."))


def sync_reallocated_trip_crew(trip, allocation):
	"""Called only by the existing permission-checked reallocation workflow.

	The trip shows its current crew. Each submitted allocation retains the previous
	crew snapshot and the trip's existing reallocation comments link that history.
	"""
	if not trip.meta.has_field("vuna_crew"):
		return
	copy_allocation_crew(trip, allocation)
	for row in trip.get("vuna_crew") or []:
		row.docstatus = trip.docstatus
	trip.update_child_table("vuna_crew")
