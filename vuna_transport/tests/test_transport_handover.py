"""Custody is not a stock receipt or a customer-delivery event."""

from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from vuna_transport.services.execution import handover_allocation_service as allocation
from vuna_transport.services.execution import transport_handover_service as service


class Record(frappe._dict):
	def set(self, key, value):
		self[key] = value

	@property
	def items(self):
		return self.get("items", [])


def doc(**values):
	values.setdefault("check_permission", MagicMock())
	return Record(values)


class TestHubReceipt(TestCase):
	def setUp(self):
		self.trip = doc(
			name="TRIP",
			docstatus=1,
			company="Company",
			vuna_actual_start="2026-12-10 08:00:00",
			delivery_stops=[doc(name="STOP", delivery_note="DN", visited=0)],
		)
		self.item = doc(
			delivery_note="DN",
			delivery_note_item="DNI",
			expected_qty=10,
			received_qty=10,
			discrepancy_reason=None,
		)
		self.receipt = doc(
			name="HUB",
			docstatus=1,
			incoming_trip="TRIP",
			company="Company",
			hub_warehouse="Nairobi",
			items=[self.item],
		)

	@patch.object(service, "lock_document")
	@patch.object(service.frappe.db, "exists", return_value=False)
	@patch.object(service.frappe, "get_doc")
	@patch.object(service, "pending_notes")
	def test_receipt_rederives_source_identity_and_quantities(self, pending, get_doc, _exists, _lock):
		original = doc(
			name="DNI",
			item_code="F61",
			item_name="Dairy Joy",
			qty=10,
			uom="Carton",
			stock_uom="Pcs",
			conversion_factor=24,
			batch_no="BATCH",
			serial_and_batch_bundle="BUNDLE",
		)
		pending.return_value = [doc(name="DN", items=[original])]
		get_doc.side_effect = (
			lambda kind, name: self.trip
			if kind == "Delivery Trip"
			else doc(disabled=0, is_group=0, company="Company")
		)
		self.item.item_code, self.item.expected_qty = "TAMPERED", 1
		self.item.received_qty, self.item.discrepancy_reason = 6, "Four cartons missing"
		service.validate_receipt(self.receipt)
		self.assertEqual(
			(self.item.item_code, self.item.expected_qty, self.item.received_qty), ("F61", 10, 6)
		)
		self.assertEqual(
			(self.item.conversion_factor, self.item.batch_no, self.item.serial_and_batch_bundle),
			(24, "BATCH", "BUNDLE"),
		)

	@patch.object(service, "lock_document")
	@patch.object(service.frappe.db, "exists", return_value=False)
	@patch.object(service.frappe, "get_doc")
	@patch.object(service, "pending_notes")
	def test_receipt_cannot_omit_an_original_item(self, pending, get_doc, _exists, _lock):
		pending.return_value = [doc(name="DN", items=[doc(name="DNI", qty=10)])]
		get_doc.side_effect = (
			lambda kind, name: self.trip
			if kind == "Delivery Trip"
			else doc(disabled=0, is_group=0, company="Company")
		)
		self.receipt.items = []
		with self.assertRaisesRegex(frappe.ValidationError, "Receive every item"):
			service.validate_receipt(self.receipt)

	def test_quantity_differences_hold_the_entire_note(self):
		self.item.received_qty, self.item.discrepancy_reason = 6, "Four cartons missing"
		service.validate_quantities(self.receipt.items)
		self.assertEqual(service.held_notes(self.receipt), {"DN"})

	def test_difference_requires_explanation(self):
		self.item.received_qty = 6
		with self.assertRaises(frappe.ValidationError):
			service.validate_quantities([self.item])

	def test_invalid_receipt_quantities_are_rejected(self):
		for qty in (-1, 11, float("nan"), float("inf")):
			with self.subTest(qty=qty), self.assertRaises(frappe.ValidationError):
				self.item.received_qty = qty
				service.validate_quantities([self.item])

	def test_zero_receipt_is_recordable_but_held(self):
		self.item.received_qty, self.item.discrepancy_reason = 0, "Not offloaded"
		service.validate_quantities([self.item])
		self.assertEqual(service.held_notes(self.receipt), {"DN"})

	@patch.object(service, "note_reservations")
	def test_other_notes_can_dispatch_while_one_is_held(self, reservations):
		self.item.received_qty = 6
		self.receipt.items += [
			doc(delivery_note="DN2", received_qty=3, expected_qty=3),
			doc(delivery_note="DN3", received_qty=2, expected_qty=2),
		]
		reservations.return_value = [doc(delivery_note="DN3")]
		self.assertEqual(service.available_notes(self.receipt), ["DN2"])

	def test_unstarted_or_completed_trips_cannot_handover(self):
		for changes in (
			{"docstatus": 0},
			{"vuna_actual_start": None},
			{"vuna_actual_completion": "2026-12-10"},
		):
			trip = doc(**{**self.trip, **changes})
			with self.subTest(changes=changes), self.assertRaises(frappe.ValidationError):
				service.pending_notes(trip)

	def test_transfer_and_pickup_trips_cannot_use_customer_custody_receipt(self):
		self.trip.vuna_task_based = 1
		with self.assertRaises(frappe.ValidationError):
			service.pending_notes(self.trip)

	@patch.object(service.frappe.db, "exists")
	def test_outstanding_returns_cannot_be_left_behind_when_releasing_truck(self, exists):
		exists.side_effect = lambda kind, filters: kind == "Return Request"
		with self.assertRaisesRegex(frappe.ValidationError, "return cases"):
			service.pending_notes(self.trip)

	@patch.object(service, "lock_document")
	@patch.object(service.frappe.db, "exists")
	@patch.object(service.frappe, "get_doc")
	def test_draft_customer_pod_blocks_handover(self, get_doc, exists, _lock):
		get_doc.return_value = doc(name="DN", docstatus=1, company="Company", is_return=0)
		exists.side_effect = lambda kind, filters: kind == "Proof of Delivery"
		with self.assertRaisesRegex(frappe.ValidationError, "already has a Proof"):
			service.pending_notes(self.trip)

	@patch.object(service, "lock_document")
	@patch.object(service.frappe.db, "exists", return_value=False)
	@patch.object(service.frappe.db, "get_value", return_value="HUB")
	def test_offline_pod_cannot_deliver_from_incoming_stop(self, _value, _exists, _lock):
		pod = doc(name="POD", delivery_trip="TRIP", delivery_note="DN", delivery_stop="STOP")
		with self.assertRaisesRegex(frappe.ValidationError, "onward trip"):
			service.validate_pod_custody(pod)

	@patch.object(service, "lock_document")
	@patch.object(service.frappe.db, "exists", return_value=True)
	@patch.object(service.frappe.db, "get_value", return_value=None)
	def test_duplicate_submitted_customer_proof_is_rejected(self, _value, _exists, _lock):
		with (
			patch.object(allocation, "note_load_names", return_value=[]),
			self.assertRaisesRegex(frappe.ValidationError, "already has a submitted"),
		):
			service.validate_pod_custody(
				doc(name="POD2", delivery_trip="TRIP2", delivery_note="DN", delivery_stop="STOP2")
			)

	@patch.object(service.frappe.db, "set_value")
	@patch.object(service.frappe, "get_doc")
	def test_receipt_closes_transport_leg_without_fabricating_customer_delivery(self, get_doc, set_value):
		self.trip.db_set = MagicMock()
		self.trip.add_comment = MagicMock()
		self.trip.vuna_vehicle_allocation = "VA"
		self.receipt.db_set = MagicMock()
		get_doc.return_value = self.trip
		service.confirm_receipt(self.receipt)
		self.assertEqual(self.trip.delivery_stops[0].visited, 0)
		self.assertEqual(self.trip.db_set.call_args.args[0]["status"], "Completed")
		stop_updates = [call.args[2] for call in set_value.call_args_list if call.args[0] == "Delivery Stop"]
		self.assertEqual(stop_updates, [{"vuna_hub_handover": "HUB", "vuna_delivery_status": "Handed Over"}])
		self.assertFalse(
			any(call.args[0] in ("Stock Entry", "Transport Load") for call in set_value.call_args_list)
		)

	@patch.object(service, "lock_receipt")
	@patch.object(service, "note_reservations")
	def test_receipt_cannot_cancel_under_an_onward_allocation(self, reservations, lock):
		reservations.return_value = [doc(name="VA2", delivery_note="DN")]
		lock.return_value = self.receipt
		with self.assertRaisesRegex(frappe.ValidationError, "Cancel the onward allocations"):
			service.cancel_receipt(self.receipt)

	@patch.object(service.frappe.db, "exists", return_value=True)
	@patch.object(service.frappe, "get_all")
	@patch(
		"vuna_transport.services.execution.lineage_service.get_delivery_notes_for_loads",
		return_value=["DN1", "DN2"],
	)
	@patch("vuna_transport.services.execution.dispatch_guard_service.set_delivery_load_status")
	def test_first_of_two_onward_vehicles_does_not_complete_original_load(
		self, set_status, _notes, get_all, _exists
	):
		get_all.return_value = ["DN1", "DN2"]
		with (
			patch.object(service, "lock_document"),
			patch.object(
				service, "current_customer_proofs", return_value=[doc(delivery_note="DN1", status="Accepted")]
			),
		):
			self.assertTrue(service.recompute_hub_load("LOAD"))
		set_status.assert_not_called()

	@patch.object(service.frappe.db, "exists", return_value=True)
	@patch.object(service.frappe, "get_all")
	@patch(
		"vuna_transport.services.execution.lineage_service.get_delivery_notes_for_loads",
		return_value=["DN1", "DN2"],
	)
	@patch("vuna_transport.services.execution.dispatch_guard_service.set_delivery_load_status")
	def test_all_final_customer_proofs_complete_load_across_legs(self, set_status, _notes, get_all, _exists):
		get_all.return_value = ["DN1", "DN2"]
		with (
			patch.object(service, "lock_document"),
			patch.object(
				service,
				"current_customer_proofs",
				return_value=[
					doc(delivery_note="DN1", status="Accepted"),
					doc(delivery_note="DN2", status="Rejected"),
				],
			),
		):
			service.recompute_hub_load("LOAD")
		self.assertEqual(set_status.call_args.args[:2], ("LOAD", "Completed with Exceptions"))


