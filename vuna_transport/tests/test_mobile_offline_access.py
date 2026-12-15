"""Offline grants are bounded local permissions, never replacement server credentials."""

from unittest import TestCase
from unittest.mock import patch

from vuna_transport.services.mobile import mobile_device_service as mobile
from vuna_transport.services.mobile import mobile_offline_access_service as service


class TestMobileOfflineAccess(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework.session.user = "driver@example.test"
		self.framework.throw.side_effect = lambda message, *args: (_ for _ in ()).throw(ValueError(message))
		self.enterContext(patch.object(service, "_", side_effect=lambda message: message))
		self.enterContext(patch.object(service.time, "time", return_value=1000))
		self.framework.db.get_single_value.return_value = 24

	def test_grant_is_user_device_bound_without_any_server_login_secret(self):
		grant = service.issue_offline_access("INSTALL", "PHONE", "DRIVER")
		self.assertEqual(grant["user"], "driver@example.test")
		self.assertEqual(grant["installation_id"], "INSTALL")
		self.assertEqual(grant["device_identifier"], "PHONE")
		self.assertEqual(grant["expires_at"] - grant["issued_at"], 24 * 60 * 60 * 1000)
		self.assertNotIn("sid", grant)
		self.assertNotIn("password", grant)

	def test_zero_disables_and_missing_setting_uses_bounded_default(self):
		self.framework.db.get_single_value.return_value = 0
		self.assertFalse(service.issue_offline_access("INSTALL", "PHONE", "DRIVER")["allowed"])
		self.framework.db.get_single_value.return_value = None
		self.assertTrue(service.issue_offline_access("INSTALL", "PHONE", "DRIVER")["allowed"])

	def test_guest_or_missing_driver_does_not_receive_a_grant(self):
		self.assertIsNone(service.issue_offline_access("INSTALL", "PHONE", None))
		self.framework.session.user = "Guest"
		self.assertIsNone(service.issue_offline_access("INSTALL", "PHONE", "DRIVER"))
		self.framework.db.get_single_value.assert_not_called()

	def test_invalid_windows_are_rejected_and_the_maximum_is_seven_days(self):
		for value in (-1, 169, 2.5, "invalid", float("nan"), float("inf")):
			with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Offline Access Hours"):
				service.validate_offline_hours(value)
		self.assertEqual(service.validate_offline_hours(168), 168)

	def test_unauthorized_manifest_never_issues_offline_access(self):
		with (
			patch.object(mobile, "get_assigned_delivery_trips", return_value={"linked": False}),
			patch.object(mobile, "_get_rejection_reasons", return_value=[]),
			patch.object(service, "issue_offline_access") as issue,
		):
			response = mobile.get_mobile_offline_manifest("INSTALL", "PHONE")
		self.assertNotIn("offline_access", response)
		issue.assert_not_called()
