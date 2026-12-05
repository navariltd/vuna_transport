"""Receiving decisions are not stock receipts, quality results or automatic credits."""

import math
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt, now_datetime

from vuna_transport.services.shared.security_service import require_document_permission


def totals(request):
	result = defaultdict(lambda: {"received": 0.0, "refused": 0.0, "open": 0.0, "declined": 0.0})
	for row in request.get("receipt_outcomes") or []:
		if row.status == "Cancelled":
			continue
		value = result[row.return_request_item]
		value["received"] += flt(row.received_qty)
		value["refused"] += flt(row.refused_qty)
		if row.get("resolution") == "Return Declined":
			value["declined"] += flt(row.refused_qty)
		elif not row.get("resolution"):
			value["open"] += flt(row.refused_qty)
	return result


def receipt_stock_limit(request, item):
	"""None preserves existing workflows; cancelled history must not disable the control."""
	if not request.get("receipt_outcomes"):
		return None
	return totals(request)[item.name]["received"] * flt(item.conversion_factor)


def source_key(item):
	if item.get("delivery_note_item"):
		return "Delivery Note", item.delivery_note_item
	return "Sales Invoice", item.get("sales_invoice_item")


def receipt_documents(request, exclude=None):
	result = []
	for kind, field in (("Delivery Note", "return_stock_document"), ("Sales Invoice", "credit_note")):
		names = set(
			frappe.get_all(
				kind,
				filters={"vuna_return_request": request.name, "docstatus": ["!=", 2], "is_return": 1},
				pluck="name",
			)
		)
		if request.get(field):
			names.add(request.get(field))
		for name in sorted(names):
			if (kind, name) == exclude:
				continue
			doc = frappe.get_doc(kind, name)
			if (
				doc.docstatus == 2
				or not doc.is_return
				or (kind == "Sales Invoice" and not doc.get("update_stock"))
			):
				continue
			if doc.company != request.company or doc.customer != request.customer:
				frappe.throw(_("A linked return receipt belongs to a different company or customer."))
			result.append(doc)
	return result


def committed_stock(request, exclude=None, posted_only=False):
	result = defaultdict(float)
	for doc in receipt_documents(request, exclude):
		if posted_only and doc.docstatus != 1:
			continue
		field = "dn_detail" if doc.doctype == "Delivery Note" else "sales_invoice_item"
		for row in doc.items:
			result[(doc.doctype, row.get(field))] += abs(flt(row.stock_qty))
	return result


def has_receipt_diversion(request):
	"""Share the direct/reverse diversion check between Desk and receipt validation."""
	return bool(
		request.get("shipment_diversion")
		or (
			request.get("name")
			and frappe.db.exists(
				"Shipment Diversion", {"return_request": request.name, "docstatus": ["!=", 2]}
			)
		)
	)


def _request(name):
	request = frappe.get_doc("Return Request", name, for_update=True)
	require_document_permission(request, "write")
	if request.docstatus != 1 or request.status in ("Closed", "Cancelled"):
		frappe.throw(_("Select a submitted, open Return Request."))
	if request.get("return_context") == "Depot" or has_receipt_diversion(request):
		frappe.throw(
			_(
				"Receipt outcomes apply to customer returns without a shipment diversion. Use the existing depot or diversion receipt workflow for these goods."
			)
		)
	if not request.return_warehouse:
		frappe.throw(_("Select the Return Warehouse before recording receipt outcomes."))
	if any(
		row.get("serial_no") or frappe.get_cached_value("Item", row.item_code, "has_serial_no")
		for row in request.items
	):
		frappe.throw(
			_(
				"Receipt outcomes currently support non-serialized items only. Serialized returns require explicit serial selection."
			)
		)
	keys = [source_key(row) for row in request.items]
	if len(keys) != len(set(keys)):
		frappe.throw(_("Resolve duplicate original item references before recording receipt outcomes."))
	return request


def _quantity(value, uom):
	try:
		quantity = float(value)
	except (TypeError, ValueError):
		frappe.throw(_("Enter a valid receipt quantity."))
	if not math.isfinite(quantity) or quantity < 0:
		frappe.throw(_("Receipt quantities must be finite and non-negative."))
	if frappe.get_cached_value("UOM", uom, "must_be_whole_number") and abs(quantity - round(quantity)) > 1e-6:
		frappe.throw(_("Enter a whole-number quantity for {0}.").format(uom))
	return quantity


