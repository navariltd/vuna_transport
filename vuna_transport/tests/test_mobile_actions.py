"""Offline retries preserve results without bypassing first-post authorization."""

import json
from datetime import UTC, datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import frappe

from vuna_transport.services.execution import trip_task_service as tasks
from vuna_transport.services.mobile import mobile_action_service as actions
from vuna_transport.services.mobile import mobile_request_service as requests
from vuna_transport.services.mobile import mobile_trip_execution_service as trips


class TestDurableMobileActions(TestCase):
	"""Real transactional DB receipts; only business action and identity are stubbed."""

	def setUp(self):
		self.original_user = frappe.session.user
		frappe.set_user("Administrator")
		self.addCleanup(frappe.set_user, self.original_user)
		frappe.db.savepoint("test_mobile_actions")
		self.addCleanup(frappe.db.rollback, save_point="test_mobile_actions")
		self.driver = frappe._dict(name="TEST-DRIVER")
		self.device = frappe._dict(name="TEST-DEVICE", user="Administrator", status="Active")
		self.auth = self.enterContext(
			patch.object(actions, "_require_mobile_driver", return_value=self.driver)
		)
		self.enterContext(patch.object(actions, "_find_device", side_effect=lambda *args: self.device))
		# Receipt persistence is real; these fake references aren't business fixtures.
		self.enterContext(patch("frappe.model.document.Document._validate_links"))
		self.post = Mock(return_value={"trip": {"name": "TRIP", "status": "In Transit"}, "created": True})
		self.request_id = uuid4().hex

		@actions.durable_mobile_action("test_action")
		def operation(installation_id, trip_name, device_identifier=None, request_id=None, occurred_at=None):
			return self.post()

		self.operation = operation

	def call(self, **kwargs):
		return self.operation(
			"INSTALL", kwargs.pop("trip_name", "TRIP"), request_id=self.request_id, **kwargs
		)

	def test_exact_replay_uses_durable_receipt_not_current_business_state(self):
		first = self.call()
		self.post.side_effect = AssertionError("Trip has since completed or been reassigned")
		self.assertEqual(self.call(), first)
		self.assertEqual(self.post.call_count, 1)
		self.assertEqual(self.auth.call_count, 2)
		self.assertTrue(frappe.db.exists(actions.RECEIPT_DOCTYPE, {"request_id": self.request_id}))

	def test_changed_trip_or_data_or_operation_is_not_acknowledged(self):
		self.call()
		for changes in ({"trip_name": "OTHER"}, {"occurred_at": datetime.now(UTC).isoformat()}):
			with self.subTest(changes=changes), self.assertRaises(frappe.ValidationError):
				self.call(**changes)
		other = actions.durable_mobile_action("different_operation")(self.operation.__wrapped__)
		with self.assertRaises(frappe.ValidationError):
			other("INSTALL", "TRIP", request_id=self.request_id)
		self.assertEqual(self.post.call_count, 1)

	def test_replay_still_requires_live_device_and_matching_driver(self):
		self.call()
		self.auth.side_effect = frappe.PermissionError("Revoked")
		with self.assertRaises(frappe.PermissionError):
			self.call()
		self.auth.side_effect = None
		self.driver.name = "NEW-DRIVER"
		with self.assertRaises(frappe.PermissionError):
			self.call()
		self.assertEqual(self.post.call_count, 1)

	def test_other_device_and_owner_never_reuse_a_receipt(self):
		self.call()
		self.device.name = "ANOTHER-DEVICE"
		self.call()
		self.assertEqual(self.post.call_count, 2)
		self.device.user = "Guest"
		with self.assertRaises(frappe.PermissionError):
			self.call()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.AuthenticationError):
			self.call()

	def test_document_nonce_is_scoped_even_when_the_legacy_field_is_globally_unique(self):
		self.post.side_effect = lambda: {"document_nonce": actions.mobile_action_request_key(self.request_id)}
		first = self.call()
		self.assertNotEqual(first["document_nonce"], self.request_id)
		self.assertEqual(self.call(), first)
		self.device.name = "OTHER-DEVICE"
		self.assertNotEqual(self.call(), first)
		self.assertEqual(actions.mobile_action_request_key(self.request_id), self.request_id)

	def test_receipt_datetime_is_site_naive_and_capture_is_not_replaced_by_sync_time(self):
		captured = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
		self.call(occurred_at=captured)
		stored = frappe.db.get_value(actions.RECEIPT_DOCTYPE, {"request_id": self.request_id}, "occurred_at")
		self.assertIsNone(stored.tzinfo)
		self.assertEqual(stored, actions.action_datetime(captured))

	def test_incident_sized_photo_payload_replays_and_changed_photo_cannot_amend_it(self):
		@actions.durable_mobile_action("report_incident")
		def operation(installation_id, trip_name, payload, device_identifier=None, request_id=None):
			return self.post()

		payload = {
			"request_id": self.request_id,
			"attachment": {
				"filename": "incident.png",
				"content_encoding": "base64",
				"content": "A" * 350_000,
			},
		}
		first = operation("I", "TRIP", payload)
		self.assertEqual(operation("I", "TRIP", payload), first)
		payload["attachment"]["content"] = "B" * 350_000
		with self.assertRaises(frappe.ValidationError):
			operation("I", "TRIP", payload)
		self.assertEqual(self.post.call_count, 1)

	def test_failed_first_post_has_no_receipt_and_can_be_retried(self):
		self.post.side_effect = frappe.ValidationError("Stops are not complete")
		with self.assertRaises(frappe.ValidationError):
			self.call()
		self.assertFalse(frappe.db.exists(actions.RECEIPT_DOCTYPE, {"request_id": self.request_id}))
		self.post.side_effect = None
		self.call()
		self.assertEqual(self.post.call_count, 2)

	def test_receipt_failure_rolls_back_business_writes(self):
		comment_name = "test-mobile-action-" + uuid4().hex

		def write():
			frappe.get_doc({"doctype": "Comment", "comment_type": "Info", "content": comment_name}).insert()
			return {"ok": True}

		self.post.side_effect = write
		from vuna_transport.vuna_transport.doctype.transport_mobile_action_receipt.transport_mobile_action_receipt import (
			TransportMobileActionReceipt,
		)

		with patch.object(TransportMobileActionReceipt, "validate", side_effect=frappe.ValidationError):
			with self.assertRaises(frappe.ValidationError):
				self.call()
		self.assertFalse(frappe.db.exists("Comment", {"content": comment_name}))
		self.assertFalse(frappe.db.exists(actions.RECEIPT_DOCTYPE, {"request_id": self.request_id}))

	def test_old_capture_time_is_not_revalidated_on_accepted_replay(self):
		captured = datetime.now(UTC).isoformat()
		first = self.call(occurred_at=captured)
		with patch.object(actions, "validate_occurred_at", side_effect=AssertionError("Now too old")):
			self.assertEqual(self.call(occurred_at=captured), first)

	def test_payload_aliases_and_json_encoding_have_same_identity(self):
		@actions.durable_mobile_action("test_payload")
		def operation(installation_id, trip_name, payload, device_identifier=None, request_id=None):
			return self.post(payload)

		payload = {"description": "A delay", "request_id": self.request_id}
		first = operation("INSTALL", "TRIP", payload)
		self.assertEqual(operation("INSTALL", "TRIP", json.dumps(payload)), first)
		self.assertEqual(
			operation("INSTALL", "TRIP", {"description": "A delay"}, request_id=self.request_id), first
		)
		with self.assertRaises(frappe.ValidationError):
			operation("INSTALL", "TRIP", {**payload, "description": "Changed"})
		with self.assertRaises(frappe.ValidationError):
			operation("INSTALL", "TRIP", payload, request_id=uuid4().hex)
		self.assertEqual(self.post.call_count, 1)

	def test_legacy_trip_call_needs_no_receipt_but_runs_existing_action(self):
		self.operation("INSTALL", "TRIP")
		self.post.assert_called_once()
		self.auth.assert_not_called()

	def test_invalid_ids_and_payloads_are_validation_errors(self):
		for value in ("", "short", "a" * 16 + "\n", [], 10):
			with self.subTest(value=value), self.assertRaises(frappe.ValidationError):
				self.operation("INSTALL", "TRIP", request_id=value)
		self.post.assert_not_called()


