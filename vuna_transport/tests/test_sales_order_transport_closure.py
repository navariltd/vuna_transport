"""Closing sales balances must not strand reserved or undispatched transport work."""

from unittest import TestCase
from unittest.mock import patch

import frappe

from vuna_transport.services.planning import sales_order_closure_service as service
from vuna_transport.services.planning import source_transport_progress_service as progress
from vuna_transport.tests.test_source_transport_progress import Doc


class TestSalesOrderTransportClosure(TestCase):
	def setUp(self):
		self.source = Doc(
			doctype="Sales Order",
			name="SO",
			company="Company",
			docstatus=1,
			status="Closed",
			flags=frappe._dict(),
		)
		self.load = frappe._dict(
			name="LI",
			document="LOAD",
			docstatus=1,
			allocated_stock_qty=240,
			allocated_quantity=10,
			conversion_factor=24,
			status="Allocated",
			active_vehicle_allocation="VA",
			delivery_method="Company Delivery",
		)
		self.note = frappe._dict(
			name="DNI",
			document="DN",
			docstatus=1,
			stock_qty=240,
			vuna_delivery_load_order="LI",
			vuna_dispatch_status="Ready for Loading",
		)
		self.graph = {"loads": [self.load], "notes": [], "trips": [], "proofs": []}

	def test_unactioned_demand_has_no_transport_commitments(self):
		self.graph["loads"] = []
		self.assertEqual(service.undispatched_loads(self.graph), {})

	def test_draft_reservations_submitted_bundling_and_vehicle_allocations_all_block_closure(self):
		for status, allocation in ((0, None), (1, None), (1, "VA")):
			with self.subTest(docstatus=status, allocation=allocation):
				self.load.update(docstatus=status, active_vehicle_allocation=allocation)
				self.assertEqual(service.undispatched_loads(self.graph), {"LOAD": allocation})

	def test_posted_but_undispatched_delivery_note_does_not_release_commitments(self):
		self.graph["notes"] = [self.note]
		for state in ("Ready for Loading", "Loaded"):
			self.note.vuna_dispatch_status = state
			self.assertEqual(service.undispatched_loads(self.graph), {"LOAD": "VA"})

	def test_partial_dispatch_does_not_cover_remaining_goods_even_if_the_load_status_is_dispatched(self):
		self.load.status = "Dispatched"
		self.note.update(vuna_dispatch_status="Dispatched", stock_qty=120)
		self.graph["notes"] = [self.note]
		self.assertEqual(service.undispatched_loads(self.graph), {"LOAD": "VA"})
		self.note.stock_qty = 240
		self.assertEqual(service.undispatched_loads(self.graph), {})

	def test_dispatch_is_compared_per_load_row_not_by_item_or_uom_totals(self):
		other = frappe._dict(self.load)
		other.update(name="LI2", document="LOAD2")
		self.graph["loads"].append(other)
		self.note.update(vuna_dispatch_status="Dispatched", stock_qty=480)
		self.graph["notes"] = [self.note]
		self.assertEqual(service.undispatched_loads(self.graph), {"LOAD2": "VA"})

	def test_draft_notes_and_cancelled_trips_do_not_prove_departure(self):
		self.note.update(docstatus=0, vuna_dispatch_status="Dispatched")
		self.graph["notes"] = [self.note]
		self.graph["trips"] = [frappe._dict(docstatus=2, delivery_note="DN", vuna_actual_start="today")]
		self.assertEqual(service.undispatched_loads(self.graph), {"LOAD": "VA"})

	def test_submitted_trip_departure_or_pod_allows_existing_work_to_finish_after_closure(self):
		self.graph["notes"] = [self.note]
		self.graph["trips"] = [frappe._dict(docstatus=1, delivery_note="DN", vuna_actual_start="today")]
		self.assertEqual(service.undispatched_loads(self.graph), {})
		self.graph["trips"] = []
		self.graph["proofs"] = [frappe._dict(delivery_note_item="DNI")]
		self.assertEqual(service.undispatched_loads(self.graph), {})

	def test_completed_non_trip_delivery_needs_an_explicit_non_trip_method(self):
		self.load.status = "Completed"
		self.graph["notes"] = [self.note]
		for requirement, blocked in ((None, True), (1, True), (0, False)):
			with (
				self.subTest(requirement=requirement),
				patch.object(service.frappe.db, "get_value", return_value=requirement),
			):
				self.assertEqual(bool(service.undispatched_loads(self.graph)), blocked)

	def test_close_guard_locks_source_and_lists_load_and_allocation_before_status_write(self):
		with (
			patch.object(service.frappe.db, "get_value", return_value="To Deliver") as read,
			patch.object(progress, "_graph", return_value=self.graph),
			patch.object(service.frappe.db, "set_value") as write,
		):
			with self.assertRaises(frappe.ValidationError) as error:
				service.guard_status_change(self.source)
			self.assertIn("LOAD", str(error.exception))
			self.assertIn("VA", str(error.exception))
			self.assertTrue(read.call_args.kwargs["for_update"])
			write.assert_not_called()

	def test_reopening_is_recorded_without_reapplying_closure_restrictions(self):
		self.source.status = "To Deliver"
		with (
			patch.object(service.frappe.db, "get_value", return_value="Closed"),
			patch.object(progress, "_graph") as graph,
		):
			service.guard_status_change(self.source)
			self.assertTrue(self.source.flags.vuna_transport_reopening)
			graph.assert_not_called()

	def test_status_sync_scopes_demands_and_never_cancels_or_reallocates_documents(self):
		with (
			patch.object(service.frappe, "get_all", return_value=["TD"]) as read,
			patch.object(service.frappe.db, "exists", return_value=False),
			patch(
				"vuna_transport.services.planning.demand_lifecycle_service.sync_demand_allocations"
			) as sync,
			patch.object(service.frappe, "get_doc") as document,
		):
			service.sync_status_change(self.source)
			sync.assert_called_once_with(["TD"])
			self.assertEqual(read.call_args.kwargs["filters"]["company"], "Company")
			document.assert_not_called()

	def test_native_close_and_regular_save_are_both_guarded_and_sync_runs_before_dashboard(self):
		from vuna_transport.hooks import doc_events

		events = doc_events["Sales Order"]
		guard = "vuna_transport.services.planning.sales_order_closure_service.guard_status_change"
		self.assertEqual(events["before_change"], guard)
		self.assertIn(guard, events["before_update_after_submit"])
		self.assertTrue(events["on_change"][0].endswith("sales_order_closure_service.sync_status_change"))

	def test_reopening_refreshes_live_source_balances_without_generating_new_documents(self):
		self.source.status = "To Deliver"
		self.source.flags.vuna_transport_reopening = True
		with (
			patch.object(service.frappe, "get_all", return_value=["TD"]),
			patch.object(service.frappe.db, "exists", return_value=False),
			patch(
				"vuna_transport.services.demand.sales_transport_demand_service.refresh_sales_demands"
			) as refresh,
			patch("vuna_transport.services.planning.demand_lifecycle_service.sync_demand_allocations"),
		):
			service.sync_status_change(self.source)
			refresh.assert_called_once_with(self.source)
			self.assertFalse(self.source.flags.vuna_transport_reopening)

	def test_closed_order_preserves_dispatched_and_delivered_dashboard_outcomes(self):
		row = dict(required=240, reserved=0, bundled=240, dispatched=240, accepted=0, rejected=0)
		result = progress.summarize([row], status="Closed", in_transit=True)
		self.assertEqual(result["planning_status"], "Closed")
		self.assertEqual(result["execution_status"], "In Transit")
		row["accepted"] = 240
		self.assertEqual(progress.summarize([row], status="Closed")["execution_status"], "Delivered")