def _refresh(request):
	from vuna_transport.services.execution.return_service import recalculate_return_request

	request.db_set("modified", now_datetime(), update_modified=True)
	recalculate_return_request(request.name)


@frappe.whitelist(methods=["GET"])
def get_receipt_outcome_context(return_request: str) -> dict:
	# Read-only context; mutations re-read and lock the request.
	request = frappe.get_doc("Return Request", return_request)
	require_document_permission(request, "write")
	values = totals(request)
	posted = committed_stock(request, posted_only=True)
	return {
		"warehouse": request.return_warehouse,
		"items": [
			{
				"name": row.name,
				"item_code": row.item_code,
				"item_name": row.item_name,
				"source_document": row.get("source_document")
				or request.get("delivery_note")
				or request.get("sales_invoice"),
				"uom": row.uom,
				"posted_qty": posted.get(source_key(row), 0) / (flt(row.conversion_factor) or 1),
				"undecided_qty": max(
					flt(row.requested_return_qty)
					- values[row.name]["received"]
					- values[row.name]["open"]
					- values[row.name]["declined"],
					0,
				),
			}
			for row in request.items
		],
		"documents": [
			{"doctype": d.doctype, "name": d.name, "docstatus": d.docstatus}
			for d in receipt_documents(request)
		],
	}


@frappe.whitelist(methods=["POST"])
def record_receipt_outcome(
	return_request: str,
	return_request_item: str,
	received_qty: float,
	refused_qty: float = 0,
	reason: str | None = None,
	custody: str | None = None,
	vehicle: str | None = None,
	custodian: str | None = None,
	remarks: str | None = None,
	request_id: str | None = None,
) -> str:
	"""Preserve the single-item API for existing callers."""
	return _record_receipt_outcomes(
		return_request,
		[
			{
				"return_request_item": return_request_item,
				"received_qty": received_qty,
				"refused_qty": refused_qty,
				"reason": reason,
				"custody": custody,
				"vehicle": vehicle,
				"custodian": custodian,
				"remarks": remarks,
			}
		],
		legacy_token=request_id,
	)[0]


@frappe.whitelist(methods=["POST"])
def record_receipt_outcomes(
	return_request: str,
	items: list[dict] | str,
	request_id: str | None = None,
) -> list[str]:
	"""Record one receiving decision across several items, or none if any row fails."""
	return _record_receipt_outcomes(return_request, items, batch_id=request_id)


def _prepare_receipt_outcome(request, item, data, token):
	received = _quantity(data.get("received_qty", 0), item.uom)
	refused = _quantity(data.get("refused_qty", 0), item.uom)
	reason, custody, vehicle = data.get("reason"), data.get("custody"), data.get("vehicle")
	custodian, remarks = (data.get("custodian") or "").strip(), data.get("remarks")
	prior = next(
		(row for row in request.get("receipt_outcomes") or [] if token and row.get("request_id") == token),
		None,
	)
	if prior:
		if (
			prior.return_request_item != item.name
			or flt(prior.received_qty) != received
			or flt(prior.refused_qty) != refused
			or prior.status == "Cancelled"
		):
			frappe.throw(_("This receipt action has already been used. Reopen the receipt dialog."))
		return None, prior.name
	values = totals(request)[item.name]
	if (
		received + refused <= 0
		or values["received"] + values["open"] + values["declined"] + received + refused
		> flt(item.requested_return_qty) + 1e-6
	):
		frappe.throw(_("The receipt decision exceeds the quantity still awaiting a decision."))
	if refused:
		if not reason or not frappe.db.exists("Rejection Reason", {"name": reason, "disabled": 0}):
			frappe.throw(_("Select an enabled Receipt Refusal Reason."))
		if custody not in ("Vehicle", "Customer", "Other") or not custodian:
			frappe.throw(_("Identify who holds the refused goods and their responsible person or location."))
		if custody == "Vehicle":
			if not vehicle:
				frappe.throw(_("Select the vehicle holding the refused goods."))
			require_document_permission(frappe.get_doc("Vehicle", vehicle), "read")
	return {
		"doctype": "Return Receipt Outcome",
		"parent": request.name,
		"parenttype": "Return Request",
		"parentfield": "receipt_outcomes",
		"docstatus": 1,
		"return_request_item": item.name,
		"item_code": item.item_code,
		"received_qty": received,
		"refused_qty": refused,
		"uom": item.uom,
		"conversion_factor": item.conversion_factor,
		"return_warehouse": request.return_warehouse,
		"reason": reason if refused else None,
		"custody": custody if refused else None,
		"vehicle": vehicle if refused and custody == "Vehicle" else None,
		"custodian": custodian if refused else None,
		"remarks": remarks,
		"status": "Recorded",
		"source_document_type": source_key(item)[0],
		"source_document": item.get("source_document")
		or request.get("delivery_note")
		or request.get("sales_invoice"),
		"recorded_by": frappe.session.user,
		"recorded_on": now_datetime(),
		"request_id": token,
	}, None


