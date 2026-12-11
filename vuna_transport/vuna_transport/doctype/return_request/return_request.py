# Copyright (c) 2026, Yovuna Technologies Limited and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime

from vuna_transport.services.execution.return_service import (
	recalculate_return_request,
	validate_return_request,
)


class ReturnRequest(Document):
	def onload(self):
		from vuna_transport.services.execution.return_action_service import get_return_action_context
		from vuna_transport.services.execution.return_receipt_outcome_service import has_receipt_diversion

		self.set_onload("has_receipt_diversion", has_receipt_diversion(self))
		self.set_onload("return_actions", get_return_action_context(self))
		from vuna_transport.services.execution.return_goods_location_service import editable_location

		self.set_onload("goods_location_editable", editable_location(self))

	def before_validate(self):
		if self.docstatus == 0 and self.is_new() and not self.return_warehouse:
			from vuna_transport.services.execution.return_defaults_service import default_return_warehouse

			self.return_warehouse = default_return_warehouse(self.company)

	def before_insert(self):
		if not self.process_version:
			self.process_version = "Custody and Inspection"
		if self.custody and not (self.proof_of_delivery and self.return_context != "Depot"):
			self.append_custody_event(
				None, self.custody, self.responsible_party, _("Initial custody recorded.")
			)

	def validate(self):
		from vuna_transport.services.execution.return_goods_location_service import validate_goods_location

		validate_goods_location(self)
		from vuna_transport.services.execution.return_receipt_outcome_service import guard_history

		guard_history(self)
		from vuna_transport.services.execution.return_reference_service import (
			apply_legacy_reference_metadata,
			guard_phase_one_sources,
		)

		if (
			(self.docstatus == 0 or len(self.get("source_documents") or []) > 1)
			and self.get("source_documents")
			and not self.get("proof_of_delivery")
			and not self.get("shipment_diversion")
		):
			from vuna_transport.services.execution.return_source_items_service import validate_source_draft

			validate_source_draft(self)
			return
		guard_phase_one_sources(self)
		if (
			self.docstatus == 1
			and self.get("source_documents")
			and not self.get("proof_of_delivery")
			and not self.get("shipment_diversion")
		):
			from vuna_transport.services.execution.return_source_items_service import (
				prepare_single_source_submission,
			)

			prepare_single_source_submission(self)
		validate_return_request(self)
		apply_legacy_reference_metadata(self)

	@frappe.whitelist(methods=["POST"])
	def get_items(self):
		from vuna_transport.services.execution.return_source_items_service import populate_source_items

		return populate_source_items(self)

	def before_update_after_submit(self):
		from vuna_transport.services.execution.return_goods_location_service import validate_goods_location

		validate_goods_location(self)
		from vuna_transport.services.execution.return_pickup_address_service import guard_approved_addresses

		guard_approved_addresses(self)
		from vuna_transport.services.execution.return_receipt_outcome_service import guard_history

		guard_history(self)
		from vuna_transport.services.demand.delivery_method_service import validate_source_delivery_method
		from vuna_transport.services.execution.multi_source_return_service import (
			refresh_document_index,
			uses_document_workflow,
			validate_approved_sources,
		)
		from vuna_transport.services.execution.return_reference_service import (
			apply_legacy_reference_metadata,
			guard_phase_one_sources,
		)

		if uses_document_workflow(self) or uses_document_workflow(self.get_doc_before_save()):
			from vuna_transport.services.execution.return_followup_service import restore_source_decisions

			validate_approved_sources(self)
			restore_source_decisions(self)
			validate_source_delivery_method(self)
			refresh_document_index(self)
			return
		guard_phase_one_sources(self)
		previous = self.get_doc_before_save()
		if previous:
			approved = {row.name: row for row in previous.items}
			for row in self.items:
				source = approved.get(row.name)
				if not source or any(
					row.get(field) != source.get(field) for field in ("uom", "stock_uom", "conversion_factor")
				):
					frappe.throw(
						_("The UOM and conversion factor cannot change after Return Request submission.")
					)
		validate_source_delivery_method(self)
		apply_legacy_reference_metadata(self)

	def on_submit(self):
		recalculate_return_request(self.name)
		from vuna_transport.services.execution.multi_source_return_service import (
			uses_document_workflow,
		)

		if uses_document_workflow(self) and self.return_context != "Depot":
			return
		if self.return_context == "Depot":
			if self.get("shipment_diversion") and frappe.db.exists(
				"Stock Entry", {"vuna_return_request": self.name, "docstatus": 1}
			):
				frappe.throw(
					_(
						"Cancel the linked receiving Stock Entries before cancelling this diversion return case."
					)
				)
			from vuna_transport.services.demand.source_policy_service import automatically_create_from_source

			automatically_create_from_source(self)

	def before_cancel(self):
		if any(row.status != "Cancelled" for row in self.get("receipt_outcomes") or []):
			frappe.throw(_("Cancel the receipt outcomes before cancelling this Return Request."))
		from vuna_transport.services.execution.multi_source_return_service import (
			guard_request_cancellation,
			uses_document_workflow,
		)

		if uses_document_workflow(self):
			guard_request_cancellation(self)
		from vuna_transport.services.execution.direct_return_pickup_service import guard_return_cancellation

		guard_return_cancellation(self)
		if self.return_context == "Depot":
			if self.get("shipment_diversion") and frappe.db.exists(
				"Shipment Diversion", {"previous_diversion": self.shipment_diversion, "docstatus": ["!=", 2]}
			):
				frappe.throw(
					_("Cancel the follow-up diversions before cancelling this rejection Return Request.")
				)
			if frappe.db.exists("Return Inspection", {"return_request": self.name, "docstatus": ["!=", 2]}):
				frappe.throw(_("Cancel or delete depot Return Inspections before cancelling this request."))
			from vuna_transport.services.execution.depot_return_service import depot_return_state

			if depot_return_state(self)["returned_qty"]:
				frappe.throw(_("Cancel the receiving Stock Entries before cancelling this depot return."))
			from vuna_transport.services.planning.demand_lifecycle_service import guard_source_cancellation

			guard_source_cancellation(self)
		self.ignore_linked_doctypes = ["Proof of Delivery", "Transport Trip Task"]
		if self.process_version == "Custody and Inspection":
			self.ignore_linked_doctypes.append("Return Inspection")
		for doctype, fieldname, label in (
			("Delivery Note", "return_stock_document", _("Sales Return")),
			("Sales Invoice", "credit_note", _("Credit Note")),
			("Sales Order", "replacement_sales_order", _("Replacement Sales Order")),
			("Payment Entry", "refund_payment_entry", _("Refund Payment Entry")),
		):
			name = self.get(fieldname)
			if not name:
				continue
			docstatus = frappe.db.get_value(doctype, name, "docstatus")
			if docstatus == 0:
				frappe.throw(
					_("Delete draft {0} {1} before cancelling this Return Request.").format(label, name)
				)
			if docstatus == 1:
				frappe.throw(_("Cancel {0} {1} before cancelling this Return Request.").format(label, name))

	def on_cancel(self):
		from vuna_transport.services.execution.unplanned_pickup_service import unlink_collection_cases

		unlink_collection_cases(self)
		self.unlink_proof_of_delivery()
		self.db_set("status", "Cancelled", update_modified=False)

	def on_trash(self):
		from vuna_transport.services.execution.unplanned_pickup_service import unlink_collection_cases

		unlink_collection_cases(self)
		self.unlink_proof_of_delivery()

	def unlink_proof_of_delivery(self):
		"""Clear the convenience backlink without weakening return lineage checks."""
		if not self.proof_of_delivery:
			return
		linked_request = frappe.db.get_value("Proof of Delivery", self.proof_of_delivery, "return_request")
		if linked_request == self.name:
			frappe.db.set_value(
				"Proof of Delivery",
				self.proof_of_delivery,
				"return_request",
				None,
				update_modified=False,
			)

	def append_custody_event(self, from_custody, to_custody, responsible_party=None, remarks=None):
		self.append(
			"custody_events",
			{
				"event_on": now_datetime(),
				"from_custody": from_custody,
				"to_custody": to_custody,
				"responsible_party": responsible_party,
				"user": frappe.session.user,
				"remarks": remarks,
				"reference_doctype": self.doctype,
				"reference_name": self.name,
			},
		)
