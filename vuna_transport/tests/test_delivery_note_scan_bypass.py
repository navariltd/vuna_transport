"""Explicit site-controlled direct dispatch retains permissions and truthful audit events."""

import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import delivery_note_scan_service as service


class TestDirectDispatchScan(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework.throw.side_effect = lambda message, *a, **kw: (_ for _ in ()).throw(
			ValueError(message)
		)
		self.framework.PermissionError = frappe.PermissionError
		self.framework.ValidationError = frappe.ValidationError
		self.framework.get_roles.return_value = ["Gate Officer"]
		self.framework.get_cached_doc.return_value = frappe._dict(
			allowed_loaded_scan_roles=[frappe._dict(role="Loader")],
			allowed_dispatched_scan_roles=[frappe._dict(role="Gate Officer")],
		)
		self.framework.db.get_single_value.return_value = 0
		self.framework.has_permission.return_value = True
		self.enterContext(patch.object(service, "_", side_effect=lambda message: message))
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.doc = frappe._dict(
			name="DN-1",
			company="Company",
			docstatus=1,
			is_return=0,
			vuna_dispatch_status="Ready for Loading",
			vuna_dispatch_scan_count=0,
		)
		self.resolve = self.enterContext(patch.object(service, "_resolve_qr_token", return_value=self.doc))
		self.event = Mock()
		self.event.name = "EVENT-1"
		self.framework.get_doc.return_value = self.event

	def test_default_requires_loaded_before_dispatch(self):
		with self.assertRaisesRegex(ValueError, "cannot be marked dispatched"):
			service.scan_delivery_note_qr("token", "Dispatched")
		self.event.insert.assert_not_called()
		self.framework.db.set_value.assert_not_called()

	def test_direct_dispatch_records_real_previous_status_without_fake_loading(self):
		self.framework.db.get_single_value.return_value = 1
		result = service.scan_delivery_note_qr("token", "Dispatched", remarks="Gate departure")
		self.assertEqual(result["previous_status"], "Ready for Loading")
		self.assertEqual(result["status"], "Dispatched")
		self.event.insert.assert_called_once()
		payload = self.framework.get_doc.call_args.args[0]
		self.assertEqual(payload["previous_status"], "Ready for Loading")
		self.assertEqual(payload["new_status"], "Dispatched")
		self.assertEqual(payload["action"], "Dispatched")
		self.assertEqual(payload["remarks"], "Gate departure")
		self.assertEqual(payload["scanned_by"], self.framework.session.user)
		self.permission.assert_called_once_with(self.doc, "read")
		values = self.framework.db.set_value.call_args.args[2]
		self.assertEqual(values["vuna_dispatch_scan_count"], 1)

	def test_loaded_notes_can_still_be_dispatched_without_bypass(self):
		self.doc.vuna_dispatch_status = "Loaded"
		result = service.scan_delivery_note_qr("token", "Dispatched")
		self.assertEqual(result["previous_status"], "Loaded")

	def test_missing_or_false_setting_does_not_enable_bypass(self):
		for value in (None, 0, "0"):
			self.framework.db.get_single_value.return_value = value
			with self.subTest(value=value), self.assertRaises(ValueError):
				service.scan_delivery_note_qr("token", "Dispatched")

	def test_bypass_does_not_grant_dispatch_to_loading_only_role(self):
		self.framework.db.get_single_value.return_value = 1
		self.framework.get_roles.return_value = ["Loader"]
		with self.assertRaisesRegex(ValueError, "permission"):
			service.scan_delivery_note_qr("token", "Dispatched")
		self.resolve.assert_not_called()
		self.event.insert.assert_not_called()

	def test_direct_dispatch_does_not_require_loading_role(self):
		self.framework.db.get_single_value.return_value = 1
		self.assertEqual(service.get_available_scan_actions(), {"Loaded": False, "Dispatched": True})
		service.scan_delivery_note_qr("token", "Dispatched")

	def test_bypass_does_not_skip_submission_or_allow_sales_returns(self):
		self.framework.db.get_single_value.return_value = 1
		for docstatus, is_return in ((0, 0), (2, 0), (1, 1)):
			self.doc.docstatus, self.doc.is_return = docstatus, is_return
			with self.subTest(docstatus=docstatus, is_return=is_return), self.assertRaises(ValueError):
				service.scan_delivery_note_qr("token", "Dispatched")
		self.event.insert.assert_not_called()

	def test_bypass_does_not_allow_duplicate_dispatch_or_other_statuses(self):
		self.framework.db.get_single_value.return_value = 1
		for status in ("Dispatched", "Cancelled", "Completed"):
			self.doc.vuna_dispatch_status = status
			with self.subTest(status=status), self.assertRaises(ValueError):
				service.scan_delivery_note_qr("token", "Dispatched")
		self.event.insert.assert_not_called()

	def test_bypass_keeps_audit_event_permission_requirement(self):
		self.framework.db.get_single_value.return_value = 1
		self.framework.has_permission.return_value = False
		with self.assertRaisesRegex(ValueError, "record Delivery Note scans"):
			service.scan_delivery_note_qr("token", "Dispatched")
		self.event.insert.assert_not_called()

	def test_loading_action_is_unchanged(self):
		self.framework.get_roles.return_value = ["Loader"]
		self.framework.db.get_single_value.return_value = 1
		result = service.scan_delivery_note_qr("token", "Loaded")
		self.assertEqual((result["previous_status"], result["status"]), ("Ready for Loading", "Loaded"))

	def test_dispatch_starts_the_linked_trip_using_the_audit_events_timestamp(self):
		self.doc.vuna_dispatch_status = "Loaded"
		trip = frappe._dict(name="TRIP")
		with (
			patch.object(service, "_dispatch_trip", return_value=trip),
			patch(
				"vuna_transport.services.execution.trip_departure_service.start_delivery_trip",
				return_value=(trip, True),
			) as start,
		):
			result = service.scan_delivery_note_qr("token", "Dispatched")
			payload = self.framework.get_doc.call_args.args[0]
			self.assertEqual(start.call_args.args[:2], (trip, payload["scanned_at"]))
			self.assertIn("EVENT-1", start.call_args.args[2])
			self.assertEqual((result["delivery_trip"], result["trip_started"]), ("TRIP", True))

	def test_loading_and_duplicate_dispatch_never_attempt_to_start_a_trip(self):
		with patch.object(service, "_dispatch_trip") as trip:
			self.framework.get_roles.return_value = ["Loader"]
			service.scan_delivery_note_qr("token", "Loaded")
			self.framework.get_roles.return_value = ["Gate Officer"]
			self.doc.vuna_dispatch_status = "Dispatched"
			with self.assertRaises(ValueError):
				service.scan_delivery_note_qr("token", "Dispatched")
			trip.assert_not_called()

	def test_duplicate_is_identified_without_creating_an_event_or_changing_stock_status(self):
		for action, role in (("Loaded", "Loader"), ("Dispatched", "Gate Officer")):
			with self.subTest(action=action):
				self.framework.get_roles.return_value = [role]
				self.doc.vuna_dispatch_status = action
				with self.assertRaises(ValueError):
					service.scan_delivery_note_qr("token", action)
				self.assertIs(self.framework.throw.call_args.args[1], service.DeliveryNoteAlreadyScannedError)
		self.event.insert.assert_not_called()
		self.framework.db.set_value.assert_not_called()

	def test_setting_is_opt_in_and_next_to_scan_permissions(self):
		path = Path(__file__).parents[1] / "vuna_transport/doctype/transport_settings/transport_settings.json"
		definition = json.loads(path.read_text())
		field = next(
			row for row in definition["fields"] if row["fieldname"] == "allow_dispatch_without_loading_scan"
		)
		self.assertEqual(field["fieldtype"], "Check")
		self.assertEqual(field["default"], "0")
		order = definition["field_order"]
		self.assertLess(order.index("scan_permissions_section"), order.index(field["fieldname"]))
		self.assertLess(order.index(field["fieldname"]), order.index("allowed_dispatched_scan_roles"))


class TestScanDocumentLoading(unittest.TestCase):
	def test_valid_signature_uses_locked_lazy_document_and_invalid_signature_never_loads(self):
		with (
			patch.object(service, "frappe") as framework,
			patch.object(service, "_secret", return_value="test-secret"),
		):
			token = service.build_delivery_note_qr_token("DN-TEST")
			service._resolve_qr_token(token)
			framework.get_lazy_doc.assert_called_once_with("Delivery Note", "DN-TEST", for_update=True)
			framework.get_doc.assert_not_called()
			framework.get_lazy_doc.reset_mock()
			framework.throw.side_effect = ValueError("invalid signature")
			with self.assertRaises(ValueError):
				service._resolve_qr_token(token.replace("DN-TEST", "DN-OTHER"))
			framework.get_lazy_doc.assert_not_called()
