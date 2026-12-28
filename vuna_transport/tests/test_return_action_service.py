"""Actions must reflect actual receipts, reservations, permissions and pickup evidence."""

import unittest
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import return_action_service as service
from vuna_transport.tests.test_return_reference_service import Row


class TestReturnActions(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.enterContext(patch.object(service, "_", side_effect=lambda text: text))
		self.framework.has_permission.return_value = True
		self.framework.get_roles.return_value = ["Transport Manager"]
		self.framework.get_installed_apps.return_value = []
		self.framework.db.get_value.return_value = None
		self.details = dict(disabled=0, has_serial_no=0, has_batch_no=0)
		self.framework.get_cached_value.side_effect = lambda *a, **k: self.details
		self.warehouse = Row(company="Company", disabled=0, is_group=0, warehouse_type="Stores")
		self.method = Row(
			disabled=0, internal=1, selling=1, transport_arranged_by="Company", requires_transport_planning=1
		)
		self.framework.get_cached_doc.side_effect = (
			lambda kind, name: self.warehouse if kind == "Warehouse" else self.method
		)
		self.item = Row(
			name="RRI-1",
			item_code="MILK",
			requested_return_qty=10,
			conversion_factor=12,
			delivery_note_item="DNI-1",
			source_document="DN-1",
			batch_no="BATCH-1",
			uom="Carton",
		)
		self.request = Row(
			name="RR-1",
			docstatus=1,
			status="Awaiting Sales Return",
			company="Company",
			customer="Customer",
			pickup_address="Pickup Address",
			return_context="Customer",
			return_warehouse="Returns",
			delivery_method="Pickup",
			items=[self.item],
			source_documents=[
				Row(document_type="Delivery Note", source_document="DN-1"),
				Row(document_type="Delivery Note", source_document="DN-2"),
			],
			receipt_outcomes=[],
			has_permission=Mock(return_value=True),
		)
		self.documents, self.inspections, self.tasks, self.demands, self.diversions = [], [], [], [], []
		self.read_receipts = service._receipts
		self.enterContext(patch.object(service, "_receipts", side_effect=lambda r: self.documents))
		self.enterContext(patch.object(service, "_related", side_effect=self.related))
		self.diverted = self.enterContext(patch.object(service, "has_receipt_diversion", return_value=False))
		self.diverted_receipt = self.enterContext(
			patch(
				"vuna_transport.services.execution.return_v2_service.sales_return_is_diverted",
				return_value=False,
			)
		)
		self.collected = self.enterContext(
			patch(
				"vuna_transport.services.execution.return_followup_service.collection_stock",
				return_value=None,
			)
		)
		self.workflow = self.enterContext(
			patch(
				"vuna_transport.services.demand.source_policy_service.get_source_policy",
				return_value=frappe._dict(required_workflow_state=None, enabled=True, company_enabled=True),
			)
		)

	def related(self, kind, filters):
		values = {
			"Return Inspection": self.inspections,
			"Transport Trip Task": self.tasks,
			"Transport Demand": self.demands,
			"Shipment Diversion": self.diversions,
		}[kind]
		if "return_request" in filters or kind != "Return Inspection":
			return values
		return [
			row
			for row in values
			if all(row.get(key) == value for key, value in filters.items() if key != "docstatus")
		]

	def doc(self, status=1, stock=120, name="RETURN-1", **values):
		return Row(
			doctype="Delivery Note",
			name=name,
			docstatus=status,
			is_return=1,
			company="Company",
			customer="Customer",
			return_against="DN-1",
			vuna_return_request="RR-1",
			items=[Row(dn_detail="DNI-1", stock_qty=-stock, warehouse="Returns")],
			has_permission=Mock(return_value=True),
			**values,
		)

	def context(self):
		return service.get_return_action_context(self.request)

	def test_company_opt_out_hides_new_pickup_and_planning_but_keeps_existing_collection(self):
		self.workflow.return_value.company_enabled = False
		context = self.context()
		self.assertFalse(context["actions"]["pickup"]["allowed"])
		self.assertFalse(context["actions"]["plan"]["allowed"])
		self.setup_collection()
		self.assertTrue(self.context()["actions"]["collect"]["allowed"])

	def test_disabled_return_source_does_not_offer_planning_even_with_an_eligible_method(self):
		self.workflow.return_value.enabled = False
		self.assertFalse(self.context()["actions"]["plan"]["allowed"])

	def collection_task(self, name="TASK-1", **values):
		fields = dict(
			doctype="Transport Trip Task",
			name=name,
			return_request=self.request.name,
			task_type="Return Pickup",
			status="Ready",
			company=self.request.company,
			delivery_trip="TRIP-1",
			delivery_stop="STOP-1",
			sequence=1,
			address="Pickup Address",
			has_permission=Mock(return_value=True),
		)
		fields.update(values)
		return Row(**fields)

	def setup_collection(self):
		self.tasks = [self.collection_task()]
		self.trip = Row(
			name="TRIP-1",
			docstatus=1,
			status="In Transit",
			company=self.request.company,
			vuna_actual_start="2026-12-12 08:00:00",
			vuna_actual_completion=None,
			has_permission=Mock(return_value=True),
		)
		self.framework.get_doc.return_value = self.trip
		self.framework.db.exists.return_value = None

	def test_collection_shortcut_offers_started_pickup_and_uses_the_task_identity(self):
		self.setup_collection()
		context = self.context()
		self.assertTrue(context["actions"]["collect"]["allowed"])
		self.assertEqual(
			context["collection_tasks"],
			[
				{
					"name": "TASK-1",
					"delivery_trip": "TRIP-1",
					"delivery_stop": "STOP-1",
					"sequence": 1,
					"address": "Pickup Address",
				}
			],
		)
		self.framework.db.exists.assert_any_call(
			"Proof of Delivery", {"transport_trip_task": "TASK-1", "docstatus": ["!=", 2]}
		)

	def test_collection_shortcut_hides_unstarted_finished_or_unreadable_trips(self):
		self.setup_collection()
		for values in (
			{"vuna_actual_start": None},
			{"docstatus": 0},
			{"docstatus": 2},
			{"status": "Completed"},
			{"status": "Cancelled"},
			{"vuna_actual_completion": "2026-12-12 09:00:00"},
			{"company": "Other Company"},
			{"has_permission": Mock(return_value=False)},
		):
			with self.subTest(values=values):
				original = {key: self.trip.get(key) for key in values}
				self.trip.update(values)
				self.assertFalse(self.context()["actions"]["collect"]["allowed"])
				self.trip.update(original)

	def test_collection_shortcut_does_not_offer_duplicate_proofs_or_terminal_tasks(self):
		self.setup_collection()
		self.framework.db.exists.return_value = "EXISTING-DRAFT-OR-SUBMITTED-POD"
		self.assertFalse(self.context()["actions"]["collect"]["allowed"])
		self.framework.db.exists.return_value = None
		for status in ("Completed", "Completed with Variance", "Failed", "Cancelled", "Planned"):
			self.tasks[0].status = status
			self.assertFalse(self.context()["actions"]["collect"]["allowed"])

	def test_collection_shortcut_respects_document_and_creation_permissions(self):
		self.setup_collection()
		self.framework.has_permission.side_effect = lambda kind, permission: kind != "Proof of Delivery"
		self.assertFalse(self.context()["actions"]["collect"]["allowed"])
		self.framework.has_permission.side_effect = None
		self.framework.has_permission.return_value = True
		self.tasks[0].has_permission.return_value = False
		self.assertFalse(self.context()["actions"]["collect"]["allowed"])
		self.tasks[0].has_permission.return_value = True
		self.request.has_permission.return_value = False
		self.assertFalse(self.context()["actions"]["collect"]["allowed"])

	def test_collection_shortcut_supports_planned_depot_pickups_and_excludes_other_requests(self):
		self.setup_collection()
		self.request.return_context = "Depot"
		self.demands = [
			Row(doctype="Transport Demand", name="TD-1", docstatus=1, has_permission=Mock(return_value=True))
		]
		self.tasks = [self.collection_task(return_request=None, transport_demand="TD-1")]
		self.assertTrue(self.context()["actions"]["collect"]["allowed"])
		self.tasks[0].return_request = "OTHER-RR"
		self.assertFalse(self.context()["actions"]["collect"]["allowed"])
		self.tasks[0].return_request = None
		self.tasks[0].transport_demand = "OTHER-DEMAND"
		self.assertFalse(self.context()["actions"]["collect"]["allowed"])

	def test_collection_shortcut_lists_multiple_tasks_once_in_stop_order(self):
		self.setup_collection()
		self.demands = [
			Row(doctype="Transport Demand", name="TD-1", docstatus=1, has_permission=Mock(return_value=True))
		]
		self.tasks = [self.collection_task("TASK-2", sequence=2), self.collection_task()]
		self.assertEqual([row["name"] for row in self.context()["collection_tasks"]], ["TASK-1", "TASK-2"])

	def test_full_receipt_hides_new_returns_and_receipt_decisions_but_retains_open_link(self):
		self.documents = [self.doc()]
		context = self.context()
		self.assertFalse(context["actions"]["receive"]["allowed"])
		self.assertFalse(context["actions"]["record"]["allowed"])
		self.assertEqual(context["existing"]["returns"][0]["name"], "RETURN-1")
		self.assertTrue(context["actions"]["inspect"]["allowed"])

	def test_partial_posted_receipt_leaves_only_unreceived_quantity_available(self):
		self.documents = [self.doc(stock=48)]
		self.assertTrue(self.context()["actions"]["receive"]["allowed"])
		self.collected.return_value = {"RRI-1": 48}
		self.assertFalse(self.context()["actions"]["receive"]["allowed"])

	def test_existing_partial_draft_is_opened_not_duplicated_for_its_source(self):
		self.documents = [self.doc(status=0, stock=24)]
		context = self.context()
		self.assertFalse(context["actions"]["receive"]["allowed"])
		self.assertFalse(context["actions"]["inspect"]["allowed"])
		self.assertEqual(context["existing"]["return_drafts"][0]["name"], "RETURN-1")

	def test_draft_for_one_source_does_not_block_another_source(self):
		self.documents = [self.doc(status=0, stock=24)]
		self.request.items.append(
			Row(
				name="RRI-2",
				item_code="MILK",
				requested_return_qty=2,
				conversion_factor=1,
				delivery_note_item="DNI-2",
				source_document="DN-2",
				batch_no="BATCH-1",
			)
		)
		self.assertTrue(self.context()["actions"]["receive"]["allowed"])

	def test_historical_decisions_do_not_cap_new_receipts(self):
		self.request.receipt_outcomes = [
			Row(
				name="OUT-1",
				status="Recorded",
				return_request_item="RRI-1",
				received_qty=6,
				refused_qty=4,
				resolution=None,
			)
		]
		self.documents = [self.doc(stock=72)]
		self.assertTrue(self.context()["actions"]["receive"]["allowed"])
		self.assertFalse(self.context()["actions"]["record"]["allowed"])
		self.assertFalse(self.context()["actions"]["review"]["allowed"])
		# Removing decisions must not let the warehouse receive more than the
		# driver confirmed collecting, or receive that same stock twice.
		self.collected.return_value = {"RRI-1": 72}
		self.assertFalse(self.context()["actions"]["receive"]["allowed"])
		self.collected.return_value = {"RRI-1": 120}
		self.assertTrue(self.context()["actions"]["receive"]["allowed"])

	def test_existing_inspection_replaces_creation_until_another_receipt_needs_inspection(self):
		self.documents = [self.doc()]
		self.inspections = [
			Row(
				doctype="Return Inspection",
				name="RI-1",
				sales_return="RETURN-1",
				has_permission=lambda p: True,
			)
		]
		context = self.context()
		self.assertFalse(context["actions"]["inspect"]["allowed"])
		self.assertEqual(context["existing"]["inspections"][0]["name"], "RI-1")
		self.documents.append(self.doc(stock=12, name="RETURN-2"))
		self.assertTrue(self.context()["actions"]["inspect"]["allowed"])

	def test_active_pickup_or_demand_replaces_duplicate_assignment(self):
		self.assertTrue(self.context()["actions"]["pickup"]["allowed"])
		self.tasks = [
			Row(doctype="Transport Trip Task", name="TASK-1", status="Ready", has_permission=lambda p: True)
		]
		context = self.context()
		self.assertFalse(context["actions"]["pickup"]["allowed"])
		self.assertEqual(context["existing"]["pickups"][0]["name"], "TASK-1")
		self.tasks = []
		self.demands = [Row(doctype="Transport Demand", name="TD-1", has_permission=lambda p: True)]
		self.assertFalse(self.context()["actions"]["pickup"]["allowed"])

	def test_completed_short_pickup_allows_reassignment_of_the_remaining_quantity(self):
		self.tasks = [
			Row(
				doctype="Transport Trip Task",
				name="TASK-1",
				status="Completed with Variance",
				has_permission=lambda p: True,
			)
		]
		self.collected.return_value = {"RRI-1": 48}
		self.assertTrue(self.context()["actions"]["pickup"]["allowed"])
		self.collected.return_value = {"RRI-1": 120}
		self.assertFalse(self.context()["actions"]["pickup"]["allowed"])

	def test_missing_pickup_confirmation_explains_the_hidden_return_receipt_action(self):
		self.collected.return_value = {}
		context = self.context()
		self.assertFalse(context["actions"]["receive"]["allowed"])
		self.assertTrue(any("Awaiting pickup confirmation" in notice for notice in context["notices"]))
		self.collected.return_value = {"RRI-1": 48}
		context = self.context()
		self.assertTrue(context["actions"]["receive"]["allowed"])
		self.assertFalse(any("Awaiting pickup confirmation" in notice for notice in context["notices"]))

	def test_missing_setup_has_short_explanations_not_click_time_errors(self):
		self.request.return_warehouse = None
		context = self.context()
		self.assertFalse(context["actions"]["receive"]["allowed"])
		self.assertFalse(context["actions"]["record"]["allowed"])
		self.assertTrue(any("Return Warehouse" in text for text in context["notices"]))
		self.request.return_warehouse = "Returns"
		self.request.delivery_method = None
		context = self.context()
		self.assertFalse(context["actions"]["pickup"]["allowed"])
		self.assertTrue(any("Delivery Method" in text for text in context["notices"]))

	def test_serialized_disabled_and_unapproved_work_is_not_offered(self):
		self.details["has_serial_no"] = 1
		self.assertFalse(self.context()["actions"]["record"]["allowed"])
		self.details.update(has_serial_no=0, disabled=1)
		self.assertFalse(self.context()["actions"]["receive"]["allowed"])
		self.details["disabled"] = 0
		self.workflow.return_value.required_workflow_state = "Approved"
		self.request.workflow_state = "Pending"
		self.assertFalse(self.context()["actions"]["pickup"]["allowed"])

	def test_permissions_hide_actions_and_do_not_leak_unreadable_document_links(self):
		self.documents = [self.doc()]
		self.documents[0].has_permission.return_value = False
		self.request.has_permission.return_value = False
		context = self.context()
		self.assertTrue(all(not action["allowed"] for action in context["actions"].values()))
		self.assertEqual(context["existing"]["returns"], [])
		self.assertEqual(context["notices"], [])

	def test_cancelled_receipts_do_not_reserve_quantities(self):
		with patch(
			"vuna_transport.services.execution.multi_source_return_service.linked_documents",
			return_value=[self.doc(status=2)],
		):
			self.assertEqual(self.read_receipts(self.request), [])

	def test_diversion_receipt_is_not_offered_for_inspection_or_disposal_again(self):
		self.documents = [self.doc()]
		self.diverted_receipt.return_value = True
		context = self.context()
		self.assertFalse(context["actions"]["inspect"]["allowed"])
		self.assertEqual(context["existing"]["returns"][0]["name"], "RETURN-1")

	def test_retired_reviews_are_unavailable_for_dispatchers_and_managers(self):
		self.request.receipt_outcomes = [
			Row(
				name="OUT-1",
				status="Recorded",
				return_request_item="RRI-1",
				received_qty=6,
				refused_qty=4,
				resolution=None,
			)
		]
		self.documents = [self.doc(stock=72)]
		self.framework.get_roles.return_value = ["Transport Dispatcher"]
		context = self.context()
		self.assertFalse(context["actions"]["review"]["allowed"])
		self.assertEqual(context["review_outcomes"], {})
		self.framework.get_roles.return_value = ["Transport Manager"]
		context = self.context()
		self.assertFalse(context["actions"]["review"]["allowed"])
		self.assertEqual(context["review_outcomes"], {})
