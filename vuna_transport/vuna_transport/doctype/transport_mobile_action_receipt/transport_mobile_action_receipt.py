"""Server-owned, immutable receipt committed with its mobile business action."""

import frappe
from frappe import _
from frappe.model.document import Document


class TransportMobileActionReceipt(Document):
	def autoname(self):
		# Scope digest is supplied only by the internal action service.
		self.name = self.get("receipt_key")

	def validate(self):
		if not self.is_new():
			frappe.throw(_("Mobile action receipts cannot be changed."))

	def on_trash(self):
		frappe.throw(_("Mobile action receipts cannot be deleted; retries depend on them."))
