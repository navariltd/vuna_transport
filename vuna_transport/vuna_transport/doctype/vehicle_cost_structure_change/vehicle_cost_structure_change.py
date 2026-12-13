# Copyright (c) 2026, Yovuna Technologies Limited and contributors

from frappe.model.document import Document

from vuna_transport.services.fleet.vehicle_cost_structure_service import (
	apply_change,
	prepare_change,
	reject_reversal,
	validate_change,
)


class VehicleCostStructureChange(Document):
	def validate(self):
		validate_change(self)

	def before_submit(self):
		prepare_change(self)

	def on_submit(self):
		apply_change(self)

	def before_cancel(self):
		reject_reversal(self)
