# Copyright (c) 2026, Vuna Transport contributors and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class DispatchPlanningFilter(Document):
	def validate(self):
		if self.disabled:
			return
		from vuna_transport.services.planning.dispatch_filter_service import (
			canonical_filter_field,
			get_field_definition,
		)

		definition = get_field_definition(self.field_key)
		if not definition:
			frappe.throw(
				_("Filter field {0} is unavailable or not permitted for Dispatch Planning.").format(
					self.field_key
				)
			)
		others = frappe.get_all(
			"Dispatch Planning Filter",
			filters={
				"disabled": 0,
				"name": ["!=", self.name],
			},
			pluck="field_key",
		)
		if any(canonical_filter_field(key) == canonical_filter_field(self.field_key) for key in others):
			frappe.throw(
				_("An active Dispatch Planning Filter for {0} already exists.").format(self.field_key)
			)


@frappe.whitelist()
def get_available_fields() -> dict:
	from vuna_transport.services.planning import customer_planning_source as source
	from vuna_transport.services.planning.dispatch_filter_service import eligible_filter_fields
	from vuna_transport.services.shared.security_service import require_doctype_permission

	require_doctype_permission("Dispatch Planning Filter", "read")
	require_doctype_permission(source.doctype(), "read")
	return {
		"doctype": source.doctype(),
		"fields": [{"fieldname": key, **definition} for key, definition in eligible_filter_fields().items()],
	}
