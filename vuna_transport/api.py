import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import add_to_date, now_datetime

from vuna_transport.services.fleet.driver_availability_service import (
	get_driver_availability_map,
)
from vuna_transport.services.fleet.vehicle_allocation_service import (
	get_allocation_resource_window,
	get_load_resource_window,
	validate_allocation_load_set,
)
from vuna_transport.services.fleet.vehicle_availability_service import (
	get_vehicle_availability_map,
)
from vuna_transport.services.mobile.mobile_device_service import (
	bootstrap_device,
	get_assigned_delivery_trips,
	get_current_driver_profile,
	get_delivery_note_details,
	get_delivery_trip_details,
	get_mobile_offline_manifest,
	prepare_mobile_proof_of_delivery,
	register_mobile_push_token,
	submit_mobile_proof_of_delivery,
	upload_mobile_pod_attachment,
)
from vuna_transport.services.mobile.mobile_request_service import (
	create_mobile_expense_claim,
	create_mobile_material_request,
	get_mobile_request_details,
	get_mobile_request_setup,
	get_mobile_requests,
	search_mobile_material_request_items,
)
from vuna_transport.services.mobile.mobile_trip_execution_service import (
	complete_mobile_delivery_trip,
	get_mobile_trip_incidents,
	report_mobile_trip_incident,
	resolve_mobile_trip_incident,
	start_mobile_delivery_trip,
)
from vuna_transport.services.planning.delivery_load_service import get_compatible_vehicle_category_names
from vuna_transport.services.shared.security_service import require_document_permission
from vuna_transport.services.shared.workflow_policy_service import (
	ALLOCATION_AFTER_DELIVERY_NOTES,
	get_vehicle_allocation_timing,
)


@frappe.whitelist()
def report_mobile_unplanned_collection(
	installation_id: str, trip_name: str, payload: dict | str, device_identifier: str | None = None
):
	from vuna_transport.services.execution.unplanned_pickup_service import report_collection

	return report_collection(installation_id, trip_name, payload, device_identifier)


@frappe.whitelist()
def get_mobile_unplanned_collections(
	installation_id: str, trip_name: str, stop_name: str, device_identifier: str | None = None
):
	from vuna_transport.services.execution.unplanned_pickup_service import collection_history

	return collection_history(installation_id, trip_name, stop_name, device_identifier)


@frappe.whitelist()
def get_mobile_collection_setup(
	installation_id: str, trip_name: str, stop_name: str, device_identifier: str | None = None
):
	from vuna_transport.services.execution.unplanned_pickup_service import collection_setup

	return collection_setup(installation_id, trip_name, stop_name, device_identifier)


@frappe.whitelist()
def search_mobile_collection_items(
	installation_id: str,
	trip_name: str,
	stop_name: str,
	reference_doctype: str,
	reference_name: str,
	txt: str = "",
	device_identifier: str | None = None,
):
	from vuna_transport.services.execution.unplanned_pickup_service import collection_catalog

	return collection_catalog(
		installation_id, trip_name, stop_name, reference_doctype, reference_name, txt, device_identifier
	)


@frappe.whitelist()
def submit_mobile_transport_proof(
	installation_id: str, task_name: str, payload: dict | str, device_identifier: str | None = None
):
	from vuna_transport.services.execution.transfer_proof_service import submit_mobile_transfer_proof

	return submit_mobile_transfer_proof(installation_id, task_name, payload, device_identifier)


