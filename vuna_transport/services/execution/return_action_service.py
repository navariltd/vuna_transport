"""Read-only Desk action availability, derived from live return documents and quantities."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt

from vuna_transport.services.execution.return_receipt_outcome_service import (
	has_receipt_diversion,
	receipt_stock_limit,
	source_key,
	totals,
)
from vuna_transport.services.shared.security_service import require_document_permission


def _readable(doc):
	return {"doctype": doc.doctype, "name": doc.name} if doc.has_permission("read") else None


def _can_create(doctype):
	allowed = frappe.has_permission(doctype, "create")
	return allowed


def _receipts(request):
	from vuna_transport.services.execution.multi_source_return_service import linked_documents

	documents = {(doc.doctype, doc.name): doc for doc in linked_documents(request)}
	for kind, field in (("Delivery Note", "return_stock_document"), ("Sales Invoice", "credit_note")):
		if name := request.get(field):
			if (kind, name) not in documents and frappe.db.exists(kind, name):
				documents[(kind, name)] = frappe.get_doc(kind, name)
	return [
		doc
		for doc in documents.values()
		if doc.docstatus != 2
		and doc.company == request.company
		and (
			doc.doctype == "Stock Entry"
			or (
				doc.get("is_return")
				and doc.get("customer") == request.get("customer")
				and (doc.doctype != "Sales Invoice" or doc.get("update_stock"))
			)
		)
	]


def _warehouse_issue(request):
	if not request.get("return_warehouse"):
		return _("Select a Return Warehouse before receiving goods.")
	warehouse = frappe.get_cached_doc("Warehouse", request.return_warehouse)
	if warehouse.company != request.company or warehouse.disabled or warehouse.is_group:
		return _("Select an active, same-company receiving warehouse.")
	if request.get("return_context") == "Depot" and warehouse.get("warehouse_type") == "Transit":
		return _("Select a receiving depot, not a vehicle transit warehouse.")
	if warehouse.get("is_rejected_warehouse") and "nl_vms" in frappe.get_installed_apps():
		return _("Select a holding warehouse, not an automatic write-off warehouse.")
	return None


def _method_issue(request):
	if not request.get("delivery_method"):
		return _("Select a company-arranged Delivery Method before planning or assigning pickup.")
	method = frappe.get_cached_doc("Delivery Method", request.delivery_method)
	applicable = method.get("internal") if request.get("return_context") == "Depot" else method.get("selling")
	if method.disabled or not applicable or method.transport_arranged_by != "Company":
		return _("Pickup requires an enabled, applicable company-arranged Delivery Method.")
	return None


def _related(kind, filters):
	return [frappe.get_doc(kind, name) for name in frappe.get_all(kind, filters=filters, pluck="name")]


def _collection_tasks(request, tasks, demands):
	"""Offer new proofs only; existing proofs remain in Connections."""
	from vuna_transport.services.execution.direct_return_pickup_service import TERMINAL

	demand_names = {doc.name for doc in demands if doc.get("docstatus") == 1}
	candidates = list(tasks)
	if demand_names:
		candidates.extend(
			_related(
				"Transport Trip Task",
				{
					"transport_demand": ["in", sorted(demand_names)],
					"task_type": "Return Pickup",
					"status": ["not in", list(TERMINAL)],
				},
			)
		)
	options, seen, trips = [], set(), {}
	for task in candidates:
		if (
			task.name in seen
			or task.get("task_type") != "Return Pickup"
			or task.status != "Ready"
			or task.get("confirmation_method") == "Warehouse Receipt"
			or task.get("company") != request.company
			or not task.has_permission("read")
		):
			continue
		seen.add(task.name)
		if task.get("return_request") != request.name and not (
			not task.get("return_request") and task.get("transport_demand") in demand_names
		):
			continue
		trip_name = task.get("delivery_trip")
		if not trip_name:
			continue
		if trip_name not in trips:
			trips[trip_name] = frappe.get_doc("Delivery Trip", trip_name)
		trip = trips[trip_name]
		if (
			trip.docstatus != 1
			or trip.company != request.company
			or trip.status in ("Completed", "Cancelled")
			or not trip.get("vuna_actual_start")
			or trip.get("vuna_actual_completion")
			or not trip.has_permission("read")
		):
			continue
		if frappe.db.exists(
			"Proof of Delivery",
			{
				"transport_trip_task": task.name,
				"docstatus": ["!=", 2],
			},
		):
			continue
		options.append(
			{
				"name": task.name,
				"delivery_trip": trip.name,
				"delivery_stop": task.get("delivery_stop"),
				"sequence": task.get("sequence"),
				"address": task.get("address"),
			}
		)
	return sorted(options, key=lambda row: (row["delivery_trip"], row["sequence"] or 0, row["name"]))


def get_return_action_context(request):
	"""Return hints only. Mutating endpoints still authorize and revalidate under lock."""
	from vuna_transport.services.execution.direct_return_pickup_service import TERMINAL
	from vuna_transport.services.execution.multi_source_return_service import uses_document_workflow
	from vuna_transport.services.execution.return_followup_service import collection_stock, inspection_filter
	from vuna_transport.services.execution.return_v2_service import sales_return_is_diverted

	result = {
		"actions": {},
		"existing": {},
		"notices": [],
		"document_workflow": uses_document_workflow(request),
	}
	actions, existing = result["actions"], result["existing"]

	def available(key, allowed, reason=None):
		actions[key] = {"allowed": bool(allowed), "reason": reason if not allowed else None}

	active = request.docstatus == 1 and request.status not in ("Closed", "Cancelled", "Resolved")
	write = request.has_permission("write")
	if request.docstatus != 1:
		for key in ("record", "review", "receive", "inspect", "pickup", "collect", "divert", "plan"):
			available(key, False)
		return result
	open_request = request.status not in ("Closed", "Cancelled")
	docs = _receipts(request)
	depot = request.get("return_context") == "Depot"
	posted, committed = defaultdict(float), defaultdict(float)
	for doc in docs:
		for row in doc.items:
			key = (
				row.get("vuna_return_request_item")
				if depot
				else (
					doc.doctype,
					row.get("dn_detail" if doc.doctype == "Delivery Note" else "sales_invoice_item"),
				)
			)
			quantity = abs(flt(row.get("transfer_qty") if depot else row.get("stock_qty")))
			committed[key] += quantity
			if doc.docstatus == 1:
				posted[key] += quantity
	existing["return_drafts"] = [link for doc in docs if doc.docstatus == 0 and (link := _readable(doc))]
	existing["returns"] = [link for doc in docs if doc.docstatus == 1 and (link := _readable(doc))]
	inspections = _related("Return Inspection", {"return_request": request.name, "docstatus": ["!=", 2]})
	# Older inspections may only link to the physical receipt, not the request.
	known = {doc.name for doc in inspections}
	for doc in docs:
		for inspection in _related(
			"Return Inspection", {inspection_filter(doc): doc.name, "docstatus": ["!=", 2]}
		):
			if inspection.name not in known:
				inspections.append(inspection)
				known.add(inspection.name)
	existing["inspections"] = [link for doc in inspections if (link := _readable(doc))]
	missing_inspection = any(
		doc.docstatus == 1
		and not any(i.get(inspection_filter(doc)) == doc.name for i in inspections)
		and not (doc.doctype == "Delivery Note" and sales_return_is_diverted(doc.name))
		for doc in docs
	)
	inspectable = all(
		doc.has_permission("read")
		and (doc.doctype == "Stock Entry" or doc.get("vuna_return_request") == request.name)
		and len(
			{
				row.get("t_warehouse") if doc.doctype == "Stock Entry" else row.get("warehouse")
				for row in doc.items
				if row.get("t_warehouse") or row.get("warehouse")
			}
		)
		== 1
		for doc in docs
		if doc.docstatus == 1 and not (doc.doctype == "Delivery Note" and sales_return_is_diverted(doc.name))
	)
	available(
		"inspect",
		open_request and write and missing_inspection and inspectable and _can_create("Return Inspection"),
	)

	decisions = totals(request)
	collected = collection_stock(request)
	warehouse_issue = _warehouse_issue(request)
	item_setup = {
		row.item_code: frappe.get_cached_value(
			"Item", row.item_code, ["disabled", "has_serial_no", "has_batch_no"], as_dict=True
		)
		or {}
		for row in request.items
	}
	disabled = any(item_setup[row.item_code].get("disabled") for row in request.items)
	serialized = any(
		row.get("serial_no") or item_setup[row.item_code].get("has_serial_no") for row in request.items
	)
	undecided = (
		any(
			flt(row.requested_return_qty)
			- decisions[row.name]["received"]
			- decisions[row.name]["open"]
			- decisions[row.name]["declined"]
			> 1e-6
			and posted[source_key(row)] < flt(row.requested_return_qty) * flt(row.conversion_factor) - 1e-6
			for row in request.items
		)
		if not depot
		else False
	)
	diverted = has_receipt_diversion(request)
	unique_sources = len({source_key(row) for row in request.items}) == len(request.items)
	record_issue = warehouse_issue or (
		_("Receipt outcomes are not available for serialized items.") if serialized else None
	)
	if not unique_sources and not record_issue:
		record_issue = _("Receipt outcomes require one return row per original source item.")
	available(
		"record",
		open_request
		and write
		and not depot
		and not diverted
		and undecided
		and unique_sources
		and not record_issue,
		record_issue,
	)
	available(
		"review",
		open_request
		and write
		and not depot
		and not diverted
		and any(row.status != "Cancelled" for row in request.get("receipt_outcomes") or []),
	)

	ready = False
	draft_sources = set()
	for doc in docs:
		if doc.docstatus == 0:
			if doc.doctype == "Stock Entry":
				draft_sources.update(("Stock Entry", row.get("against_stock_entry")) for row in doc.items)
			else:
				draft_sources.add((doc.doctype, doc.get("return_against")))
	for row in request.items:
		kind = "Stock Entry" if depot else source_key(row)[0]
		original = row.get("source_document") or request.get(
			"source_stock_entry" if depot else "delivery_note" if kind == "Delivery Note" else "sales_invoice"
		)
		if (kind, original) in draft_sources:
			continue
		key = row.name if depot else source_key(row)
		factor = flt(row.conversion_factor) or 1
		limit = max(flt(row.requested_return_qty) - decisions[row.name]["declined"], 0) * factor
		if not depot and (received_limit := receipt_stock_limit(request, row)) is not None:
			limit = min(limit, received_limit)
		if collected is not None:
			limit = min(limit, flt(collected.get(row.name)))
		if limit > committed[key] + 1e-6:
			ready = True
	create_types = {"Stock Entry"} if depot else {source_key(row)[0] for row in request.items}
	can_create = bool(create_types) and all(_can_create(kind) for kind in create_types)
	receive_issue = warehouse_issue or (
		_("Enable the affected items before creating a return receipt.") if disabled else None
	)
	available("receive", active and write and ready and can_create and not receive_issue, receive_issue)
	if active and write and not ready and collected is not None and not any(collected.values()):
		result["notices"].append(
			_(
				"Awaiting pickup confirmation. A submitted Return Pickup proof is required before creating the return receipt."
			)
		)
	if docs and not depot and not result["document_workflow"]:
		# The legacy single-source creator reopens its linked receipt; it cannot
		# create an additional voucher. Receipt-outcome workflows can do so.
		available("receive", False)
	result["vehicle_receipt"] = bool(
		depot
		and request.get("proof_of_delivery")
		and request.get("custody") in ("Still With Vehicle", "Split Custody")
	)
	if depot and request.get("proof_of_delivery") and not result["vehicle_receipt"]:
		# Collection transit receipts retain their existing End Transit workflow.
		available("receive", False)
	if result["vehicle_receipt"] and not request.get("shipment_diversion"):
		original = request.get("source_stock_entry")
		stock = (
			frappe.get_doc("Stock Entry", original)
			if original and frappe.db.exists("Stock Entry", original)
			else None
		)
		if (
			not stock
			or stock.docstatus != 1
			or not stock.get("add_to_transit")
			or not stock.has_permission("read")
		):
			available("receive", False)

	tasks = _related("Transport Trip Task", {"return_request": request.name, "status": ["!=", "Cancelled"]})
	demands = _related(
		"Transport Demand",
		{"source_document_type": "Return Request", "source_document": request.name, "docstatus": ["!=", 2]},
	)
	diversions = _related("Shipment Diversion", {"return_request": request.name, "docstatus": ["!=", 2]})
	existing["pickups"] = [link for doc in tasks if (link := _readable(doc))]
	existing["demands"] = [link for doc in demands if (link := _readable(doc))]
	existing["diversions"] = [link for doc in diversions if (link := _readable(doc))]
	result["collection_tasks"] = (
		_collection_tasks(request, tasks, demands)
		if active and write and _can_create("Proof of Delivery")
		else []
	)
	available("collect", bool(result["collection_tasks"]))
	roles = set(frappe.get_roles())
	manager = bool(roles & {"System Manager", "Stock Manager", "Transport Manager"})
	result["review_outcomes"] = {}
	for outcome in request.get("receipt_outcomes") or []:
		if outcome.status == "Cancelled":
			continue
		choices = []
		if manager and flt(outcome.refused_qty) > 0 and not outcome.get("resolution"):
			choices.extend(["Return Declined", "Re-presented for Receipt"])
		if all(
			committed[source_key(item)]
			<= (
				decisions[item.name]["received"]
				- (flt(outcome.received_qty) if outcome.return_request_item == item.name else 0)
			)
			* flt(item.conversion_factor)
			+ 1e-6
			for item in request.items
		):
			choices.append("Cancel")
		result["review_outcomes"][outcome.name] = choices
	available(
		"review",
		open_request and write and not depot and not diverted and any(result["review_outcomes"].values()),
	)
	dispatcher = bool(
		roles & {"System Manager", "Transport Manager", "Transport Dispatcher", "Transport Planner"}
	)
	method_issue = _method_issue(request)
	from vuna_transport.services.execution.return_pickup_address_service import (
		has_source_locations,
		item_address,
		missing_address,
	)

	address_issue = (
		_("Set a Pickup Address on each source document before assigning customer pickups.")
		if not depot and missing_address(request)
		else None
	)
	from vuna_transport.services.demand.source_policy_service import get_source_policy

	workflow = get_source_policy("Return Request").get("required_workflow_state")
	approved = not workflow or request.get("workflow_state") == workflow
	remaining_rows = [
		row
		for row in request.items
		if (
			max(
				flt(collected.get(row.name)) if collected is not None else 0,
				posted[row.name if depot else source_key(row)],
			)
			+ 1e-6
			< (flt(row.requested_return_qty) - decisions[row.name]["declined"])
			* (flt(row.conversion_factor) or 1)
		)
	]
	remaining_pickup = bool(remaining_rows)
	active_tasks = [task for task in tasks if task.status not in TERMINAL]
	reserved_addresses = {task.get("address") for task in active_tasks}
	unassigned_pickup = (
		any(item_address(request, row) not in reserved_addresses for row in remaining_rows)
		if has_source_locations(request)
		else not active_tasks
	)
	tracking_issue = any(
		(item_setup[row.item_code].get("has_batch_no") and not row.get("batch_no"))
		or (item_setup[row.item_code].get("has_serial_no") and not row.get("serial_no"))
		for row in request.items
	)
	unplanned = (
		request.get("proof_of_delivery")
		and frappe.db.get_value("Proof of Delivery", request.proof_of_delivery, "proof_type")
		== "Unplanned Collection"
	)
	pickup_ready = (
		active
		and write
		and dispatcher
		and approved
		and remaining_pickup
		and not unplanned
		and not diverted
		and not warehouse_issue
		and not method_issue
		and not address_issue
		and not disabled
		and not tracking_issue
	)
	available(
		"pickup",
		pickup_ready and not demands and unassigned_pickup,
		method_issue or warehouse_issue or address_issue,
	)
	available(
		"plan",
		pickup_ready
		and not demands
		and not tasks
		and frappe.get_cached_doc("Delivery Method", request.delivery_method).get(
			"requires_transport_planning"
		)
		and _can_create("Transport Demand"),
		method_issue or warehouse_issue or address_issue,
	)
	available(
		"divert",
		active
		and write
		and dispatcher
		and not diverted
		and not depot
		and request.get("proof_of_delivery")
		and request.get("delivery_note")
		and request.get("custody") == "Still With Vehicle"
		and not request.get("receipt_outcomes")
		and _can_create("Shipment Diversion"),
	)
	if active and write:
		for reason in (
			receive_issue if ready else None,
			record_issue if undecided and not diverted else None,
			(method_issue or address_issue)
			if remaining_pickup
			and not unplanned
			and not diverted
			and not tasks
			and not demands
			and dispatcher
			else None,
		):
			if reason and reason not in result["notices"]:
				result["notices"].append(reason)
	return result


@frappe.whitelist(methods=["GET"])
def get_return_actions(return_request: str) -> dict:
	request = frappe.get_doc("Return Request", return_request)
	require_document_permission(request, "read")
	return get_return_action_context(request)
