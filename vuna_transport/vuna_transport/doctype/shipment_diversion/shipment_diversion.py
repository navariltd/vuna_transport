import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime

from vuna_transport.services.execution.shipment_diversion_documents import guard_diversion_cancellation
from vuna_transport.services.execution.shipment_diversion_service import validate_shipment_diversion


class ShipmentDiversion(Document):
	def onload(self):
		from vuna_transport.services.execution.shipment_diversion_reallocation import execution_view

		if (
			self.docstatus != 1
			or self.get("execution_task")
			or self.status != "Approved"
			or self.get("previous_diversion")
		):
			return
		trip = frappe.get_doc("Delivery Trip", self.delivery_trip)
		view = execution_view(self)
		self.set_onload(
			"reallocation_available",
			trip.docstatus == 1
			and trip.status != "Cancelled"
			and (
				(trip.get("vuna_current_vehicle") or trip.vehicle) != view.vehicle
				or (trip.get("vuna_current_driver") or trip.driver) != view.driver
			),
		)

	def validate(self):
		validate_shipment_diversion(self)
		self.status = "Approved" if self.docstatus == 1 else "Draft"
		if self.docstatus == 0:
			self.approved_by = self.approved_on = None

	def before_submit(self):
		self.approved_by = frappe.session.user
		self.approved_on = now_datetime()

	def on_cancel(self):
		self.db_set("status", "Cancelled", update_modified=False)

	def before_cancel(self):
		guard_diversion_cancellation(self)