@frappe.whitelist()
def prepare_mobile_transport_proof(
	installation_id: str,
	task_name: str,
	device_identifier: str | None = None,
	save_draft: bool = False,
):
	from vuna_transport.services.execution.transfer_execution_service import _lock_task
	from vuna_transport.services.execution.transfer_proof_service import prepare_proof
	from vuna_transport.services.mobile.mobile_device_service import (
		_get_assigned_trip,
		_get_rejection_reasons,
		_require_mobile_driver,
	)
	from vuna_transport.services.mobile.transport_evidence_service import serialize_evidence

	driver = _require_mobile_driver(installation_id, device_identifier)
	task = _lock_task(task_name)
	_get_assigned_trip(task.delivery_trip, driver.name)
	proof = prepare_proof(task)
	# Only the evidence-upload path needs a persisted draft. Browsing/warming
	# a task must not create a document or post stock.
	if save_draft and proof.is_new():
		proof.flags.ignore_permissions = True
		proof.insert(ignore_permissions=True)
	request_name = task.get("return_request") or proof.return_request
	if not request_name and task.task_type == "Transfer Receipt" and task.get("transport_demand"):
		origin = frappe.db.get_value(
			"Transport Demand",
			task.transport_demand,
			["source_document_type", "source_document"],
			as_dict=True,
		)
		if origin and origin.source_document_type == "Return Request":
			request_name = origin.source_document
	return_sources = (
		{
			row.name: row
			for row in frappe.get_all(
				"Return Request Item",
				filters={"parent": request_name, "parenttype": "Return Request"},
				fields=["name", "source_document_type", "source_document", "source_item"],
			)
		}
		if request_name
		else {}
	)
	if return_sources and proof.proof_type == "Transfer Receipt" and proof.get("dispatch_stock_entry"):
		return_sources = {
			row.name: return_sources[row.vuna_return_request_item]
			for row in frappe.get_all(
				"Stock Entry Detail",
				filters={"parent": proof.dispatch_stock_entry, "parenttype": "Stock Entry"},
				fields=["name", "vuna_return_request_item"],
			)
			if row.vuna_return_request_item in return_sources
		}
	supplier_pickup = task.task_type == "Supplier Pickup"
	order = (
		frappe.db.get_value("Transport Demand", task.transport_demand, "source_document")
		if supplier_pickup
		else None
	)
	return {
		"name": proof.name if not proof.is_new() else None,
		"docstatus": proof.docstatus,
		"task": task.name,
		"task_type": task.task_type,
		"return_request": request_name,
		"return_context": frappe.db.get_value("Return Request", request_name, "return_context")
		if request_name
		else None,
		"reference_doctype": "Purchase Order"
		if supplier_pickup
		else "Return Request"
		if task.task_type == "Return Pickup"
		else "Stock Entry",
		"reference_name": order
		if supplier_pickup
		else request_name
		if task.task_type == "Return Pickup"
		else proof.dispatch_stock_entry,
		"capture_identity": supplier_pickup,
		"received_by": proof.received_by,
		"receiver_phone": proof.receiver_phone,
		"signature": proof.signature,
		"delivery_photo": proof.delivery_photo,
		"evidence": serialize_evidence(proof),
		"delivery_datetime": proof.delivery_datetime,
		"remarks": proof.remarks,
		"outcome": proof.outcome,
		"status": proof.status,
		"rejection_reasons": _get_rejection_reasons(),
		"items": [
			{
				**row.as_dict(),
				"source_document_type": return_sources[row.source_row].source_document_type
				if row.source_row in return_sources
				else None,
				"source_document": return_sources[row.source_row].source_document
				if row.source_row in return_sources
				else None,
				"source_item": return_sources[row.source_row].source_item
				if row.source_row in return_sources
				else None,
				"item_name": row.item_name or frappe.get_cached_value("Item", row.item_code, "item_name"),
				"qty": row.delivered_qty,
				"planned_qty": row.ordered_qty,
				"has_batch_no": bool(
					supplier_pickup and frappe.get_cached_value("Item", row.item_code, "has_batch_no")
				),
				"has_serial_no": bool(
					supplier_pickup and frappe.get_cached_value("Item", row.item_code, "has_serial_no")
				),
			}
			for row in proof.items
		],
	}


@frappe.whitelist(methods=["POST"])
def bootstrap_mobile_device(
	installation_id: str,
	device_identifier: str | None = None,
	platform: str | None = None,
	manufacturer: str | None = None,
	model_name: str | None = None,
	os_name: str | None = None,
	os_version: str | None = None,
	app_version: str | None = None,
):
	return bootstrap_device(
		installation_id=installation_id,
		device_identifier=device_identifier,
		platform=platform,
		manufacturer=manufacturer,
		model_name=model_name,
		os_name=os_name,
		os_version=os_version,
		app_version=app_version,
	)


@frappe.whitelist()
def get_mobile_driver_profile(installation_id: str, device_identifier: str | None = None):
	return get_current_driver_profile(installation_id, device_identifier)


@frappe.whitelist(methods=["POST"])
def register_mobile_device_push_token(
	installation_id: str,
	push_token: str,
	device_identifier: str | None = None,
	provider: str = "expo",
):
	return register_mobile_push_token(
		installation_id,
		push_token,
		device_identifier,
		provider,
	)