class TestMobileActionRules(TestCase):
	def test_capture_time_requires_timezone_and_bounded_age(self):
		for value in (
			"2026-01-01",
			"2026-01-01T01:00:00",
			[],
			"bad",
			(datetime.now(UTC) - timedelta(days=8)).isoformat(),
			(datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
		):
			with self.subTest(value=value), self.assertRaises(frappe.ValidationError):
				actions.validate_occurred_at(value)
		captured = datetime.now(UTC).isoformat()
		with patch.object(actions, "get_system_timezone", return_value="Africa/Nairobi"):
			self.assertEqual(
				actions.action_datetime(captured).hour, (datetime.fromisoformat(captured).hour + 3) % 24
			)

	def test_completion_capability_uses_the_same_task_guard_as_submission(self):
		trip = frappe._dict(name="TRIP", docstatus=1, status="Completed", vuna_actual_start="START")
		stops = [frappe._dict(name="STOP", visited=1)]
		with patch.object(tasks.frappe.db, "exists", return_value=True):
			self.assertFalse(trips.get_mobile_execution_actions(trip, stops)["can_complete"])
			with self.assertRaises(frappe.ValidationError):
				tasks.require_tasks_complete(trip)
		with patch.object(tasks.frappe.db, "exists", return_value=False):
			self.assertTrue(trips.get_mobile_execution_actions(trip, stops)["can_complete"])
			for change in ({"vuna_actual_completion": "DONE"}, {"vuna_actual_start": None}, {"docstatus": 2}):
				with self.subTest(change=change):
					self.assertFalse(
						trips.get_mobile_execution_actions(frappe._dict({**trip, **change}), stops)[
							"can_complete"
						]
					)
			self.assertFalse(
				trips.get_mobile_execution_actions(trip, [frappe._dict(visited=0)])["can_complete"]
			)
			trip.vuna_task_based = 1
			self.assertFalse(trips.get_mobile_execution_actions(trip, stops)["can_complete"])

	def test_complete_uses_original_time_and_rechecks_stops(self):
		trip = frappe._dict(
			name="TRIP", status="In Transit", vuna_actual_start=datetime.now() - timedelta(days=2)
		)
		captured = (datetime.now(UTC) - timedelta(days=1)).isoformat()
		with (
			patch.object(trips, "_lock_assigned_trip", return_value=(frappe._dict(full_name="Driver"), trip)),
			patch.object(tasks, "require_tasks_complete") as guard,
			patch.object(
				trips, "_trip_stop_rows", return_value=[frappe._dict(name="STOP", visited=0)]
			) as stops,
			patch.object(frappe.db, "set_value") as write,
			patch.object(trips, "_execution_response", return_value={"ok": True}),
		):
			with self.assertRaises(frappe.ValidationError):
				trips.complete_mobile_delivery_trip.__wrapped__("I", "TRIP", occurred_at=captured)
			write.assert_not_called()
			stops.return_value = [frappe._dict(name="STOP", visited=1)]
			trip.reload, trip.add_comment = Mock(), Mock()
			trips.complete_mobile_delivery_trip.__wrapped__("I", "TRIP", occurred_at=captured)
			self.assertEqual(
				write.call_args.args[2]["vuna_actual_completion"], actions.action_datetime(captured)
			)
			self.assertEqual(guard.call_count, 2)


class TestMobileOfflineActionSetup(TestCase):
	def setUp(self):
		self.enterContext(
			patch.object(
				requests,
				"get_mobile_request_setup",
				side_effect=lambda *args: {
					"trip": {"name": "TRIP", "company": "Company"},
					"warehouses": [],
					"permissions": {"material_request": True},
				},
			)
		)
		self.enterContext(patch.object(frappe, "has_permission", return_value=True))
		self.hooks = self.enterContext(patch.object(frappe, "get_hooks", return_value={}))
		self.catalog = self.enterContext(patch.object(frappe, "get_list", return_value=[]))

	def test_catalog_is_bounded_and_never_silently_partial(self):
		self.catalog.side_effect = lambda doctype, **kwargs: (
			[frappe._dict(name="ITEM")] * (requests.MAX_OFFLINE_MATERIAL_ITEMS + 1)
			if doctype == "Item"
			else []
		)
		result = requests.get_mobile_trip_offline_action_setup("I", "TRIP")
		self.assertFalse(result["material_items_complete"])
		self.assertEqual(result["material_items"], [])
		self.assertFalse(result["policy"]["material_request"]["offline_allowed"])
		item_query = self.catalog.call_args_list[0].kwargs
		self.assertEqual(item_query["limit_page_length"], requests.MAX_OFFLINE_MATERIAL_ITEMS + 1)
		self.assertEqual(item_query["filters"], {"disabled": 0, "is_stock_item": 1, "has_variants": 0})

	def test_override_catalog_is_used_instead_of_generic_inventory(self):
		self.hooks.return_value = {"vuna_transport.api.search_mobile_material_items": ["custom.search"]}
		search = Mock(return_value=[{"name": "AUTHORIZED"}])
		with patch.object(frappe, "get_attr", return_value=search):
			result = requests.get_mobile_trip_offline_action_setup("I", "TRIP", "D")
		search.assert_called_once_with(installation_id="I", trip_name="TRIP", device_identifier="D")
		self.assertEqual(result["material_items"], [{"name": "AUTHORIZED"}])
		self.assertFalse(result["material_items_complete"])
		self.assertTrue(result["material_items_partial"])
		self.assertTrue(all(call.args[0] != "Item" for call in self.catalog.call_args_list))
		self.assertFalse(result["policy"]["fuel_authorization"]["included"])

	def test_standard_site_without_a_catalog_override_downloads_complete_authorized_choices(self):
		self.catalog.side_effect = lambda doctype, **kwargs: (
			[frappe._dict(name="GLOVES", item_name="Gloves", stock_uom="Pair")]
			if doctype == "Item"
			else [frappe._dict(name="Stores", warehouse_name="Stores")]
		)
		result = requests.get_mobile_trip_offline_action_setup("I", "TRIP", "D")
		self.assertTrue(result["material_items_complete"])
		self.assertFalse(result["material_items_partial"])
		self.assertTrue(result["warehouses_complete"])
		self.assertTrue(result["policy"]["material_request"]["offline_allowed"])
		self.assertEqual(result["material_items"][0]["name"], "GLOVES")
		self.assertEqual(result["request_setup"]["warehouses"][0]["name"], "Stores")
		self.assertEqual(
			result["policy"]["material_request"]["catalog_method"],
			"vuna_transport.api.search_mobile_material_items",
		)

	def test_lack_of_item_permission_does_not_leak_inventory(self):
		with patch.object(frappe, "has_permission", return_value=False):
			result = requests.get_mobile_trip_offline_action_setup("I", "TRIP")
		self.catalog.assert_not_called()
		self.assertFalse(result["material_items_complete"])
		self.assertEqual(result["material_items"], [])
