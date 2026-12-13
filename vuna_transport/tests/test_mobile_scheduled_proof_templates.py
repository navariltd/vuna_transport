"""Download templates before offline start; never relax posting dependencies."""

from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import return_pickup_service as pickups
from vuna_transport.services.execution import transfer_proof_service as transfers


class TestScheduledProofTemplates(TestCase):
	def test_return_pickup_template_needs_no_start_or_draft_write(self):
		trip = frappe._dict(name="TRIP", vuna_actual_start=None)
		task = frappe._dict(name="TASK", company="Company", delivery_trip="TRIP", task_type="Return Pickup")
		proof = frappe._dict(update=Mock(), set=Mock(), insert=Mock(), submit=Mock())
		with (
			patch.object(
				pickups, "pickup_context", return_value=(trip, None, frappe._dict(name="RETURN"), None)
			),
			patch.object(pickups, "planned_pickup_items", return_value=[{"item_code": "ITEM"}]),
			patch.object(frappe.db, "get_value", return_value=None),
			patch.object(frappe, "new_doc", return_value=proof),
		):
			self.assertIs(transfers.prepare_proof(task), proof)
		proof.insert.assert_not_called()
		proof.submit.assert_not_called()
		with (
			patch(
				"vuna_transport.services.execution.transfer_execution_service._lock_task", return_value=task
			),
			patch.object(
				pickups, "pickup_context", return_value=(trip, None, frappe._dict(name="RETURN"), None)
			),
			patch.object(frappe.db, "get_value"),
		):
			proof.flags, proof.transport_trip_task = frappe._dict(ignore_permissions=True), task.name
			with self.assertRaisesRegex(frappe.ValidationError, "Start the assigned trip"):
				pickups.validate_pickup_proof(proof)

	def test_transfer_receipt_template_needs_no_start_but_submission_does(self):
		trip = frappe._dict(name="TRIP", vuna_actual_start=None)
		task = frappe._dict(
			name="TASK", company="Company", delivery_trip="TRIP", task_type="Transfer Receipt"
		)
		stock = frappe._dict(name="DISPATCH")
		proof = frappe._dict(set=Mock(), insert=Mock(), submit=Mock())
		with (
			patch.object(transfers, "proof_context", return_value=(trip, stock)),
			patch.object(transfers, "planned_proof_items", return_value=[]),
			patch("vuna_transport.services.execution.warehouse_receipt_service.assert_no_manual_receipt"),
			patch.object(frappe.db, "get_value", return_value=None),
			patch.object(frappe, "new_doc", return_value=proof),
		):
			self.assertIs(transfers.prepare_proof(task), proof)
		proof.insert.assert_not_called()
		proof.submit.assert_not_called()
		with (
			patch.object(transfers, "_lock_task", return_value=task),
			patch.object(transfers, "proof_context", return_value=(trip, stock)),
			patch("vuna_transport.services.execution.warehouse_receipt_service.assert_no_manual_receipt"),
			patch.object(frappe.db, "get_value", return_value=None),
		):
			proof.flags, proof.transport_trip_task = frappe._dict(ignore_permissions=True), task.name
			proof.get_doc_before_save = Mock(return_value=None)
			with self.assertRaisesRegex(frappe.ValidationError, "Start the trip"):
				transfers.validate_proof(proof)
