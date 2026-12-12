"""Gate departure starts one authoritative trip without resetting its clock."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import delivery_note_scan_service as scans
from vuna_transport.services.execution import trip_departure_service as service


class Trip(SimpleNamespace):
	def get(self, field, default=None):
		return getattr(self, field, default)


class TestTripDeparture(TestCase):
	def setUp(self):
		self.trip = Trip(
			name="TRIP",
			company="Company",
			docstatus=1,
			status="Scheduled",
			vuna_actual_start=None,
			vuna_actual_completion=None,
			reload=Mock(),
			add_comment=Mock(),
		)
		self.load = self.enterContext(patch.object(service.frappe, "get_doc", return_value=self.trip))
		self.write = self.enterContext(patch.object(service.frappe.db, "set_value"))
		self.guard = self.enterContext(
			patch(
				"vuna_transport.services.execution.transfer_execution_service.require_dispatch_stock_posted"
			)
		)
		self.allocation = self.enterContext(
			patch(
				"vuna_transport.services.fleet.vehicle_allocation_service.sync_allocation_execution_status_for_delivery_trip"
			)
		)
		self.fleet = self.enterContext(
			patch("vuna_transport.services.fleet.fleet_service.sync_related_vehicle_snapshots")
		)
		self.enterContext(
			patch.object(
				service.frappe,
				"throw",
				side_effect=lambda message: (_ for _ in ()).throw(ValueError(message)),
			)
		)

	def test_gate_time_becomes_actual_start_and_updates_operational_snapshots(self):
		trip, started = service.start_delivery_trip(self.trip, "2026-12-12 10:00:00", "Gate scan EVENT")
		self.assertTrue(started)
		self.load.assert_called_once_with("Delivery Trip", "TRIP", for_update=True)
		self.write.assert_called_once_with(
			"Delivery Trip",
			"TRIP",
			{"vuna_actual_start": "2026-12-12 10:00:00", "status": "In Transit"},
			update_modified=True,
		)
		self.guard.assert_called_once_with(trip)
		self.allocation.assert_called_once_with(trip)
		self.fleet.assert_called_once_with(trip)
		trip.add_comment.assert_called_once_with("Info", "Gate scan EVENT")

	def test_another_note_or_mobile_start_preserves_the_original_start(self):
		self.trip.vuna_actual_start = "2026-12-12 09:00:00"
		self.trip.status = "In Transit"
		_, started = service.start_delivery_trip(self.trip, "2026-12-12 10:00:00", "Later scan")
		self.assertFalse(started)
		self.write.assert_not_called()
		self.guard.assert_not_called()
		self.trip.add_comment.assert_not_called()

	def test_stale_caller_is_replaced_with_the_current_locked_trip(self):
		stale = Trip(name="TRIP", vuna_actual_start=None)
		self.trip.vuna_actual_start = "2026-12-12 09:00:00"
		_, started = service.start_delivery_trip(stale, "2026-12-12 10:00:00", "Concurrent scan")
		self.assertFalse(started)
		self.write.assert_not_called()

	def test_draft_cancelled_and_completed_trips_never_start(self):
		for values in [
			{"docstatus": 0},
			{"docstatus": 2},
			{"status": "Completed"},
			{"status": "Cancelled"},
			{"vuna_actual_completion": "2026-12-12 11:00:00"},
		]:
			trip = Trip(**{**vars(self.trip), **values})
			self.load.return_value = trip
			with self.subTest(values=values), self.assertRaises(ValueError):
				service.start_delivery_trip(trip, "2026-12-12 10:00:00", "Gate")
		self.write.assert_not_called()

	def test_transfer_stock_guards_are_not_bypassed_by_gate_departure(self):
		self.guard.side_effect = ValueError("Dispatch stock not posted")
		with self.assertRaisesRegex(ValueError, "stock not posted"):
			service.start_delivery_trip(self.trip, "2026-12-12 10:00:00", "Gate")
		self.write.assert_not_called()

	def test_gate_uses_the_notes_current_trip_and_checks_stop_membership_and_company(self):
		note = frappe._dict(name="DN", company="Company", delivery_trip="TRIP")
		with patch.object(scans.frappe.db, "exists", return_value=True) as exists:
			self.assertIs(scans._dispatch_trip(note), self.trip)
			exists.assert_called_once_with(
				"Delivery Stop", {"parent": "TRIP", "parenttype": "Delivery Trip", "delivery_note": "DN"}
			)
			self.trip.company = "Other"
			with self.assertRaises(ValueError):
				scans._dispatch_trip(note)
		self.trip.company = "Company"
		with patch.object(scans.frappe.db, "exists", return_value=False), self.assertRaises(ValueError):
			scans._dispatch_trip(note)

	def test_notes_without_a_trip_do_not_create_or_start_one(self):
		self.assertIsNone(scans._dispatch_trip(frappe._dict(name="DN", delivery_trip=None)))
		self.load.assert_not_called()
		self.write.assert_not_called()
