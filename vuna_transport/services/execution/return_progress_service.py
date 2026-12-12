"""Operational stages supplement, never replace, receipt and resolution authority."""

import frappe
from frappe.utils import flt


def pickup_stage(request, state, collected):
	"""Compare each approved row in stock UOM; never total unlike transaction UOMs."""
	if request.docstatus != 1 or state["status"] not in ("Awaiting Sales Return", "Awaiting Receipt"):
		return state
	if flt(state.get("returned_qty")) > 0 and flt(state.get("return_difference_qty")) > 1e-6:
		return {**state, "status": "Partially Received"}
	if collected is None:
		return state
	declined = state.get("receipt_declined_by_item", {})
	outstanding = [
		row
		for row in request.items
		if max(flt(row.requested_return_qty) - flt(declined.get(row.name)), 0) > 1e-6
	]
	if not outstanding:
		return state
	if all(
		flt(collected.get(row.name)) + 1e-6
		>= max(flt(row.requested_return_qty) - flt(declined.get(row.name)), 0)
		* (flt(row.get("conversion_factor")) or 1)
		for row in outstanding
	):
		return state
	partial = any(flt(collected.get(row.name)) > 1e-6 for row in outstanding)
	return {**state, "status": "Partially Collected" if partial else "Awaiting Pickup"}


def apply_pickup_stage(request, state):
	if request.docstatus != 1 or state["status"] not in ("Awaiting Sales Return", "Awaiting Receipt"):
		return state
	# A manual warehouse return has no collection prerequisite. Only actual
	# pickup assignments/proofs activate it, never the delivery-method name.
	assignments = frappe.get_all(
		"Transport Trip Task",
		filters={"return_request": request.name, "task_type": "Return Pickup", "status": ["!=", "Cancelled"]},
		fields=["name", "return_request"],
	)
	proofs = frappe.get_all(
		"Proof of Delivery",
		filters={"return_request": request.name, "proof_type": "Return Pickup", "docstatus": 1},
		fields=["name", "return_request"],
	)
	tracked = any(row.get("return_request") == request.name for row in [*assignments, *proofs])
	if request.get("return_context") == "Depot" and not tracked:
		demands = frappe.get_all(
			"Transport Demand",
			filters={
				"source_document_type": "Return Request",
				"source_document": request.name,
				"docstatus": 1,
			},
			fields=["source_document"],
		)
		tracked = any(row.get("source_document") == request.name for row in demands)
	from vuna_transport.services.execution.return_followup_service import collection_stock

	return pickup_stage(request, state, collection_stock(request) if tracked else None)


def refresh_pickup_requests(tasks):
	from vuna_transport.services.execution.return_service import recalculate_return_request

	names = {task.get("return_request") for task in tasks if task.get("return_request")}
	demands = {task.get("transport_demand") for task in tasks if task.get("transport_demand")}
	if demands:
		names.update(
			frappe.get_all(
				"Transport Demand",
				filters={"name": ["in", sorted(demands)], "source_document_type": "Return Request"},
				pluck="source_document",
			)
		)
	for name in sorted(name for name in names if name):
		recalculate_return_request(name)
