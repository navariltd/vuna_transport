"""Task POD evidence shares customer POD authorization and private attachments."""

import base64
from io import BytesIO
from random import Random
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from PIL import Image

from vuna_transport.api import prepare_mobile_transport_proof
from vuna_transport.services.mobile import mobile_device_service as mobile


class TestTransportEvidenceDraft(TestCase):
	def setUp(self):
		self.proof = MagicMock()
		self.proof.name, self.proof.docstatus = "POD", 0
		self.proof.items, self.proof.return_request = [], None
		self.proof.is_new.return_value = True
		self.prepare = self.enterContext(
			patch(
				"vuna_transport.services.execution.transfer_proof_service.prepare_proof",
				return_value=self.proof,
			)
		)
		self.enterContext(
			patch(
				"vuna_transport.services.execution.transfer_execution_service._lock_task",
				return_value=frappe._dict(name="TASK", delivery_trip="TRIP", task_type="Transfer Receipt"),
			)
		)
		self.enterContext(
			patch.object(mobile, "_require_mobile_driver", return_value=frappe._dict(name="DRIVER"))
		)
		self.assigned = self.enterContext(patch.object(mobile, "_get_assigned_trip"))
		self.enterContext(patch.object(mobile, "_get_rejection_reasons", return_value=["Damage"]))

	def test_browsing_does_not_create_proof(self):
		result = prepare_mobile_transport_proof("DEVICE", "TASK")
		self.assertIsNone(result["name"])
		self.proof.insert.assert_not_called()
		self.proof.submit.assert_not_called()
		self.assertEqual(result["rejection_reasons"], ["Damage"])

	def test_evidence_upload_can_persist_only_a_draft(self):
		self.proof.is_new.side_effect = [True, False]
		result = prepare_mobile_transport_proof("DEVICE", "TASK", save_draft=True)
		self.assertEqual(result["name"], "POD")
		self.proof.insert.assert_called_once_with(ignore_permissions=True)
		self.proof.submit.assert_not_called()

	def test_existing_draft_or_submitted_proof_is_not_recreated(self):
		for docstatus in (0, 1):
			self.proof.docstatus = docstatus
			self.proof.is_new.return_value = False
			result = prepare_mobile_transport_proof("DEVICE", "TASK", save_draft=True)
			self.assertEqual(result["docstatus"], docstatus)
		self.proof.insert.assert_not_called()

	def test_unassigned_driver_cannot_create_evidence_draft(self):
		self.assigned.side_effect = PermissionError
		with self.assertRaises(PermissionError):
			prepare_mobile_transport_proof("DEVICE", "TASK", save_draft=True)
		self.prepare.assert_not_called()


