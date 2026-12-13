from frappe.model.document import Document

from vuna_transport.services.execution import transport_handover_service as service


class TransportHandover(Document):
	def validate(self):
		service.validate_receipt(self)

	def on_submit(self):
		service.confirm_receipt(self)

	def before_cancel(self):
		service.cancel_receipt(self)
