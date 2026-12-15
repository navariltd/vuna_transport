"""Real QB SELECTs against disposable memory fixtures; never write to the site."""

import re
import sqlite3
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from vuna_transport.services.mobile import mobile_proof_history_service as history


def document(**fields):
	return SimpleNamespace(**fields, get=fields.get)


class TestMobileProofHistory(TestCase):
	def setUp(self):
		self.memory = sqlite3.connect(":memory:")
		self.memory.row_factory = sqlite3.Row
		self.addCleanup(self.memory.close)
		self.memory.execute(
			'CREATE TABLE "tabTransport Mobile Device" '
			"(name, user, status, installation_id, latest_installation_id, device_identifier)"
		)
		self.memory.execute(
			'INSERT INTO "tabTransport Mobile Device" VALUES '
			"('DEVICE', 'driver@example.com', 'Active', 'INSTALL', 'LATEST', 'PHONE')"
		)
		self.memory.execute('CREATE TABLE "tabDriver" (name, user)')
		self.memory.execute("INSERT INTO \"tabDriver\" VALUES ('DRIVER', 'driver@example.com')")
		self.memory.execute(
			'CREATE TABLE "tabDelivery Trip" '
			"(name, docstatus INTEGER, driver, vuna_current_driver, company, status)"
		)
		columns = ", ".join(
			f'"{field}" {"INTEGER" if field == "docstatus" else "TEXT"}'
			for field in (*history.SUMMARY_FIELDS, "company")
		)
		self.memory.execute(f'CREATE TABLE "tabProof of Delivery" ({columns})')
		self.trips = {}
		self.proofs = {}
		self.sql = []
		self.db = MagicMock(db_type="mariadb")
		self.db.sql.side_effect = self.execute_select
		# frappe.local resolves attributes dynamically, so mock.patch can mistake
		# an existing binding for a newly created attribute and delete it on exit.
		# Preserve the runner-owned DB explicitly; never destroy its local context.
		missing = object()
		previous_db = getattr(frappe.local, "db", missing)

		def restore_database():
			if previous_db is missing:
				del frappe.local.db
			else:
				frappe.local.db = previous_db

		self.addCleanup(restore_database)
		frappe.local.db = self.db
		self.enterContext(patch.object(frappe, "session", frappe._dict(user="driver@example.com")))
		self.enterContext(patch.object(frappe, "get_meta", return_value=MagicMock(has_field=lambda f: True)))
		self.load = self.enterContext(patch.object(frappe, "get_doc", side_effect=self.get_doc))
		self.company = self.enterContext(patch.object(history, "require_company_access"))
		self.enterContext(patch.object(history.mobile, "_get_rejection_reasons", return_value=[]))
		self.enterContext(patch.object(frappe, "throw", side_effect=self.throw))

	@staticmethod
	def throw(message, exc=frappe.ValidationError):
		raise exc(message)

	def execute_select(self, query, params=None, **kwargs):
		self.assertTrue(query.upper().startswith("SELECT "), query)
		self.sql.append(query)
		query = re.sub(r"%\((\w+)\)s", r":\1", query)
		return [frappe._dict(dict(row)) for row in self.memory.execute(query, params or {})]

	def get_doc(self, doctype, name):
		return (self.trips if doctype == "Delivery Trip" else self.proofs)[name]

	def add_proof(
		self,
		name="POD",
		driver="DRIVER",
		current="OTHER",
		trip_status=1,
		pod_status=1,
		company="Company A",
		status="Completed",
		customer="CUSTOMER",
	):
		trip = f"TRIP-{name}"
		self.memory.execute(
			'INSERT INTO "tabDelivery Trip" VALUES (?, ?, ?, ?, ?, ?)',
			(trip, trip_status, driver, current, company, status),
		)
		self.trips[trip] = document(
			name=trip,
			docstatus=trip_status,
			driver=driver,
			vuna_current_driver=current,
			company=company,
			meta=MagicMock(has_field=lambda f: True),
		)
		fields = dict.fromkeys(history.SUMMARY_FIELDS)
		fields.update(
			name=name,
			docstatus=pod_status,
			delivery_trip=trip,
			company=company,
			status="Accepted",
			proof_type="Transfer Receipt",
			customer=customer,
			delivery_datetime="2026-12-12 10:00:00",
			modified="2026-12-12 11:00:00",
		)
		self.memory.execute(
			'INSERT INTO "tabProof of Delivery" VALUES (' + ",".join("?" for _ in fields) + ")",
			tuple(fields.values()),
		)
		fields.update(dict.fromkeys((*history.DETAIL_FIELDS, "delivery_address", "remarks", "notes")))
		fields.update(
			proof_type="Transfer Receipt",
			transport_trip_task="TASK",
			outcome="Completed",
			signature="/private/files/signature.svg",
			delivery_photo="/private/files/photo.jpg",
			payload_hash="SECRET",
			evidence=[],
			items=[],
		)
		self.proofs[name] = document(**fields)
		return self.proofs[name]

	def list(self, **kwargs):
		return history.get_mobile_driver_proofs("INSTALL", **kwargs)

	def detail(self, name="POD"):
		return history.get_mobile_driver_proof("INSTALL", name, "PHONE")

	def test_completed_original_and_current_assignments_and_submission_filters(self):
		self.add_proof("ORIGINAL")
		self.add_proof("CURRENT", driver="OTHER", current="DRIVER")
		self.add_proof("FOREIGN", driver="OTHER", current="OTHER")
		for value in (0, 2):
			self.add_proof(f"TRIP{value}", trip_status=value)
			self.add_proof(f"POD{value}", pod_status=value)
		self.assertEqual({p["name"] for p in self.list()["proofs"]}, {"ORIGINAL", "CURRENT"})
		for name in ("ORIGINAL", "CURRENT"):
			self.assertEqual(self.detail(name)["proof"]["name"], name)
		self.assertFalse(self.list()["has_more"])

	def test_pagination_covers_more_than_100_trips_without_overlap(self):
		for i in range(135):
			self.add_proof(f"POD-{i:03}")
		first = self.list()
		second = self.list(start=50)
		last = self.list(start=100)
		self.assertEqual([len(page["proofs"]) for page in (first, second, last)], [50, 50, 35])
		self.assertEqual([page["has_more"] for page in (first, second, last)], [True, True, False])
		self.assertEqual(len({p["name"] for page in (first, second, last) for p in page["proofs"]}), 135)
		self.assertEqual(len(self.list(limit=1000, start=-8)["proofs"]), 100)
		self.assertEqual(len(self.list(limit=0)["proofs"]), 50)
		self.assertEqual(len(self.list(limit=-1)["proofs"]), 1)
		self.assertEqual(self.list(start=999), {"proofs": [], "has_more": False})

	def test_exact_page_boundary_does_not_claim_more(self):
		for i in range(50):
			self.add_proof(f"POD-{i:03}")
		self.assertEqual(len(self.list()["proofs"]), 50)
		self.assertFalse(self.list()["has_more"])

	def test_legacy_trip_without_current_driver_field(self):
		self.add_proof("ORIGINAL")
		self.add_proof("CURRENT", driver="OTHER", current="DRIVER")
		with patch.object(frappe, "get_meta", return_value=MagicMock(has_field=lambda f: False)):
			self.assertEqual([row["name"] for row in self.list()["proofs"]], ["ORIGINAL"])

	def test_both_trip_and_proof_company_are_checked(self):
		self.add_proof()
		self.memory.execute("UPDATE \"tabProof of Delivery\" SET company='Company B'")
		self.list()
		self.assertEqual({call.args[0] for call in self.company.call_args_list}, {"Company A", "Company B"})

	def test_unauthorized_detail_never_loads_or_serializes_private_data(self):
		for name, kwargs in (
			("FOREIGN", {"driver": "OTHER"}),
			("DRAFT", {"pod_status": 0}),
			("CANCELLED", {"pod_status": 2}),
			("DRAFTTRIP", {"trip_status": 0}),
			("CANCELLEDTRIP", {"trip_status": 2}),
		):
			self.add_proof(name, current="OTHER", **kwargs)
		with patch.object(history.mobile, "_serialize_pod") as serialize:
			for name in (*self.proofs, "MISSING"):
				with self.subTest(name=name), self.assertRaises(frappe.PermissionError):
					self.detail(name)
			serialize.assert_not_called()
		self.load.assert_not_called()

	def test_summary_allowlist_and_detail_preserves_task_source_rows(self):
		proof = self.add_proof()
		row_fields = dict.fromkeys(
			(
				"name",
				"delivery_note_item",
				"item_code",
				"item_name",
				"ordered_qty",
				"delivered_qty",
				"rejected_qty",
				"uom",
				"rejection_reason",
				"rejection_reason_remarks",
				"batch_no",
			)
		)
		row_fields.update(name="ROW", source_row="SOURCE", source_bundle="BUNDLE", serial_no="SERIAL")
		proof.items.extend([document(**row_fields), document(**{**row_fields, "name": "ROW2"})])
		summary = self.list()["proofs"][0]
		self.assertEqual(set(summary), {*history.SUMMARY_FIELDS, "party_name"})
		self.assertEqual(summary["docstatus"], 1)
		self.assertEqual(summary["party_name"], "CUSTOMER")
		result = self.detail()["proof"]
		self.assertEqual(result["signature"], proof.signature)
		self.assertEqual(result["transport_trip_task"], "TASK")
		self.assertEqual(result["outcome"], "Completed")
		self.assertEqual([r["name"] for r in result["items"]], ["ROW", "ROW2"])
		self.assertEqual(result["items"][0]["source_row"], "SOURCE")
		self.assertEqual(result["items"][0]["source_bundle"], "BUNDLE")
		self.assertNotIn("payload_hash", result)

	def test_company_denial_precedes_private_load(self):
		self.add_proof()
		self.company.side_effect = frappe.PermissionError
		for call in (self.list, self.detail):
			with self.assertRaises(frappe.PermissionError):
				call()
		self.load.assert_not_called()

	def test_authentication_active_device_owner_unique_driver_and_devices(self):
		for user in (None, "Guest", "foreign@example.com"):
			with patch.object(frappe, "session", frappe._dict(user=user)):
				for call in (self.list, self.detail):
					with self.assertRaises((frappe.PermissionError, frappe.AuthenticationError)):
						call()
		for status in ("Pending", "Blocked", "Revoked"):
			self.memory.execute('UPDATE "tabTransport Mobile Device" SET status=?', (status,))
			with self.assertRaises(frappe.PermissionError):
				self.list()
		self.memory.execute("UPDATE \"tabTransport Mobile Device\" SET status='Active'")
		self.memory.execute(
			'INSERT INTO "tabTransport Mobile Device" VALUES '
			"('SECOND', 'driver@example.com', 'Active', 'SECOND', 'SECOND', 'SECOND')"
		)
		with self.assertRaises(frappe.PermissionError):
			self.list()
		self.memory.execute("DELETE FROM \"tabTransport Mobile Device\" WHERE name='SECOND'")
		self.memory.execute("INSERT INTO \"tabDriver\" VALUES ('SECOND', 'driver@example.com')")
		with self.assertRaises(frappe.PermissionError):
			self.list()
		self.memory.execute('DELETE FROM "tabDriver"')
		with self.assertRaises(frappe.PermissionError):
			self.detail()

	def test_installation_alias_and_identifier_resolution(self):
		self.assertEqual(history._require_history_driver("LATEST"), "DRIVER")
		self.assertEqual(history._require_history_driver("REINSTALLED", "PHONE"), "DRIVER")
		for installation in ("", "UNKNOWN"):
			with self.assertRaises(frappe.PermissionError):
				history._require_history_driver(installation)

	def test_read_only_including_device_heartbeat(self):
		proof = self.add_proof()
		with patch.object(history.mobile, "prepare_mobile_proof_of_delivery") as prepare:
			self.list()
			self.detail()
			prepare.assert_not_called()
		self.assertFalse(hasattr(proof, "save"))
		self.db.set_value.assert_not_called()
		self.db.commit.assert_not_called()
		self.assertEqual([call[0] for call in self.db.method_calls], ["sql"] * len(self.sql))

	def test_loaded_proof_is_rechecked_before_serialization(self):
		proof = self.add_proof()
		proof.docstatus = 2
		with patch.object(history.mobile, "_serialize_pod") as serialize:
			with self.assertRaises(frappe.PermissionError):
				self.detail()
			serialize.assert_not_called()

	def test_api_wrappers_forward_pagination_and_identity(self):
		from vuna_transport import api

		with patch.object(history, "get_mobile_driver_proofs", return_value={"proofs": []}) as listing:
			self.assertEqual(api.get_mobile_driver_proofs("INSTALL", "PHONE", 12, 24), {"proofs": []})
			listing.assert_called_once_with("INSTALL", "PHONE", 12, 24)
		with patch.object(history, "get_mobile_driver_proof", return_value={"proof": {}}) as detail:
			self.assertEqual(api.get_mobile_driver_proof("INSTALL", "POD", "PHONE"), {"proof": {}})
			detail.assert_called_once_with("INSTALL", "POD", "PHONE")