@frappe.whitelist()
def get_mobile_assigned_delivery_trips(installation_id: str, device_identifier: str | None = None):
	return get_assigned_delivery_trips(installation_id, device_identifier)


@frappe.whitelist()
def get_mobile_offline_work(installation_id: str, device_identifier: str | None = None):
	return get_mobile_offline_manifest(installation_id, device_identifier)


@frappe.whitelist()
def get_mobile_driver_proofs(
	installation_id: str, device_identifier: str | None = None, limit: int = 50, start: int = 0
):
	from vuna_transport.services.mobile.mobile_proof_history_service import (
		get_mobile_driver_proofs as history,
	)

	return history(installation_id, device_identifier, limit, start)


@frappe.whitelist()
def get_mobile_driver_proof(installation_id: str, proof_name: str, device_identifier: str | None = None):
	from vuna_transport.services.mobile.mobile_proof_history_service import get_mobile_driver_proof as detail

	return detail(installation_id, proof_name, device_identifier)


@frappe.whitelist()
def get_mobile_delivery_trip_details(
	installation_id: str, trip_name: str, device_identifier: str | None = None
):
	return get_delivery_trip_details(installation_id, trip_name, device_identifier)


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=5, seconds=60, user_based=True)
def get_mobile_trip_road_route(installation_id: str, trip_name: str, device_identifier: str | None = None):
	from vuna_transport.services.mobile.mobile_road_route_service import get_trip_road_route

	return get_trip_road_route(installation_id, trip_name, device_identifier)


@frappe.whitelist()
def get_mobile_google_maps_key(installation_id: str, platform: str, device_identifier: str | None = None):
	from vuna_transport.services.mobile.mobile_map_service import get_mobile_google_maps_key as get_key

	return get_key(installation_id, platform, device_identifier)


@frappe.whitelist()
def get_mobile_navigation_destination(
	installation_id: str, trip_name: str, stop_name: str, device_identifier: str | None = None
):
	from vuna_transport.services.mobile.mobile_navigation_service import get_navigation_destination

	return get_navigation_destination(installation_id, trip_name, stop_name, device_identifier)


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=5, seconds=60, user_based=True)
def start_mobile_navigation(
	installation_id: str, trip_name: str, stop_name: str, device_identifier: str | None = None
):
	from vuna_transport.services.mobile.mobile_navigation_service import get_navigation_destination

	return get_navigation_destination(installation_id, trip_name, stop_name, device_identifier, start=True)


@frappe.whitelist()
def get_mobile_delivery_note_details(
	installation_id: str,
	trip_name: str,
	stop_name: str,
	device_identifier: str | None = None,
):
	return get_delivery_note_details(
		installation_id,
		trip_name,
		stop_name,
		device_identifier,
	)


@frappe.whitelist(methods=["POST"])
def start_mobile_trip(
	installation_id: str,
	trip_name: str,
	device_identifier: str | None = None,
	request_id: str | None = None,
	occurred_at: str | None = None,
):
	return start_mobile_delivery_trip(
		installation_id, trip_name, device_identifier, request_id=request_id, occurred_at=occurred_at
	)


@frappe.whitelist(methods=["POST"])
def complete_mobile_trip(
	installation_id: str,
	trip_name: str,
	device_identifier: str | None = None,
	request_id: str | None = None,
	occurred_at: str | None = None,
):
	return complete_mobile_delivery_trip(
		installation_id, trip_name, device_identifier, request_id=request_id, occurred_at=occurred_at
	)


@frappe.whitelist()
def get_mobile_incidents(installation_id: str, trip_name: str, device_identifier: str | None = None):
	return get_mobile_trip_incidents(installation_id, trip_name, device_identifier)


@frappe.whitelist(methods=["POST"])
def report_mobile_incident(
	installation_id: str,
	trip_name: str,
	payload: dict | str,
	device_identifier: str | None = None,
	request_id: str | None = None,
):
	return report_mobile_trip_incident(
		installation_id,
		trip_name,
		payload,
		device_identifier,
		request_id=request_id,
	)


@frappe.whitelist(methods=["POST"])
def resolve_mobile_incident(
	installation_id: str,
	trip_name: str,
	incident_name: str,
	resolution: str,
	device_identifier: str | None = None,
	request_id: str | None = None,
	occurred_at: str | None = None,
):
	return resolve_mobile_trip_incident(
		installation_id,
		trip_name,
		incident_name,
		resolution,
		device_identifier,
		request_id=request_id,
		occurred_at=occurred_at,
	)