class TestOnwardAllocation(TestCase):
	def test_resource_windows_use_onward_leg_not_original_meru_schedule(self):
		from vuna_transport.services.fleet import driver_availability_service, vehicle_availability_service

		trip = doc(
			vuna_transport_handover="HUB",
			departure_time="2026-12-11 08:00:00",
			vuna_hub_planned_completion="2026-12-11 17:00:00",
		)
		old_load = doc(planned_departure="2026-12-09 08:00:00", planned_arrival="2026-12-09 17:00:00")
		for availability in (driver_availability_service, vehicle_availability_service):
			with self.subTest(resource=availability.__name__):
				self.assertEqual(
					availability._trip_window(trip, [old_load]),
					(trip.departure_time, trip.vuna_hub_planned_completion),
				)

	def test_duplicate_delivery_notes_cannot_split_custody(self):
		with self.assertRaises(frappe.ValidationError):
			allocation.selected_notes(doc(handover_notes=[doc(delivery_note="DN"), doc(delivery_note="DN")]))

	@patch.object(allocation.hub, "available_notes", return_value=["DN2"])
	@patch.object(allocation.hub, "lock_receipt")
	def test_reserved_or_held_note_is_rejected_on_server(self, lock, _available):
		lock.return_value = doc(docstatus=1, company="Company")
		with self.assertRaisesRegex(frappe.ValidationError, "held for review or already reserved"):
			allocation.validate_selection(
				doc(name="VA", transport_handover="HUB", handover_notes=[doc(delivery_note="DN1")])
			)

	@patch.object(allocation.hub, "lock_receipt")
	def test_onward_allocation_cannot_mix_original_load_reservations(self, lock):
		lock.return_value = doc(docstatus=1)
		with self.assertRaisesRegex(frappe.ValidationError, "not new loads"):
			allocation.validate_selection(
				doc(transport_handover="HUB", delivery_loads=[doc(delivery_load="LOAD")])
			)

	def test_mutating_hub_endpoints_are_post_only(self):
		for function in (service.make_handover, service.make_allocation, service.resolve_discrepancy):
			with self.subTest(function=function.__name__):
				self.assertEqual(tuple(frappe.allowed_http_methods_for_whitelisted_func[function]), ("POST",))
				self.assertNotIn(function, frappe.guest_methods)
