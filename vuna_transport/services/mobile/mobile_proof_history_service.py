"""Read-only submitted POD history scoped to the mobile driver's assigned trips.

Do not use the normal mobile profile helper here: active-device checks there
write last_seen_at. History deliberately performs no heartbeat or business writes.
"""

import frappe
from frappe import _
from frappe.query_builder import Order
from frappe.utils import cint

from vuna_transport.services.mobile import mobile_device_service as mobile
from vuna_transport.services.shared.security_service import require_company_access

SUMMARY_FIELDS = (
	"name",
	"docstatus",
	"status",
	"proof_type",
	"delivery_trip",
	"delivery_stop",
	"transport_trip_task",
	"delivery_note",
	"dispatch_stock_entry",
	"return_request",
	"customer",
	"delivery_datetime",
	"modified",
	"received_by",
	"receiver_phone",
)
DETAIL_FIELDS = (
	"proof_type",
	"transport_trip_task",
	"outcome",
	"direction",
	"dispatch_stock_entry",
	"return_request",
	"transport_demand",
	"delivery_load",
	"collection_reference_doctype",
	"collection_reference_name",
	"collection_customer",
	"collection_location",
)
ITEM_FIELDS = (
	"source_row",
	"source_bundle",
	"serial_no",
	"rejected_serial_no",
	"stock_qty",
	"rejected_stock_qty",
	"missing_qty",
	"stock_uom",
	"conversion_factor",
	"collection_reference_row",
	"transport_demand_item",
	"remarks",
	"rejected_goods_handling",
	"depot_received_rejected_qty",
	"depot_received_rejected_serial_no",
	"rejected_with_driver_qty",
)


def _require_history_driver(installation_id, device_identifier=None):
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("You must be logged in."), frappe.AuthenticationError)
	if not installation_id:
		frappe.throw(_("Installation ID is required."), frappe.PermissionError)

	# Match the existing device resolution priority, including reinstallation IDs.
	device_table = frappe.qb.DocType("Transport Mobile Device")
	criteria = []
	if device_identifier:
		criteria.append(device_table.device_identifier == device_identifier)
	criteria.extend(
		(
			device_table.installation_id == installation_id,
			device_table.latest_installation_id == installation_id,
		)
	)
	device = None
	for criterion in criteria:
		rows = (
			frappe.qb.from_(device_table)
			.select(device_table.name, device_table.user, device_table.status)
			.where(criterion)
			.limit(1)
		).run(as_dict=True)
		if rows:
			device = rows[0]
			break
	if not device or device.user != user or device.status != "Active":
		frappe.throw(_("An active device registered to your user is required."), frappe.PermissionError)
	other_devices = (
		frappe.qb.from_(device_table)
		.select(device_table.name)
		.where(
			(device_table.user == user)
			& (device_table.status == "Active")
			& (device_table.name != device.name)
		)
		.limit(1)
	).run(as_dict=True)
	if other_devices:
		frappe.throw(
			_("More than one active mobile device is linked to your account."), frappe.PermissionError
		)
	driver = frappe.qb.DocType("Driver")
	drivers = (frappe.qb.from_(driver).select(driver.name).where(driver.user == user).limit(2)).run(
		as_dict=True
	)
	if len(drivers) != 1:
		frappe.throw(_("Exactly one linked Driver profile is required."), frappe.PermissionError)
	return drivers[0].name


def _history_query(driver_name):
	pod = frappe.qb.DocType("Proof of Delivery")
	trip = frappe.qb.DocType("Delivery Trip")
	assigned = trip.driver == driver_name
	if frappe.get_meta("Delivery Trip").has_field("vuna_current_driver"):
		assigned |= trip.vuna_current_driver == driver_name
	# No current-trip/status list: completed trips and assignments beyond row 100
	# remain visible. Trip assignment is the same authority as _get_assigned_trip.
	return (
		frappe.qb.from_(pod)
		.inner_join(trip)
		.on(pod.delivery_trip == trip.name)
		.where((pod.docstatus == 1) & (trip.docstatus == 1) & assigned)
		.select(
			*(pod[field] for field in SUMMARY_FIELDS),
			pod.company.as_("proof_company"),
			trip.company.as_("trip_company"),
		)
	), pod


def _check_companies(row):
	for company in {row.get("proof_company"), row.get("trip_company")}:
		require_company_access(company)


def _summary(row):
	result = {field: row.get(field) for field in SUMMARY_FIELDS}
	# The stored customer identifier is a safe party label without reading another
	# party's private master record. Task-only proofs may have no party label.
	result["party_name"] = row.get("customer") or None
	return result


def get_mobile_driver_proofs(
	installation_id: str, device_identifier: str | None = None, limit: int = 50, start: int = 0
):
	driver = _require_history_driver(installation_id, device_identifier)
	limit = min(max(cint(limit) or 50, 1), 100)
	start = max(cint(start), 0)
	query, pod = _history_query(driver)
	rows = (
		query.orderby(pod.delivery_datetime, order=Order.desc)
		.orderby(pod.modified, order=Order.desc)
		.orderby(pod.name, order=Order.desc)
		.offset(start)
		.limit(limit + 1)
	).run(as_dict=True)
	# Fail closed on company restrictions, using the shared permission policy.
	for row in rows:
		_check_companies(row)
	return {"proofs": [_summary(row) for row in rows[:limit]], "has_more": len(rows) > limit}


def get_mobile_driver_proof(installation_id: str, proof_name: str, device_identifier: str | None = None):
	driver = _require_history_driver(installation_id, device_identifier)
	query, pod_table = _history_query(driver)
	rows = query.where(pod_table.name == proof_name).limit(1).run(as_dict=True)
	if not rows:
		frappe.throw(_("Submitted proof is not available to your Driver profile."), frappe.PermissionError)
	_check_companies(rows[0])
	# Authorize before loading any private attachment or item data, then recheck
	# the loaded documents in case they changed between the query and load.
	trip = mobile._get_assigned_trip(rows[0].delivery_trip, driver)
	require_company_access(trip.company)
	pod = frappe.get_doc("Proof of Delivery", proof_name)
	if pod.docstatus != 1 or pod.delivery_trip != rows[0].delivery_trip:
		frappe.throw(_("Submitted proof is not available to your Driver profile."), frappe.PermissionError)
	require_company_access(pod.get("company"))
	result = mobile._serialize_pod(pod)
	result.update({field: pod.get(field) for field in DETAIL_FIELDS})
	result["party_name"] = pod.get("customer") or pod.get("collection_customer") or None
	# Keep every row, including custom-task rows without delivery_note_item.
	for serialized, row in zip(result["items"], pod.items, strict=True):
		serialized.update({field: row.get(field) for field in ITEM_FIELDS})
	return {"proof": result}