class TestSharedPrivatePODUpload(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(mobile, "frappe"))
		self.framework.throw.side_effect = ValueError
		self.framework.db.get_value.return_value = None
		self.proof = MagicMock(delivery_trip="TRIP", delivery_stop="STOP", docstatus=0)
		self.proof.name = "POD"
		self.framework.get_doc.return_value = self.proof
		self.enterContext(patch.object(mobile, "_", side_effect=lambda value: value))
		self.enterContext(
			patch.object(mobile, "_require_mobile_driver", return_value=frappe._dict(name="DRIVER"))
		)
		self.enterContext(patch.object(mobile, "_get_assigned_trip", return_value=frappe._dict(name="TRIP")))
		self.enterContext(patch.object(mobile, "_get_trip_stop"))
		self.save_file = self.enterContext(
			patch.object(mobile, "save_file", return_value=frappe._dict(file_url="/private/files/proof.svg"))
		)

	def upload(self):
		return mobile.upload_mobile_pod_attachment(
			"DEVICE", "TRIP", "STOP", "POD", "signature", "<svg/>", "proof.svg", content_encoding="text"
		)

	def test_task_proof_uses_same_private_field_attachment_as_customer_pod(self):
		self.assertEqual(self.upload()["file_url"], "/private/files/proof.svg")
		self.save_file.assert_called_once_with(
			"proof.svg", b"<svg/>", "Proof of Delivery", "POD", is_private=1, df="signature"
		)
		self.proof.db_set.assert_called_once_with(
			"signature", "/private/files/proof.svg", update_modified=False
		)

	def test_wrong_stop_and_submitted_proof_cannot_receive_attachments(self):
		for field, value in (("delivery_stop", "OTHER"), ("delivery_trip", "OTHER"), ("docstatus", 1)):
			with patch.object(self.proof, field, value), self.assertRaises(ValueError):
				self.upload()
		self.save_file.assert_not_called()

	def test_identical_upload_retry_reuses_existing_private_file(self):
		self.framework.db.get_value.return_value = frappe._dict(
			name="FILE", file_url="/private/files/existing.svg"
		)
		self.assertEqual(self.upload()["file_url"], "/private/files/existing.svg")
		self.save_file.assert_not_called()

	def test_legacy_delivery_photo_is_still_private_and_now_sanitized(self):
		buffer = BytesIO()
		Image.new("RGB", (2, 2)).save(buffer, format="PNG")
		mobile.upload_mobile_pod_attachment(
			"DEVICE",
			"TRIP",
			"STOP",
			"POD",
			"delivery_photo",
			base64.b64encode(buffer.getvalue()).decode(),
			"old-name.png",
		)
		args, kwargs = self.save_file.call_args
		self.assertRegex(args[0], r"^[a-f0-9]{48}\.png$")
		self.assertEqual(kwargs, {"is_private": 1, "df": "delivery_photo"})

	def test_legacy_queued_photo_over_one_mib_allowed_but_new_evidence_rejected(self):
		buffer = BytesIO()
		Image.frombytes("RGB", (768, 768), Random(0).randbytes(768 * 768 * 3)).save(buffer, format="PNG")
		raw = buffer.getvalue()
		self.assertGreater(len(raw), 1024 * 1024)
		self.assertLess(len(raw), 8 * 1024 * 1024)
		encoded = base64.b64encode(raw).decode()
		mobile.upload_mobile_pod_attachment(
			"DEVICE",
			"TRIP",
			"STOP",
			"POD",
			"delivery_photo",
			encoded,
			"queued.png",
		)
		self.save_file.assert_called_once()
		with Image.open(BytesIO(self.save_file.call_args.args[1])) as image:
			self.assertEqual(image.format, "PNG")
			self.assertEqual(image.size, (768, 768))
		self.save_file.reset_mock()
		with self.assertRaises(frappe.ValidationError):
			mobile.upload_mobile_pod_attachment(
				"DEVICE",
				"TRIP",
				"STOP",
				"POD",
				"evidence",
				encoded,
				"queued.png",
				evidence_id="new-photo",
			)
		self.save_file.assert_not_called()
		from vuna_transport.services.mobile.mobile_incident_attachment_service import (
			decode_incident_attachment,
		)

		with self.assertRaises(frappe.ValidationError):
			decode_incident_attachment(
				{"attachment": {"filename": "incident.png", "content_encoding": "base64", "content": encoded}}
			)

	def test_new_evidence_options_are_forwarded_only_after_parent_authorization(self):
		with patch("vuna_transport.services.mobile.transport_evidence_service.upload_evidence") as upload:
			mobile.upload_mobile_pod_attachment(
				"DEVICE",
				"TRIP",
				"STOP",
				"POD",
				"evidence",
				"data",
				"ignored.png",
				evidence_id="id",
				evidence_source="Camera",
				evidence_caption="Door",
			)
			upload.assert_called_once_with(self.proof, "data", "base64", "id", "Camera", "Door")
			upload.reset_mock()
			self.proof.delivery_trip = "FOREIGN"
			with self.assertRaises(ValueError):
				mobile.upload_mobile_pod_attachment(
					"DEVICE", "TRIP", "STOP", "POD", "evidence", "data", "ignored.png"
				)
			upload.assert_not_called()

	def test_prepare_returns_posted_pod_without_repair_arrival_or_new_stock(self):
		self.proof.docstatus = 1
		self.framework.db.get_value.return_value = "POD"
		with (
			patch.object(mobile, "_serialize_pod", return_value={"name": "POD", "docstatus": 1}),
			patch.object(mobile, "_record_mobile_stop_arrival") as arrival,
			patch.object(mobile, "create_proof_of_delivery") as create,
		):
			self.assertEqual(
				mobile.prepare_mobile_proof_of_delivery("DEVICE", "TRIP", "STOP"),
				{"name": "POD", "docstatus": 1},
			)
			arrival.assert_not_called()
			create.assert_not_called()
