import frappe
from frappe import _
from frappe.model.document import Document


class ReturnReceiptOutcome(Document):
	def validate(self):
		if not frappe.flags.get("recording_return_receipt_outcome"):
			frappe.throw(
				_("Use the Return Request receipt actions to record outcomes."), frappe.PermissionError
			)

	def on_trash(self):
		frappe.throw(_("Receipt outcomes are audit records. Cancel the outcome instead of deleting it."))
