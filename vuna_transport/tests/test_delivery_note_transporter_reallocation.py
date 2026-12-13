"""Only pre-departure operational fields follow allocation replacement and restoration."""

from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from vuna_transport.services.execution import delivery_note_transporter_service as service
from vuna_transport.tests.test_source_transport_progress import Doc


class TestDeliveryNoteTransporterReallocation(TestCase):
	def setUp(self):
		self.note = Doc(
			name="DN",
			company="Company",
			docstatus=1,
			is_return=0,
			vuna_delivery_load="LOAD",
			vuna_dispatch_status="Loaded",
			items=[],
			vehicle_no="OLD VEHICLE",
			driver="OLD DRIVER",
			driver_name="Old Driver",
			transporter="OLD SUPPLIER",
			transporter_name="Old Supplier",
			lr_no="TRIP",
			lr_date="2026-12-13",
			add_comment=MagicMock(),
			notify_update=MagicMock(),
		)
		self.allocation = frappe._dict(
			name="VA",
			company="Company",
			docstatus=1,
			vehicle="NEW VEHICLE",
			driver="NEW DRIVER",
			supplier="NEW SUPPLIER",
			allocation_type="Subcontractor",
		)
		self.loads = [frappe._dict(name="LOAD", movement_type="Customer Delivery")]
		self.current = [frappe._dict(name="LOAD", company="Company", active_vehicle_allocation="VA")]
		self.enterContext(
			patch(
				"vuna_transport.services.execution.lineage_service.get_delivery_notes_for_loads",
				return_value=["DN", "DN"],
			)
		)
		self.enterContext(patch.object(service.frappe, "get_doc", return_value=self.note))
		self.enterContext(
			patch.object(service.frappe, "get_all", side_effect=lambda *args, **kwargs: self.current)
		)
		self.enterContext(
			patch.object(service.frappe.db, "get_value", side_effect=lambda kind, name, field: name)
		)
		self.has_departed = service.has_departed
		self.departure = self.enterContext(patch.object(service, "has_departed", return_value=False))
		self.write = self.enterContext(patch.object(service.frappe.db, "set_value"))

	def test_submitted_undispatched_notes_update_once_without_stock_or_receipt_changes(self):
		service.sync_allocation_notes(self.allocation, self.loads)
		self.write.assert_called_once()
		kind, name, values = self.write.call_args.args
		self.assertEqual((kind, name), ("Delivery Note", "DN"))
		self.assertEqual(set(values), set(service.TRANSPORT_FIELDS))
		self.assertEqual(values["vehicle_no"], "NEW VEHICLE")
		self.assertEqual(values["driver"], "NEW DRIVER")
		self.assertEqual(values["transporter"], "NEW SUPPLIER")
		self.assertEqual(self.note.lr_no, "TRIP")
		self.assertEqual(self.note.docstatus, 1)
		self.note.add_comment.assert_called_once()
		self.note.notify_update.assert_called_once()

	def test_draft_notes_follow_the_same_allocation(self):
		self.note.docstatus = 0
		service.sync_allocation_notes(self.allocation, self.loads)
		self.assertEqual(self.write.call_args.args[2]["driver"], "NEW DRIVER")

	def test_departed_notes_are_not_rewritten(self):
		self.departure.return_value = True
		service.sync_allocation_notes(self.allocation, self.loads)
		self.write.assert_not_called()
		self.note.add_comment.assert_not_called()

	def test_cancelled_notes_and_sales_returns_are_not_rewritten(self):
		for status, is_return in ((2, 0), (1, 1)):
			with self.subTest(docstatus=status, is_return=is_return):
				self.note.docstatus, self.note.is_return = status, is_return
				service.sync_allocation_notes(self.allocation, self.loads)
		self.write.assert_not_called()

	def test_shared_note_cannot_be_assigned_to_conflicting_vehicles(self):
		self.note.items = [frappe._dict(vuna_delivery_load_order="ROW")]
		self.current.append(
			frappe._dict(name="OTHER LOAD", company="Company", active_vehicle_allocation="OLD VA")
		)
		with patch.object(service, "note_loads", return_value={"LOAD", "OTHER LOAD"}):
			with self.assertRaisesRegex(frappe.ValidationError, "different Vehicle Allocations"):
				service.sync_allocation_notes(self.allocation, self.loads)
		self.write.assert_not_called()

	def test_cancellation_restores_previous_resources_or_clears_cancelled_initial_assignment(self):
		previous = frappe._dict(self.allocation)
		previous.update(name="PREVIOUS", driver="PREVIOUS DRIVER")
		self.current[0].active_vehicle_allocation = "PREVIOUS"
		service.sync_allocation_notes(previous, self.loads)
		self.assertEqual(self.write.call_args.args[2]["driver"], "PREVIOUS DRIVER")
		self.write.reset_mock()
		self.current[0].active_vehicle_allocation = None
		service.sync_allocation_notes(None, self.loads)
		self.assertEqual(self.write.call_args.args[2], dict.fromkeys(service.TRANSPORT_FIELDS))

	def test_unchanged_allocation_is_idempotent_and_does_not_add_audit_noise(self):
		for field, value in service.allocation_values(self.allocation).items():
			setattr(self.note, field, value)
		service.sync_allocation_notes(self.allocation, self.loads)
		self.write.assert_not_called()
		self.note.add_comment.assert_not_called()

	def test_gate_dispatch_itself_is_sufficient_to_preserve_history(self):
		self.note.vuna_dispatch_status = "Dispatched"
		with patch.object(service.frappe.qb, "from_") as query:
			self.assertTrue(self.has_departed(self.note))
			query.assert_not_called()

	def test_departure_checks_trip_and_submitted_delivery_proof_not_just_gate_scans(self):
		query = MagicMock()
		for method in ("join", "on", "select", "where", "limit"):
			getattr(query, method).return_value = query
		query.run.return_value = []
		with (
			patch.object(service.frappe.qb, "from_", return_value=query),
			patch.object(service.frappe.db, "exists", return_value=False) as proof,
		):
			self.assertFalse(self.has_departed(self.note))
			proof.return_value = True
			self.assertTrue(self.has_departed(self.note))
			proof.assert_called_with(
				"Proof of Delivery",
				{
					"delivery_note": "DN",
					"company": "Company",
					"docstatus": 1,
					"proof_type": "Customer Delivery",
				},
			)
			query.run.return_value = [("TRIP",)]
			proof.reset_mock()
			self.assertTrue(self.has_departed(self.note))
			proof.assert_not_called()


