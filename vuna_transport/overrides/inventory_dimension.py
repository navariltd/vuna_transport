"""Keep the vehicle inventory dimension off planning and POD child tables."""

import frappe
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import create_dimension_custom_fields


class TransportVehicleDimensionMixin:
	def add_custom_fields(self):
		from vuna_transport.services.execution.vehicle_inventory_service import DIMENSION, FIELD

		if self.dimension_name != DIMENSION:
			return super().add_custom_fields()
		# ERPNext's generic discovery also finds custom planning tables containing
		# batch/serial fields. Those are not stock vouchers and need no dimensions.
		custom = {}
		for doctype in (
			"Stock Entry Detail",
			"Delivery Note Item",
			"Sales Invoice Item",
			"POS Invoice Item",
			"Purchase Receipt Item",
			"Purchase Invoice Item",
			"Packed Item",
			"Stock Reconciliation Item",
			"Subcontracting Receipt Item",
			"Subcontracting Receipt Supplied Item",
		):
			if not frappe.db.exists("DocType", doctype):
				continue
			fields = self.get_dimension_fields(doctype)
			self.add_transfer_field(doctype, fields)
			missing = [
				field for field in fields if not frappe.get_meta(doctype).has_field(field["fieldname"])
			]
			if missing:
				custom[doctype] = missing
		for doctype in ("Stock Ledger Entry", "Stock Closing Balance"):
			if not frappe.get_meta(doctype).has_field(FIELD):
				custom[doctype] = [
					{
						"fieldname": FIELD,
						"fieldtype": "Link",
						"options": "Vehicle",
						"label": "Transport Vehicle",
						"search_index": 1,
						"insert_after": self.get_insert_after_fieldname(doctype),
					}
				]
		create_dimension_custom_fields(custom)
