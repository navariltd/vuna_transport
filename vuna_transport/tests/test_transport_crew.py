"""Casual crew need no Employee/User records and must not rewrite trip history."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from vuna_transport.services.fleet import crew_service as service
from vuna_transport.vuna_transport.doctype.transport_crew_member.transport_crew_member import (
	TransportCrewMember,
)


class Document(frappe._dict):
	def get_doc_before_save(self):
		return self.get("previous")

	def set(self, key, value):
		self[key] = [frappe._dict(row) for row in value] if isinstance(value, list) else value


class TestTransportCrew(TestCase):
	def setUp(self):
		self.member = frappe._dict(
			name="TCM-1",
			crew_member_name="Casual One",
			phone_number="+254700000001",
			disabled=0,
			check_permission=MagicMock(),
		)
		self.get_doc = self.enterContext(patch.object(service.frappe, "get_doc", return_value=self.member))
		self.allocation = Document(
			name="VA-1",
			company="Company",
			docstatus=0,
			crew=[frappe._dict(crew_member="TCM-1", crew_member_name="Forged", phone_number="999")],
		)
		self.trip = Document(
			name="TRIP",
			company="Company",
			docstatus=1,
			vuna_vehicle_allocation="VA-1",
			vuna_current_vehicle_allocation="VA-1",
			vuna_crew=[],
			meta=SimpleNamespace(has_field=lambda field: True),
		)

	def test_assignment_snapshots_authoritative_contacts_without_an_employee(self):
		service.validate_allocation_crew(self.allocation)
		row = self.allocation.crew[0]
		self.assertEqual((row.crew_member_name, row.phone_number), ("Casual One", "+254700000001"))
		self.get_doc.assert_called_once_with("Transport Crew Member", "TCM-1")
		self.member.check_permission.assert_called_once_with("read")

	def test_optional_crew_keeps_existing_allocations_valid(self):
		self.allocation.crew = []
		service.validate_allocation_crew(self.allocation)
		self.get_doc.assert_not_called()

	def test_direct_entry_requires_no_master_record_and_keeps_phone_optional(self):
		self.allocation.crew = [
			frappe._dict(crew_member_name="  Impromptu Casual  "),
			frappe._dict(crew_member_name="Another Casual", phone_number="  +254700000003  "),
		]
		service.validate_allocation_crew(self.allocation)
		self.get_doc.assert_not_called()
		self.assertEqual(self.allocation.crew[0].crew_member_name, "Impromptu Casual")
		self.assertEqual(self.allocation.crew[0].phone_number, "")
		self.assertEqual(self.allocation.crew[1].phone_number, "+254700000003")
		self.assertFalse(any(row.crew_member for row in self.allocation.crew))

	def test_empty_direct_entry_is_rejected(self):
		for name in (None, "", "  "):
			self.allocation.crew = [frappe._dict(crew_member_name=name)]
			with self.subTest(name=name), self.assertRaises(frappe.ValidationError):
				service.validate_allocation_crew(self.allocation)
		self.get_doc.assert_not_called()

	def test_linked_and_direct_entries_can_be_mixed_and_copied_to_trip(self):
		self.allocation.crew.append(frappe._dict(crew_member_name="Impromptu Casual", phone_number=None))
		service.validate_allocation_crew(self.allocation)
		self.get_doc.assert_called_once_with("Transport Crew Member", "TCM-1")
		service.copy_allocation_crew(self.trip, self.allocation)
		self.assertEqual(self.trip.vuna_crew[0].crew_member, "TCM-1")
		self.assertEqual(self.trip.vuna_crew[1].crew_member, "")
		self.assertEqual(self.trip.vuna_crew[1].crew_member_name, "Impromptu Casual")

	def test_manual_names_are_not_treated_as_unique_master_identities(self):
		self.allocation.crew = [frappe._dict(crew_member_name="John"), frappe._dict(crew_member_name="John")]
		service.validate_allocation_crew(self.allocation)
		self.get_doc.assert_not_called()
		self.assertEqual(len(self.allocation.crew), 2)

	def test_direct_entry_history_cannot_be_changed_on_submitted_allocation(self):
		self.allocation.docstatus = 1
		self.allocation.crew = [frappe._dict(crew_member_name="Impromptu Casual")]
		self.allocation.previous = Document(docstatus=1, crew=copy.deepcopy(self.allocation.crew))
		service.validate_allocation_crew(self.allocation)
		self.allocation.crew[0].crew_member_name = "Different Person"
		with self.assertRaises(frappe.ValidationError):
			service.validate_allocation_crew(self.allocation)
		self.get_doc.assert_not_called()

	def test_duplicate_and_disabled_crew_are_blocked(self):
		self.allocation.crew.append(frappe._dict(crew_member="TCM-1"))
		with self.assertRaises(frappe.ValidationError):
			service.validate_allocation_crew(self.allocation)
		self.allocation.crew.pop()
		self.member.disabled = 1
		with self.assertRaises(frappe.ValidationError):
			service.validate_allocation_crew(self.allocation)

	def test_disabled_member_is_checked_again_when_draft_is_submitted(self):
		self.allocation.previous = Document(docstatus=0)
		self.allocation.docstatus = 1
		self.member.disabled = 1
		with self.assertRaises(frappe.ValidationError):
			service.validate_allocation_crew(self.allocation)

	def test_crew_read_permissions_are_not_bypassed(self):
		self.member.check_permission.side_effect = frappe.PermissionError
		with self.assertRaises(frappe.PermissionError):
			service.validate_allocation_crew(self.allocation)

	def test_existing_submitted_allocations_do_not_refetch_master_contacts(self):
		self.allocation.docstatus = 1
		self.allocation.crew[0].crew_member_name = "Historical Name"
		self.allocation.previous = Document(docstatus=1, crew=copy.deepcopy(self.allocation.crew))
		service.validate_allocation_crew(self.allocation)
		self.get_doc.assert_not_called()
		self.assertEqual(self.allocation.crew[0].crew_member_name, "Historical Name")
		self.allocation.crew = []
		with self.assertRaises(frappe.ValidationError):
			service.validate_allocation_crew(self.allocation)

	def test_trip_gets_a_separate_copy_of_the_allocation_snapshot(self):
		service.validate_allocation_crew(self.allocation)
		service.copy_allocation_crew(self.trip, self.allocation)
		self.allocation.crew[0].phone_number = "changed"
		self.assertEqual(self.trip.vuna_crew[0].phone_number, "+254700000001")

	def test_new_trip_crew_is_taken_from_its_submitted_allocation(self):
		self.allocation.docstatus = 1
		self.allocation.check_permission = MagicMock()
		self.get_doc.return_value = self.allocation
		service.validate_trip_crew(self.trip)
		self.assertEqual(self.trip.vuna_crew[0].crew_member, "TCM-1")
		self.allocation.check_permission.assert_called_once_with("read")

	def test_draft_foreign_or_cancelled_allocation_cannot_supply_new_trip_crew(self):
		self.allocation.check_permission = MagicMock()
		self.get_doc.return_value = self.allocation
		for status, company in ((0, "Company"), (2, "Company"), (1, "Other")):
			self.allocation.docstatus, self.allocation.company = status, company
			with self.subTest(status=status, company=company), self.assertRaises(frappe.ValidationError):
				service.validate_trip_crew(self.trip)

	def test_ordinary_trip_saves_preserve_contacts_and_reject_tampering(self):
		service.copy_allocation_crew(self.trip, self.allocation)
		self.trip.previous = Document(
			vuna_current_vehicle_allocation="VA-1", vuna_crew=copy.deepcopy(self.trip.vuna_crew)
		)
		service.validate_trip_crew(self.trip)
		self.get_doc.assert_not_called()
		self.trip.vuna_crew[0].crew_member_name = "Changed"
		with self.assertRaises(frappe.ValidationError):
			service.validate_trip_crew(self.trip)

	def test_reallocation_replaces_current_trip_crew_without_editing_old_allocation(self):
		original = service.crew_snapshot(self.allocation)
		other = Document(
			crew=[frappe._dict(crew_member="TCM-2", crew_member_name="Casual Two", phone_number=None)]
		)
		self.trip.update_child_table = MagicMock()
		service.sync_reallocated_trip_crew(self.trip, other)
		self.assertEqual(self.trip.vuna_crew[0].crew_member, "TCM-2")
		self.assertEqual(self.trip.vuna_crew[0].docstatus, 1)
		self.assertEqual(service.crew_snapshot(self.allocation), original)
		self.trip.update_child_table.assert_called_once_with("vuna_crew")
		other.crew = []
		service.sync_reallocated_trip_crew(self.trip, other)
		self.assertEqual(self.trip.vuna_crew, [])

	def test_blank_phone_normalization_does_not_break_historical_trip_saves(self):
		self.trip.vuna_crew = [
			frappe._dict(crew_member="TCM-1", crew_member_name="Casual One", phone_number="")
		]
		self.trip.previous = Document(
			vuna_current_vehicle_allocation="VA-1",
			vuna_crew=[frappe._dict(crew_member="TCM-1", crew_member_name="Casual One", phone_number=None)],
		)
		service.validate_trip_crew(self.trip)

	def test_blank_phone_normalization_does_not_break_submitted_allocation_saves(self):
		self.allocation.docstatus = 1
		self.allocation.crew[0].phone_number = ""
		self.allocation.previous = Document(docstatus=1, crew=copy.deepcopy(self.allocation.crew))
		self.allocation.previous.crew[0].phone_number = None
		service.validate_allocation_crew(self.allocation)
		self.get_doc.assert_not_called()

	def test_master_accepts_names_without_employee_or_user_links(self):
		member = SimpleNamespace(crew_member_name="  Casual Name  ")
		TransportCrewMember.validate(member)
		self.assertEqual(member.crew_member_name, "Casual Name")
		member.crew_member_name = "  "
		with self.assertRaises(frappe.ValidationError):
			TransportCrewMember.validate(member)

	def test_metadata_has_no_employment_dependency_or_live_contact_fetches(self):
		root = Path(__file__).resolve().parents[1] / "vuna_transport" / "doctype"
		master = json.loads((root / "transport_crew_member" / "transport_crew_member.json").read_text())
		child = json.loads(
			(root / "transport_crew_assignment" / "transport_crew_assignment.json").read_text()
		)
		self.assertFalse(any(field.get("options") in ("Employee", "User") for field in master["fields"]))
		self.assertFalse(any(field.get("fetch_from") for field in child["fields"]))
		fields = {field["fieldname"]: field for field in child["fields"]}
		self.assertFalse(fields["crew_member"].get("reqd"))
		self.assertTrue(fields["crew_member_name"]["reqd"])
		self.assertFalse(fields["phone_number"].get("reqd"))
		self.assertEqual(fields["crew_member_name"]["read_only_depends_on"], "eval:!!doc.crew_member")
		self.assertFalse(
			next(field for field in master["fields"] if field["fieldname"] == "phone_number").get("reqd")
		)
