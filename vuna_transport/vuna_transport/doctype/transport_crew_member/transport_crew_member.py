# Copyright (c) 2026, Vuna Transport contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class TransportCrewMember(Document):
	def validate(self):
		self.crew_member_name = (self.crew_member_name or "").strip()
		if not self.crew_member_name:
			frappe.throw(_("Enter the crew member's name."))
