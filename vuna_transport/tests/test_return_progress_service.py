"""Return badges must describe verified progress, not imply stock was received."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import frappe

from vuna_transport.services.execution import return_progress_service as progress


def document(**values):
	return SimpleNamespace(**values, get=values.get)


class TestReturnProgress(TestCase):
	def setUp(self):
		self.request = document(
			name="RR",
			docstatus=1,
			return_context="Customer",
			items=[
				document(name="A", requested_return_qty=10, conversion_factor=12),
				document(name="B", requested_return_qty=2, conversion_factor=1),
			],
		)
		self.state = {"status": "Awaiting Sales Return", "returned_qty": 0, "return_difference_qty": 12}

	def stage(self, collected):
		return progress.pickup_stage(self.request, self.state, collected)["status"]

	def test_manual_return_has_no_pickup_prerequisite(self):
		self.assertEqual(self.stage(None), "Awaiting Sales Return")

	def test_assigned_but_unconfirmed_pickup(self):
		self.assertEqual(self.stage({}), "Awaiting Pickup")

	def test_partial_pickup_requires_every_source_row_in_stock_units(self):
		self.assertEqual(self.stage({"A": 60, "B": 2}), "Partially Collected")
		self.assertEqual(self.stage({"A": 122}), "Partially Collected")
		self.assertEqual(self.stage({"A": 120, "B": 2}), "Awaiting Sales Return")

	def test_declined_quantities_do_not_leave_pickup_permanently_pending(self):
		self.state["receipt_declined_by_item"] = {"A": 4, "B": 2}
		self.assertEqual(self.stage({"A": 72}), "Awaiting Sales Return")

	def test_partial_receipt_is_not_misrepresented_as_complete(self):
		self.state.update(returned_qty=4, return_difference_qty=8)
		self.assertEqual(self.stage({"A": 120, "B": 2}), "Partially Received")
		self.assertEqual(self.stage(None), "Partially Received")

	def test_drafts_and_later_downstream_stages_keep_their_authority(self):
		for status in (
			"Draft",
			"Cancelled",
			"Closed",
			"Resolved",
			"Awaiting Return Submission",
			"Awaiting Inspection",
			"Awaiting Disposition",
			"Awaiting Commercial Resolution",
		):
			with self.subTest(status=status):
				self.state["status"] = status
				self.assertEqual(self.stage({}), status)
		self.request.docstatus = 0
		self.state["status"] = "Awaiting Sales Return"
		self.assertEqual(self.stage({}), "Awaiting Sales Return")

	def test_cancelled_assignments_and_draft_proofs_are_not_collection_evidence(self):
		with (
			patch.object(progress.frappe, "get_all", return_value=[]) as query,
			patch("vuna_transport.services.execution.return_followup_service.collection_stock") as collected,
		):
			self.assertEqual(
				progress.apply_pickup_stage(self.request, self.state)["status"], "Awaiting Sales Return"
			)
			collected.assert_not_called()
			self.assertEqual(query.call_args_list[0].kwargs["filters"]["status"], ["!=", "Cancelled"])
			self.assertEqual(query.call_args_list[1].kwargs["filters"]["docstatus"], 1)

	def test_actual_assignment_activates_collection_stage(self):
		with (
			patch.object(
				progress.frappe, "get_all", side_effect=[[frappe._dict(name="TASK", return_request="RR")], []]
			),
			patch(
				"vuna_transport.services.execution.return_followup_service.collection_stock", return_value={}
			),
		):
			self.assertEqual(
				progress.apply_pickup_stage(self.request, self.state)["status"], "Awaiting Pickup"
			)

	def test_planned_depot_pickup_uses_its_transport_demand(self):
		self.request.return_context = "Depot"
		# get() reads its backing values, as on a Frappe document.
		self.request.get = lambda key: getattr(self.request, key, None)
		with (
			patch.object(
				progress.frappe, "get_all", side_effect=[[], [], [frappe._dict(source_document="RR")]]
			),
			patch(
				"vuna_transport.services.execution.return_followup_service.collection_stock", return_value={}
			),
		):
			self.assertEqual(
				progress.apply_pickup_stage(self.request, self.state)["status"], "Awaiting Pickup"
			)

	def test_lifecycle_refresh_deduplicates_direct_and_planned_requests(self):
		with (
			patch.object(progress.frappe, "get_all", return_value=["RR", "RR-2"]),
			patch(
				"vuna_transport.services.execution.return_service.recalculate_return_request"
			) as recalculate,
		):
			progress.refresh_pickup_requests(
				[
					frappe._dict(return_request="RR"),
					frappe._dict(return_request="RR"),
					frappe._dict(transport_demand="TD"),
				]
			)
			self.assertEqual([call.args[0] for call in recalculate.call_args_list], ["RR", "RR-2"])

	def test_progress_backfill_changes_only_stale_statuses_without_posting_documents(self):
		from vuna_transport.patches import refresh_return_request_progress as migration

		with (
			patch.object(migration, "frappe") as framework,
			patch(
				"vuna_transport.services.execution.return_service.get_return_request_state",
				return_value={"status": "Awaiting Pickup"},
			),
		):
			framework.db.table_exists.return_value = True
			framework.get_all.side_effect = [["RR", "RR-2"], []]
			framework.get_doc.side_effect = [
				document(name="RR", status="Awaiting Sales Return"),
				document(name="RR-2", status="Awaiting Pickup"),
			]
			migration.execute()
			framework.db.set_value.assert_called_once_with(
				"Return Request", "RR", "status", "Awaiting Pickup", update_modified=False
			)
			self.assertEqual(framework.get_all.call_args_list[1].kwargs["start"], 2)
			framework.db.commit.assert_not_called()
			framework.new_doc.assert_not_called()
