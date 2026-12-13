import frappe
from frappe.model.document import Document

from vuna_transport.services.demand.transport_demand_service import validate_transport_demand


class TransportDemand(Document):
	def onload(self):
		if self.movement_type == "Supplier Pickup" and self.source_document_type == "Purchase Order":
			from vuna_transport.services.demand.delivery_method_service import get_delivery_method_workflow

			method = frappe.db.get_value("Purchase Order", self.source_document, "vuna_delivery_method")
			self.set_onload(
				"supplier_requires_planning", get_delivery_method_workflow(method).requires_transport_planning
			)

	@frappe.whitelist()
	def create_load(self, source_warehouse: str | None = None):
		self.check_permission("read")
		from vuna_transport.services.planning.transport_load_service import (
			create_transport_load_from_demands,
			get_committed_quantities,
		)

		committed = get_committed_quantities([row.name for row in self.items])
		if self.movement_type == "Supplier Pickup":
			from vuna_transport.services.planning.supplier_load_service import available_items

			return create_transport_load_from_demands(available_items(self))
		if self.movement_type == "Customer Delivery":
			from vuna_transport.services.planning.customer_demand_load_service import get_load_items

			return create_transport_load_from_demands(
				get_load_items(self.name), source_warehouse=source_warehouse
			)
		return create_transport_load_from_demands(
			[
				{
					"transport_demand": self.name,
					"transport_demand_item": row.name,
					"allocated_quantity": (row.stock_qty - committed.get(row.name, 0))
					/ row.conversion_factor,
				}
				for row in self.items
				if row.stock_qty > committed.get(row.name, 0)
			],
			source_warehouse=source_warehouse,
		)

	def validate(self):
		validate_transport_demand(self)

	def on_submit(self):
		self.db_set("status", "Open")
		from vuna_transport.services.planning.demand_lifecycle_service import sync_demand_allocations

		sync_demand_allocations([self.name])
		self.refresh_return_progress()

	def on_cancel(self):
		self.db_set("status", "Cancelled")
		self.refresh_return_progress()

	def refresh_return_progress(self):
		if self.get("source_document_type") == "Return Request" and self.get("source_document"):
			from vuna_transport.services.execution.return_service import recalculate_return_request

			recalculate_return_request(self.source_document)

	def before_cancel(self):
		from vuna_transport.services.planning.demand_lifecycle_service import lock_demands

		lock_demands([self.name])
		loads = frappe.db.sql(
			"""select distinct l.name from `tabTransport Load Item` i
			join `tabTransport Load` l on l.name = i.parent
			where i.transport_demand = %s and l.docstatus in (0, 1)""",
			self.name,
		)
		if loads:
			frappe.throw(
				frappe._("Cancel or remove linked Transport Load allocations before cancelling this demand.")
			)