def _record_receipt_outcomes(return_request, items, batch_id=None, legacy_token=None):
	from hashlib import sha256

	request = _request(return_request)
	rows = frappe.parse_json(items) if isinstance(items, str) else items
	if not isinstance(rows, list) or not rows or len(rows) > len(request.items):
		frappe.throw(_("Select one or more return items, with one receipt decision per item."))
	owned = {row.name: row for row in request.items}
	seen, prepared, existing = set(), [], []
	for data in rows:
		if not isinstance(data, dict) or data.get("return_request_item") not in owned:
			frappe.throw(_("Select an item belonging to this Return Request."))
		item = owned[data["return_request_item"]]
		if item.name in seen:
			frappe.throw(_("Each return item can appear only once in a receipt batch."))
		seen.add(item.name)
		token = sha256(f"{batch_id}:{item.name}".encode()).hexdigest() if batch_id else legacy_token
		values, prior_name = _prepare_receipt_outcome(request, item, data, token)
		if prior_name:
			existing.append(prior_name)
		else:
			prepared.append(values)
	if existing:
		if len(existing) != len(rows):
			frappe.throw(
				_(
					"This receipt batch has already been recorded with different items. Reopen the receipt dialog."
				)
			)
		return existing

	# Validate the combined allowances before inserting any rows. This also permits
	# recording decisions for several items already present on an existing receipt.
	committed, decisions = committed_stock(request), totals(request)
	additions = {row["return_request_item"]: row["received_qty"] for row in prepared}
	for item in request.items:
		allowed = decisions[item.name]["received"] + additions.get(item.name, 0)
		if flt(committed.get(source_key(item))) > allowed * flt(item.conversion_factor) + 1e-6:
			frappe.throw(
				_(
					"Active return documents exceed this receipt decision. Record their received quantities too, or reduce/cancel the affected documents first."
				)
			)

	frappe.db.savepoint("receipt_outcome_batch")
	previous = frappe.flags.get("recording_return_receipt_outcome")
	try:
		frappe.flags.recording_return_receipt_outcome = True
		names = []
		for offset, values in enumerate(prepared, 1):
			values["idx"] = len(request.get("receipt_outcomes") or []) + offset
			outcome = frappe.get_doc(values)
			outcome.insert(ignore_permissions=True)
			names.append(outcome.name)
		_refresh(request)
	except Exception:
		frappe.db.rollback(save_point="receipt_outcome_batch")
		raise
	finally:
		frappe.flags.recording_return_receipt_outcome = previous
	return names