@frappe.whitelist(methods=["POST"])
def prepare_mobile_pod(
	installation_id: str, trip_name: str, stop_name: str, device_identifier: str | None = None
):
	return prepare_mobile_proof_of_delivery(
		installation_id,
		trip_name,
		stop_name,
		device_identifier,
	)


@frappe.whitelist(methods=["POST"])
def submit_mobile_pod(
	installation_id: str,
	trip_name: str,
	stop_name: str,
	payload: dict | str,
	device_identifier: str | None = None,
):
	return submit_mobile_proof_of_delivery(
		installation_id,
		trip_name,
		stop_name,
		payload,
		device_identifier,
	)


@frappe.whitelist(methods=["POST"])
def upload_mobile_pod_file(
	installation_id: str,
	trip_name: str,
	stop_name: str,
	pod_name: str,
	attachment_type: str,
	content: str,
	filename: str,
	device_identifier: str | None = None,
	content_encoding: str = "base64",
	evidence_id: str | None = None,
	evidence_source: str | None = None,
	evidence_caption: str | None = None,
):
	return upload_mobile_pod_attachment(
		installation_id,
		trip_name,
		stop_name,
		pod_name,
		attachment_type,
		content,
		filename,
		device_identifier,
		content_encoding,
		evidence_id,
		evidence_source,
		evidence_caption,
	)


@frappe.whitelist()
def get_mobile_trip_request_setup(installation_id: str, trip_name: str, device_identifier: str | None = None):
	return get_mobile_request_setup(installation_id, trip_name, device_identifier)


@frappe.whitelist()
def get_mobile_trip_offline_action_setup(
	installation_id: str, trip_name: str, device_identifier: str | None = None
):
	from vuna_transport.services.mobile.mobile_request_service import get_mobile_trip_offline_action_setup

	return get_mobile_trip_offline_action_setup(installation_id, trip_name, device_identifier)


@frappe.whitelist()
def get_mobile_request_history(
	installation_id: str,
	device_identifier: str | None = None,
	limit: int | str = 50,
	trip_name: str | None = None,
):
	return get_mobile_requests(installation_id, device_identifier, limit, trip_name)


@frappe.whitelist()
def get_mobile_request(
	installation_id: str,
	doctype: str,
	name: str,
	device_identifier: str | None = None,
):
	return get_mobile_request_details(
		installation_id,
		doctype,
		name,
		device_identifier,
	)


@frappe.whitelist()
def search_mobile_material_items(
	installation_id: str,
	trip_name: str,
	txt: str | None = None,
	device_identifier: str | None = None,
):
	return search_mobile_material_request_items(
		installation_id,
		trip_name,
		txt,
		device_identifier,
	)


@frappe.whitelist(methods=["POST"])
def create_mobile_trip_expense_claim(
	installation_id: str,
	trip_name: str,
	payload: dict | str,
	device_identifier: str | None = None,
):
	return create_mobile_expense_claim(
		installation_id,
		trip_name,
		payload,
		device_identifier,
	)


