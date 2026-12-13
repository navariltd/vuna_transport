"""Audited, immediately effective changes to a Vehicle's costing structure."""

from html import escape

import frappe
from frappe import _
from frappe.utils import now_datetime

from vuna_transport.services.shared.security_service import require_document_permission


def guard_vehicle_change(doc, method=None):
	if doc.is_new():
		return
	current = frappe.db.get_value("Vehicle", doc.name, "vuna_transport_cost_structure", for_update=True)
	if current and current != doc.get("vuna_transport_cost_structure"):
		frappe.throw(
			_("Use Actions > Change Cost Structure to change or replace this Vehicle's cost structure.")
		)


def validate_change(change):
	vehicle = frappe.get_doc("Vehicle", change.vehicle, for_update=True)
	require_document_permission(vehicle, "write")
	current = vehicle.get("vuna_transport_cost_structure")
	if not current:
		frappe.throw(_("Set the initial Cost Structure on the Vehicle before recording a change."))
	previous = frappe.db.get_value(
		"Vehicle Cost Structure Change",
		{"vehicle": vehicle.name, "docstatus": 1},
		["name", "effective_on"],
		order_by="effective_on desc, creation desc",
		as_dict=True,
		for_update=True,
	)
	previous_name = previous.name if previous else None
	if change.is_new():
		change.previous_cost_structure = current
		change.previous_change = previous_name
	elif change.previous_cost_structure != current or (change.previous_change or None) != previous_name:
		frappe.throw(
			_("The Vehicle's cost structure changed after this document was prepared. Create a new change.")
		)
	change.company = vehicle.company
	if not change.new_cost_structure:
		frappe.throw(_("Select a New Cost Structure."))
	if change.new_cost_structure == current:
		frappe.throw(_("The New Cost Structure must differ from the current structure."))
	from vuna_transport.services.fleet.fleet_service import _validate_vehicle_cost_structure

	require_document_permission(frappe.get_doc("Transport Cost Structure", change.new_cost_structure), "read")
	# Reuse the Vehicle's company, owner, submission and disabled-state rules.
	_validate_vehicle_cost_structure(
		frappe._dict(
			company=vehicle.company,
			vuna_vehicle_owner=vehicle.get("vuna_vehicle_owner"),
			vuna_transport_cost_structure=change.new_cost_structure,
		)
	)
	if change.docstatus == 0:
		# Audit values are assigned by the server on submission, not by callers.
		change.effective_on = None
		change.applied_by = None


def prepare_change(change):
	validate_change(change)
	change.effective_on = now_datetime()
	change.applied_by = frappe.session.user


def apply_change(change):
	frappe.db.set_value("Vehicle", change.vehicle, "vuna_transport_cost_structure", change.new_cost_structure)
	frappe.clear_document_cache("Vehicle", change.vehicle)
	frappe.get_doc("Vehicle", change.vehicle).add_comment(
		"Info",
		_("Cost Structure changed from {0} to {1} through {2}.").format(
			escape(change.previous_cost_structure),
			escape(change.new_cost_structure),
			escape(change.name),
		),
	)


def reject_reversal(change):
	frappe.throw(_("Applied cost structure changes cannot be cancelled. Record a new change to reverse it."))
