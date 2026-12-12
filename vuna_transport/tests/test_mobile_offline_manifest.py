"""Bounded downloads must not silently promise complete offline work."""

from unittest import TestCase
from unittest.mock import patch

from vuna_transport.services.mobile import mobile_device_service as service


class TestMobileOfflineManifest(TestCase):
	def setUp(self):
		self.enterContext(patch.object(service, "_get_rejection_reasons", return_value=[]))
		self.enterContext(
			patch.object(service, "get_mobile_map_configuration", return_value={"provider": "openstreetmap"})
		)
		self.enterContext(patch.object(service, "now_datetime", return_value="2026-12-11 12:00:00"))

	def test_small_complete_download_has_no_limit_warning(self):
		result = service._offline_manifest_response({"linked": True, "trips": []})
		self.assertEqual(result["download_warnings"], [])
		self.assertEqual(result["map_config"], {"provider": "openstreetmap"})

	def test_trip_and_stop_query_boundaries_warn_before_driver_goes_offline(self):
		for trips in ([{"stops": []}] * 100, [{"stops": [{}] * 1000}]):
			with self.subTest(trip_count=len(trips)):
				result = service._offline_manifest_response({"linked": True, "trips": trips})
				self.assertTrue(result["download_warnings"])

	def test_item_query_boundary_warns_even_when_all_note_headers_arrived(self):
		result = service._offline_manifest_response(
			{"linked": True, "trips": []}, [{"delivery_note": {"items": [{}] * 10000}}]
		)
		self.assertTrue(result["download_warnings"])
