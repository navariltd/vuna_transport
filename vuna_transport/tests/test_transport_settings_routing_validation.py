"""Dormant Google configuration must not block unrelated settings saves."""

import unittest
from unittest.mock import patch

import frappe

from vuna_transport.services.routing import routing_policy_service as policy
from vuna_transport.vuna_transport.doctype.transport_settings.transport_settings import TransportSettings


class TestTransportSettingsRoutingValidation(unittest.TestCase):
	def setUp(self):
		self.enterContext(patch.object(policy.frappe, "throw", side_effect=ValueError))
		self.credentials = self.enterContext(
			patch("vuna_transport.services.routing.google_optimization_service.parse_credentials")
		)

	def settings(self, **values):
		settings = frappe._dict(
			enabled=1,
			routing_provider="Geographic Estimate",
			mobile_map_provider="Automatic",
			load_suggestion_option_count=3,
			demand_sources=[frappe._dict(source_document_type="Sales Order", creation_mode="Manual")],
			get_password=lambda *args, **kwargs: "credentials",
			**{field: 0 for field in policy.LIMITS},
		)
		settings.update(values)
		return settings

	def validate(self, **values):
		TransportSettings.validate(self.settings(**values))

	def test_non_google_provider_allows_unrelated_saves_with_zero_limits(self):
		self.validate()
		self.credentials.assert_not_called()

	def test_dormant_invalid_values_are_not_rewritten_or_used(self):
		settings = self.settings(routing_daily_request_limit=-5, enable_google_optimization=1)
		TransportSettings.validate(settings)
		self.assertEqual(settings.routing_daily_request_limit, -5)
		self.credentials.assert_not_called()

	def test_disabled_application_does_not_validate_inactive_google_services(self):
		self.validate(
			enabled=0, routing_provider="Google", enable_google_optimization=1, allow_driver_navigation=1
		)
		self.credentials.assert_not_called()

	def test_google_preview_ignores_disabled_optimization_driver_and_navigation_limits(self):
		self.validate(routing_provider="Google", routing_max_locations=100, routing_daily_request_limit=100)

	def test_google_preview_rejects_invalid_active_limits(self):
		for field in ("routing_max_locations", "routing_daily_request_limit"):
			values = dict(
				routing_provider="Google", routing_max_locations=100, routing_daily_request_limit=100
			)
			values[field] = 0
			with self.subTest(field=field), self.assertRaises(ValueError):
				self.validate(**values)

	def test_enabled_optimization_requires_its_limit_and_credentials(self):
		values = dict(
			routing_provider="Google",
			routing_max_locations=100,
			routing_daily_request_limit=100,
			enable_google_optimization=1,
		)
		with self.assertRaises(ValueError):
			self.validate(**values)
		self.credentials.assert_not_called()
		self.validate(**values, routing_daily_shipment_limit=1000)
		self.credentials.assert_called_once_with("credentials")

	def test_enabled_driver_previews_require_their_own_limit(self):
		values = dict(
			routing_provider="Google",
			routing_max_locations=100,
			routing_daily_request_limit=100,
			allow_driver_road_routes=1,
		)
		with self.assertRaises(ValueError):
			self.validate(**values)
		self.validate(**values, routing_mobile_daily_request_limit=25)

	def test_explicit_mobile_google_navigation_is_independent_of_desk_provider(self):
		with self.assertRaises(ValueError):
			self.validate(mobile_map_provider="Google Maps", allow_driver_navigation=1)
		self.validate(
			mobile_map_provider="Google Maps", allow_driver_navigation=1, navigation_daily_start_limit=25
		)

	def test_openstreetmap_does_not_validate_inactive_google_navigation(self):
		self.validate(mobile_map_provider="OpenStreetMap", allow_driver_navigation=1)

	def test_automatic_mobile_google_navigation_requires_navigation_limit(self):
		with self.assertRaises(ValueError):
			self.validate(
				routing_provider="Google",
				routing_max_locations=100,
				routing_daily_request_limit=100,
				allow_driver_navigation=1,
			)

	def test_runtime_still_rejects_zero_limits(self):
		for field in policy.LIMITS:
			with self.subTest(field=field), self.assertRaises(ValueError):
				policy.get_limit(self.settings(), field)
