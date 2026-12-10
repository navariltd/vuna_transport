"""Allow verified hub custody legs, preserving ERPNext's normal trip guards."""

import frappe
from frappe import _


class HubHandoverTripMixin:
	def validate_delivery_notes_not_on_other_trips(self):
		if self.get("vuna_transport_handover"):
			from vuna_transport.services.execution.handover_allocation_service import validate_trip

			validate_trip(self)
			return
		if self.get("vuna_hub_handover") and frappe.db.exists(
			"Transport Handover", {"name": self.vuna_hub_handover, "incoming_trip": self.name, "docstatus": 1}
		):
			return
		return super().validate_delivery_notes_not_on_other_trips()

	def update_delivery_notes(self, delete=False, delivery_notes=None):
		# Historical incoming trips must not take back a DN's current execution
		# pointer when an unrelated submitted field is updated later.
		if self.get("vuna_hub_handover"):
			return
		return super().update_delivery_notes(delete=delete, delivery_notes=delivery_notes)

	def update_status(self):
		if self.docstatus == 1 and self.get("vuna_hub_handover"):
			self.db_set("status", "Completed")
			return
		return super().update_status()