class TestReplacementResourceContext(TestCase):
	def test_only_a_full_current_allocation_replacement_excludes_its_own_work(self):
		from vuna_transport.services.fleet import vehicle_allocation_service as allocations

		load = frappe._dict(name="LOAD", active_vehicle_allocation="OLD")
		replacement = frappe._dict(name="NEW", replacement_of="OLD")
		previous = frappe._dict(docstatus=1, delivery_loads=[frappe._dict(delivery_load="LOAD")])
		with patch.object(allocations.frappe, "get_doc", return_value=previous):
			self.assertIs(allocations._replacement_resource_context(replacement, [load]), load)
			previous.delivery_loads.append(frappe._dict(delivery_load="OTHER LOAD"))
			self.assertIsNone(allocations._replacement_resource_context(replacement, [load]))
			previous.delivery_loads.pop()
			load.active_vehicle_allocation = "DIFFERENT ALLOCATION"
			self.assertIsNone(allocations._replacement_resource_context(replacement, [load]))
			load.active_vehicle_allocation = "OLD"
			previous.docstatus = 2
			self.assertIsNone(allocations._replacement_resource_context(replacement, [load]))

	def test_vehicle_and_driver_availability_keep_other_assignments_in_scope(self):
		from vuna_transport.services.fleet import vehicle_allocation_service as allocations

		load = frappe._dict(name="LOAD", company="Company", active_vehicle_allocation="OLD")
		replacement = frappe._dict(name="NEW", replacement_of="OLD", vehicle="VEHICLE", driver="DRIVER")
		with (
			patch.object(allocations, "_replacement_resource_context", return_value=load),
			patch.object(allocations, "get_allocation_resource_window", return_value=("start", "end")),
			patch.object(
				allocations, "evaluate_driver_availability", return_value=frappe._dict(dispatch_eligible=True)
			) as driver,
			patch.object(
				allocations,
				"evaluate_vehicle_availability",
				return_value=frappe._dict(dispatch_eligible=True),
			) as vehicle,
		):
			allocations._validate_driver_is_available(replacement, [load])
			allocations._validate_vehicle_is_available(replacement, [load])
			self.assertEqual(driver.call_args.kwargs["exclude_delivery_load"], "LOAD")
			self.assertIs(vehicle.call_args.kwargs["delivery_load"], load)
			driver.return_value = frappe._dict(
				dispatch_eligible=False, primary_reason="Assigned to another trip"
			)
			with self.assertRaisesRegex(frappe.ValidationError, "another trip"):
				allocations._validate_driver_is_available(replacement, [load])
