import frappe
from frappe import _
from frappe.model.document import Document


class ShipmentDiversionReallocation(Document):
	"""Immutable custody evidence, created and reversed only through checked operations."""

	def validate(self):
		self._require_operation()

	def before_submit(self):
		self._require_operation()

	def before_cancel(self):
		self._require_operation()

	def on_trash(self):
		frappe.throw(_("Vehicle handover history cannot be deleted."))

	def _require_operation(self):
		if not self.flags.reallocation_operation:
			frappe.throw(_("Use the Shipment Diversion handover actions to change custody."))
