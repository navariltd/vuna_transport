"""Explicit rejection location choices without editable custody history."""

import frappe
from frappe import _
from frappe.utils import flt

PARTIES = {
	"Still With Vehicle": "Driver",
	"Left With Customer": "Customer",
	"Held By Transporter": "Transporter",
	"Returned To Depot": "Company",
	"Transferred To Another Vehicle": "Driver",
	"Split Custody": "Company",
}
TERMINAL = ("Closed", "Cancelled", "Resolved")
EVENT_FIELDS = (
	"event_on",
	"from_custody",
	"to_custody",
	"responsible_party",
	"user",
	"remarks",
	"reference_doctype",
	"reference_name",
)


def customer_rejection(request):
	return bool(request.get("proof_of_delivery") and request.get("return_context") != "Depot")


def validate_pod_goods_location(pod, required=False):
	if not any(flt(row.ordered_qty) > flt(row.delivered_qty) for row in pod.items):
		pod.goods_location = None
		return
	value = getattr(pod, "goods_location", None)
	if value is not None and value != "" and (not isinstance(value, str) or value not in PARTIES):
		frappe.throw(_("Select a valid Goods Location for the rejected goods."))
	if required and not value:
		frappe.throw(_("Select Goods Location for the rejected goods before confirming delivery."))


def apply_mobile_goods_location(pod, payload):
	# Older installed apps and queued proofs remain syncable, but never gain an
	# invented custody confirmation. Desk must confirm those return requests.
	if "goods_location" not in payload:
		return
	pod.goods_location = payload.get("goods_location")
	validate_pod_goods_location(pod, required=True)


def location_locked(request):
	if request.docstatus == 2 or request.get("status") in TERMINAL:
		return True
	if request.get("return_context") == "Depot" or request.get("shipment_diversion"):
		return True
	if any(row.get("status") != "Cancelled" for row in request.get("receipt_outcomes") or []):
		return True
	if not request.get("name") or request.is_new():
		return False
	for kind, field in (
		("Shipment Diversion", "return_request"),
		("Delivery Note", "vuna_return_request"),
		("Sales Invoice", "vuna_return_request"),
		("Stock Entry", "vuna_return_request"),
		("Return Inspection", "return_request"),
	):
		if frappe.db.exists(kind, {field: request.name, "docstatus": ["!=", 2]}):
			return True
	# Keep older receipts that only have a forward link protected as well.
	for kind, field in (("Delivery Note", "return_stock_document"), ("Sales Invoice", "credit_note")):
		if request.get(field) and frappe.db.get_value(kind, request.get(field), "docstatus") in (0, 1):
			return True
	return False


def editable_location(request):
	return bool(customer_rejection(request) and not location_locked(request))


def _history(rows):
	return [tuple(str(row.get(field) or "") for field in EVENT_FIELDS) for row in rows or []]


def validate_goods_location(request):
	previous = request.get_doc_before_save()
	if not customer_rejection(request) and not (previous and customer_rejection(previous)):
		if (
			previous
			and request.get("proof_of_delivery")
			and (
				(request.get("custody") or "") != (previous.get("custody") or "")
				or _history(request.get("custody_events")) != _history(previous.get("custody_events"))
			)
		):
			frappe.throw(_("Goods Location for depot receipts is controlled by the linked receipt workflow."))
		return
	if previous:
		# Serialize with diversion/receipt creation, which locks the same return case.
		frappe.db.get_value("Return Request", request.name, "name", for_update=True)
	if _history(request.get("custody_events")) != _history(
		previous.get("custody_events") if previous else []
	):
		frappe.throw(_("Goods location history cannot be edited directly."))
	old = previous.get("custody") if previous else None
	current = request.get("custody")
	changed = (old or "") != (current or "")
	locked = location_locked(previous or request)
	if changed and locked:
		frappe.throw(_("Goods Location cannot change after diversion, receiving or stock work has started."))
	if not customer_rejection(request):
		return
	# POD submission must still be able to create an unconfirmed draft.
	# A dispatcher must choose explicitly on its next save or submission.
	if not locked and (previous or request.docstatus == 1) and current not in PARTIES:
		frappe.throw(_("Select Goods Location before saving or submitting this Return Request."))
	if current and current not in PARTIES and changed:
		frappe.throw(_("Select a confirmed Goods Location; Unknown is not a location confirmation."))
	if locked or not current:
		return
	history = request.get("custody_events") or []
	if changed or not history or history[-1].get("to_custody") != current:
		request.responsible_party = PARTIES[current]
		request.append_custody_event(old, current, request.responsible_party)