@frappe.whitelist(methods=["POST"])
def create_mobile_trip_material_request(
	installation_id: str,
	trip_name: str,
	payload: dict | str,
	device_identifier: str | None = None,
	request_id: str | None = None,
):
	return create_mobile_material_request(
		installation_id,
		trip_name,
		payload,
		device_identifier,
		request_id=request_id,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_vehicles_for_load(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | str | None
):
	filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	load_name = filters.get("delivery_load")
	if not load_name:
		return []
	load = frappe.get_doc("Transport Load", load_name)
	require_document_permission(load, "read")
	if filters.get("company") and filters.get("company") != load.company:
		return []
	from_time, to_time = get_load_resource_window(load)
	vehicle_filters = {"docstatus": ["<", 2], "vuna_transport_enabled": 1}
	if (filters or {}).get("allocation_type") == "Subcontractor":
		vehicle_filters.pop("vuna_transport_enabled", None)
	if load.company:
		vehicle_filters["company"] = ["in", (load.company, "", None)]
	compatible_categories = get_compatible_vehicle_category_names(load)
	if compatible_categories:
		vehicle_filters["vuna_vehicle_category"] = ["in", compatible_categories]
	else:
		return []
	availability = get_vehicle_availability_map(
		company=load.company,
		from_time=from_time,
		to_time=to_time,
		delivery_load=load,
	)
	available_names = {
		result.vehicle
		for result in availability.values()
		if result.dispatch_eligible and result.vehicle_category in compatible_categories
	}
	if not available_names:
		return []
	vehicle_filters["name"] = ["in", list(available_names)]
	return frappe.get_list(
		"Vehicle",
		filters=vehicle_filters,
		or_filters={"name": ["like", f"%{txt}%"], "license_plate": ["like", f"%{txt}%"]},
		fields=["name", "license_plate", "make", "model"],
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_drivers_for_load(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | str | None
):
	load_name = filters.get("delivery_load")
	if not load_name:
		return []
	load = frappe.get_doc("Transport Load", load_name)
	require_document_permission(load, "read")
	from_time, to_time = get_load_resource_window(load)
	driver_names = frappe.get_list(
		"Driver",
		filters={"status": "Active"},
		pluck="name",
		limit_page_length=1000,
	)
	availability = get_driver_availability_map(
		driver_names=driver_names,
		from_time=from_time,
		to_time=to_time,
		company=load.company,
		exclude_delivery_load=load.name,
	)
	available_names = [result.driver for result in availability.values() if result.dispatch_eligible]
	if not available_names:
		return []
	return frappe.get_list(
		"Driver",
		filters={"name": ["in", available_names], "status": "Active"},
		or_filters={
			"name": ["like", f"%{txt}%"],
			"full_name": ["like", f"%{txt}%"],
		},
		fields=["name", "full_name", "cell_number", "license_number"],
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_delivery_loads_for_allocation(
	doctype: str,
	txt: str,
	searchfield: str,
	start: int,
	page_len: int,
	filters: dict | str | None,
	as_dict: bool = False,
	**kwargs,
):
	"""Offer only operational loads compatible with the current allocation composition."""
	filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	selected = filters.get("selected_delivery_loads") or []
	if isinstance(selected, str):
		selected = frappe.parse_json(selected) or []
	selected = [name for name in selected if name]
	company = filters.get("company")
	vehicle_category = filters.get("required_vehicle_category")
	vehicle_name = filters.get("vehicle")
	if vehicle_name:
		vehicle = frappe.db.get_value(
			"Vehicle", vehicle_name, ["vuna_vehicle_category", "vuna_refrigerated"], as_dict=True
		)
		if not vehicle:
			return []
		vehicle_category = vehicle.vuna_vehicle_category or vehicle_category
	if not vehicle_category:
		return []
	load_filters = {
		"docstatus": 1,
		"status": ["not in", ["Completed", "Completed with Exceptions", "Cancelled"]],
	}
	if company:
		load_filters["company"] = company
	candidates = frappe.get_all(
		"Transport Load",
		filters=load_filters,
		or_filters={"name": ["like", f"%{txt}%"]},
		fields=[
			"name",
			"company",
			"required_vehicle_category",
			"active_vehicle_allocation",
			"delivery_method",
		],
		order_by="dispatch_date asc, creation asc",
		limit_page_length=min(max(int(start or 0) + int(page_len or 20) + 50, 100), 300),
	)
	candidates = _loads_at_vehicle_allocation_step(candidates)
	results = []
	for candidate in candidates:
		if candidate.name in selected:
			continue
		if candidate.active_vehicle_allocation:
			continue
		previous_mute = frappe.flags.mute_messages
		try:
			# Rejected candidates are normal search results, not form errors.
			# frappe.throw still raises while muted, but does not append popup
			# messages to this successful search response's message log.
			frappe.flags.mute_messages = True
			loads = validate_allocation_load_set([*selected, candidate.name], vehicle_category)
			for load in loads:
				require_document_permission(load, "read")
			if (
				vehicle_name
				and not vehicle.vuna_refrigerated
				and any(getattr(load, "refrigeration_required", 0) for load in loads)
			):
				continue
		except frappe.ValidationError, frappe.PermissionError:
			continue
		finally:
			frappe.flags.mute_messages = previous_mute
		if as_dict:
			results.append(
				{
					"name": candidate.name,
					"company": candidate.company,
					"required_vehicle_category": candidate.required_vehicle_category,
				}
			)
		else:
			results.append((candidate.name, candidate.name))
	return results[int(start or 0) : int(start or 0) + int(page_len or 20)]


def _loads_at_vehicle_allocation_step(candidates):
	"""Keep only submitted loads whose current workflow action is vehicle allocation."""
	if not candidates:
		return []

	method_names = list({row.delivery_method for row in candidates if row.delivery_method}) or [""]
	methods = {
		row.name: bool(row.requires_vehicle_allocation)
		for row in frappe.get_all(
			"Delivery Method",
			filters={"name": ["in", method_names]},
			fields=["name", "requires_vehicle_allocation"],
		)
	}
	method_required = {row.name: methods.get(row.delivery_method, True) for row in candidates}
	eligible = [row for row in candidates if method_required[row.name]]
	if not eligible:
		return []

	# A draft allocation already owns the workflow step and should not be offered
	# as a second allocation candidate.
	allocation_rows = frappe.get_all(
		"Vehicle Allocation Load",
		filters={"delivery_load": ["in", [row.name for row in eligible]]},
		fields=["parent", "delivery_load"],
	)
	draft_allocations = set(
		frappe.get_all(
			"Vehicle Allocation",
			filters={
				"name": ["in", list({row.parent for row in allocation_rows}) or [""]],
				"docstatus": 0,
			},
			pluck="name",
		)
	)
	draft_loads = {row.delivery_load for row in allocation_rows if row.parent in draft_allocations}
	eligible = [row for row in eligible if row.name not in draft_loads]
	if get_vehicle_allocation_timing() != ALLOCATION_AFTER_DELIVERY_NOTES:
		return eligible
	from vuna_transport.services.fleet.vehicle_allocation_service import get_delivery_note_submission_status
	from vuna_transport.services.planning.transport_load_service import is_demand_load

	# Share the form's authoritative quantity/lineage check. Non-customer loads
	# do not require Delivery Notes, regardless of customer workflow timing.
	result = []
	for row in eligible:
		load = frappe.get_doc("Transport Load", row.name)
		if is_demand_load(load) or get_delivery_note_submission_status(load)["ready"]:
			result.append(row)
	return result


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_vehicles_for_allocation(
	doctype: str,
	txt: str,
	searchfield: str,
	start: int,
	page_len: int,
	filters: dict | str | None,
) -> list:
	filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	load_names = filters.get("delivery_loads") or []
	if isinstance(load_names, str):
		load_names = frappe.parse_json(load_names) or []
	load_names = [name for name in load_names if name]
	category = filters.get("required_vehicle_category")
	if load_names:
		loads = validate_allocation_load_set(load_names, category)
		for load in loads:
			require_document_permission(load, "read")
		from_time, to_time = get_allocation_resource_window(loads)
	else:
		now = now_datetime()
		from_time, to_time = now, add_to_date(now, seconds=1)
	availability = get_vehicle_availability_map(
		company=filters.get("company"),
		vehicle_category=category,
		from_time=from_time,
		to_time=to_time,
		delivery_load=loads[0] if load_names else None,
		refrigeration_required=(
			any(getattr(load, "refrigeration_required", 0) for load in loads) if load_names else False
		),
	)
	available = [row.vehicle for row in availability.values() if row.dispatch_eligible]
	if not available:
		return []
	vehicle_filters = {"name": ["in", available]}
	return frappe.get_list(
		"Vehicle",
		filters=vehicle_filters,
		or_filters={"name": ["like", f"%{txt}%"], "license_plate": ["like", f"%{txt}%"]},
		fields=["name", "license_plate", "make", "model"],
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_drivers_for_allocation(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | str | None
):
	filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
	load_names = filters.get("delivery_loads") or []
	if isinstance(load_names, str):
		load_names = frappe.parse_json(load_names) or []
	load_names = [name for name in load_names if name]
	loads = validate_allocation_load_set(load_names) if load_names else []
	for load in loads:
		require_document_permission(load, "read")
	from_time, to_time = get_allocation_resource_window(loads)
	company = filters.get("company") or (loads[0].company if loads else None)
	driver_names = frappe.get_list(
		"Driver", filters={"status": "Active"}, pluck="name", limit_page_length=1000
	)
	availability = get_driver_availability_map(
		driver_names=driver_names,
		from_time=from_time,
		to_time=to_time,
		company=company,
	)
	available = [row.driver for row in availability.values() if row.dispatch_eligible]
	if not available:
		return []
	return frappe.get_list(
		"Driver",
		filters={"name": ["in", available], "status": "Active"},
		or_filters={"name": ["like", f"%{txt}%"], "full_name": ["like", f"%{txt}%"]},
		fields=["name", "full_name", "cell_number", "license_number"],
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)