@frappe.whitelist(methods=["POST"])
def review_receipt_outcome(
	return_request: str,
	outcome: str,
	action: str,
	remarks: str,
	custody: str | None = None,
	custodian: str | None = None,
	custody_confirmed: bool = False,
) -> None:
	request = _request(return_request)
	row = next((r for r in request.get("receipt_outcomes") or [] if r.name == outcome), None)
	if not row or row.status == "Cancelled" or not (remarks or "").strip():
		frappe.throw(_("Select an active receipt outcome and explain the review decision."))
	if action == "Cancel":
		# A cancellation must never make posted or draft receipt quantities unauthorised.
		remaining = [r for r in request.receipt_outcomes if r.name != row.name]
		view = frappe._dict(receipt_outcomes=remaining)
		limits = totals(view)
		committed = committed_stock(request)
		if any(
			flt(committed.get(source_key(item)))
			> limits[item.name]["received"] * flt(item.conversion_factor) + 1e-6
			for item in request.items
		):
			frappe.throw(
				_("Reduce or cancel the related return documents before cancelling this receipt decision.")
			)
		row.db_set(
			{
				"status": "Cancelled",
				"cancelled_by": frappe.session.user,
				"cancelled_on": now_datetime(),
				"cancellation_reason": remarks,
			},
			update_modified=False,
		)
	elif action in ("Return Declined", "Re-presented for Receipt"):
		if not set(frappe.get_roles()) & {"System Manager", "Stock Manager", "Transport Manager"}:
			frappe.throw(
				_("A stock or transport manager must resolve receipt refusals."), frappe.PermissionError
			)
		if not row.refused_qty or row.resolution:
			frappe.throw(_("Select an unresolved refusal."))
		if action == "Return Declined" and (
			custody not in ("Customer", "Other") or not (custodian or "").strip() or not custody_confirmed
		):
			frappe.throw(
				_(
					"Confirm the final custodian of declined goods. Goods still on a vehicle cannot be closed as declined."
				)
			)
		row.db_set(
			{
				"resolution": action,
				"resolution_custody": custody if action == "Return Declined" else None,
				"resolution_custodian": custodian if action == "Return Declined" else None,
				"resolution_remarks": remarks,
				"resolved_by": frappe.session.user,
				"resolved_on": now_datetime(),
			},
			update_modified=False,
		)
	else:
		frappe.throw(_("Choose a supported receipt review action."))
	_refresh(request)


def guard_history(request):
	previous = request.get_doc_before_save()

	def snapshot(rows):
		# Frappe updates these child metadata fields on any normal parent save.
		return [
			{key: value for key, value in row.as_dict().items() if key not in ("modified", "modified_by")}
			for row in rows
		]

	old = snapshot(previous.get("receipt_outcomes") or []) if previous else []
	new = snapshot(request.get("receipt_outcomes") or [])
	# Desk serializes datetimes to strings and whole-valued floats to integers.
	# Compare their canonical values, not their wire representation.
	if frappe.parse_json(frappe.as_json(old)) != frappe.parse_json(frappe.as_json(new)):
		frappe.throw(_("Receipt history cannot be edited directly. Use the receipt outcome actions."))


def validate_receipt_document(doc, request):
	if not request.get("receipt_outcomes") or not doc.get("is_return"):
		return
	if doc.doctype == "Sales Invoice" and not doc.get("update_stock"):
		return
	if doc.docstatus == 2:
		return
	items = {source_key(row): row for row in request.items}
	used = defaultdict(float, committed_stock(request, (doc.doctype, doc.name)))
	field = "dn_detail" if doc.doctype == "Delivery Note" else "sales_invoice_item"
	for row in doc.items:
		key = (doc.doctype, row.get(field))
		item = items.get(key)
		if not item:
			frappe.throw(_("Return document items must belong to the recorded receipt outcomes."))
		used[key] += abs(flt(row.stock_qty))
		if used[key] > receipt_stock_limit(request, item) + 1e-6:
			frappe.throw(
				_(
					"The return quantity exceeds the quantity received for return. Record a further receipt outcome instead of receiving refused goods."
				)
			)


def apply_state(request, state):
	if not request.get("receipt_outcomes"):
		return state
	values = totals(request)
	declined = sum(value["declined"] for value in values.values())
	state["receipt_declined_by_item"] = {name: v["declined"] for name, v in values.items()}
	state["refused_qty"] = sum(v["refused"] for v in values.values())
	state["open_refused_qty"] = sum(v["open"] for v in values.values())
	state["return_difference_qty"] = max(
		flt(state["expected_return_qty"]) - flt(state["returned_qty"]) - declined, 0
	)
	if (
		request.docstatus == 1
		and state["status"] in ("Resolved", "Closed")
		and (state["return_difference_qty"] > 1e-6 or state["open_refused_qty"] > 1e-6)
	):
		state["status"] = "Awaiting Receipt"
	if state["status"] == "Awaiting Sales Return" and state["open_refused_qty"] > 1e-6:
		state["status"] = "Awaiting Receipt"
	return state
