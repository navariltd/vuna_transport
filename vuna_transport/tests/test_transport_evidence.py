"""Bounded image ingestion, exact retries and parent-scoped private references."""

import base64
import hashlib
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe
from PIL import Image, PngImagePlugin

from vuna_transport.services.mobile import mobile_trip_execution_service as incidents
from vuna_transport.services.mobile import transport_evidence_service as service


def photo(color="red", image_format="PNG", metadata=False):
	buffer = BytesIO()
	info = PngImagePlugin.PngInfo()
	info.add_text("private", "secret")
	Image.new("RGB", (2, 2), color).save(buffer, format=image_format, pnginfo=info if metadata else None)
	return buffer.getvalue()


class EvidenceDocument(frappe._dict):
	def __init__(self, **kwargs):
		super().__init__(
			doctype="Proof of Delivery", name="POD", docstatus=0, evidence=[], flags=frappe._dict()
		)
		self.update(kwargs)
		self.reload = Mock()
		self.save = Mock()
		self.get_doc_before_save = Mock(return_value=None)

	def append(self, field, value):
		row = frappe._dict(value)
		self[field].append(row)
		return row

	def set(self, field, value):
		self[field] = [frappe._dict(row) for row in value]


class TestTransportEvidence(TestCase):
	def setUp(self):
		self.doc = EvidenceDocument()
		self.db = self.enterContext(patch.object(service.frappe, "db", new=Mock()))
		self.save = self.enterContext(
			patch.object(
				service, "save_file", return_value=frappe._dict(file_url="/private/files/random.png")
			)
		)

	def upload(self, content=None, **kwargs):
		return service.upload_evidence(
			self.doc, base64.b64encode(content or photo()).decode(), "base64", "stable-id", **kwargs
		)

	def test_safe_upload_private_random_filename_and_server_metadata(self):
		result = self.upload(photo(metadata=True), evidence_source="Camera", evidence_caption="Door")
		self.assertEqual(result["evidence"]["evidence_id"], "stable-id")
		self.assertEqual(result["evidence"]["source"], "Camera")
		self.assertTrue(result["evidence"]["uploaded_on"])
		args, kwargs = self.save.call_args
		self.assertRegex(args[0], r"^[a-f0-9]{48}\.png$")
		self.assertEqual(args[2:], ("Proof of Delivery", "POD"))
		self.assertEqual(kwargs, {"is_private": 1, "df": "evidence"})
		with Image.open(BytesIO(args[1])) as image:
			self.assertFalse(image.info)

	def test_exact_retry_reuses_row_file_and_rejects_changed_bytes_source_or_caption(self):
		first = self.upload()
		self.assertEqual(self.upload()["file_url"], first["file_url"])
		self.save.assert_called_once()
		for content, kwargs in (
			(photo("blue"), {}),
			(photo(), {"evidence_source": "Gallery"}),
			(photo(), {"evidence_caption": "Changed"}),
		):
			with self.assertRaises(frappe.ValidationError):
				self.upload(content, **kwargs)
		self.assertEqual(len(self.doc.evidence), 1)

	def test_invalid_content_type_encoding_size_and_pixels_do_not_write(self):
		for content, encoding in (
			("!!!", "base64"),
			("<svg/>", "text"),
			(base64.b64encode(b"GIF89a").decode(), "base64"),
			("A" * (service.MAX_BASE64_LENGTH + 1), "base64"),
		):
			with self.assertRaises(frappe.ValidationError):
				service.decode_photo(content, encoding)
		with patch.object(service, "MAX_PHOTO_PIXELS", 3), self.assertRaises(frappe.ValidationError):
			service.sanitize_photo(photo())
		with self.assertRaises(frappe.ValidationError):
			service.sanitize_photo(b"x" * (service.MAX_PHOTO_BYTES + 1))
		self.save.assert_not_called()

	def test_cap_and_submitted_document_prevent_upload(self):
		self.doc.evidence = [frappe._dict(evidence_id=str(i)) for i in range(10)]
		with self.assertRaises(frappe.ValidationError):
			self.upload()
		self.doc.evidence, self.doc.docstatus = [], 1
		with self.assertRaises(frappe.ValidationError):
			self.upload()
		self.save.assert_not_called()

	def test_submit_rejects_foreign_rows_changed_metadata_and_duplicates(self):
		self.upload()
		row = dict(self.doc.evidence[0])
		for rows in (
			[{**row, "image": "/private/files/another.png"}],
			[{**row, "source": "Camera"}],
			[row, row],
			[{**row, "evidence_id": "other-parent"}],
		):
			with self.assertRaises(frappe.ValidationError):
				service.apply_evidence(self.doc, rows)

	def test_parent_ownership_and_private_url_enforced_even_on_desk(self):
		self.upload()
		self.db.get_value.return_value = None
		with self.assertRaises(frappe.ValidationError):
			service.validate_evidence(self.doc)
		filters = self.db.get_value.call_args.args[1]
		self.assertEqual(filters["attached_to_name"], "POD")
		self.assertEqual(filters["attached_to_doctype"], "Proof of Delivery")
		self.assertEqual(filters["is_private"], 1)
		self.doc.evidence[0].image = "/files/public.png"
		with self.assertRaises(frappe.ValidationError):
			service.validate_evidence(self.doc)

	def test_desk_sanitizes_owned_upload_and_ignores_forged_hash_and_timestamp(self):
		self.doc.append(
			"evidence",
			{"image": "/private/files/upload.png", "content_hash": "forged", "uploaded_on": "1900-01-01"},
		)
		self.db.get_value.return_value = "FILE"
		raw = photo(metadata=True)
		file = frappe._dict(creation="2026-12-12 12:00:00", get_content=lambda: raw)
		with patch.object(service.frappe, "get_doc", return_value=file):
			service.validate_evidence(self.doc)
		row = self.doc.evidence[0]
		self.assertEqual(row.content_hash, hashlib.sha256(raw).hexdigest())
		self.assertEqual(row.uploaded_on, file.creation)
		self.assertEqual(row.source, "Unknown")
		self.save.assert_called_once()

	def test_submitted_evidence_frozen_including_removal(self):
		previous = EvidenceDocument(docstatus=1, evidence=[frappe._dict(evidence_id="old")])
		self.doc.get_doc_before_save.return_value = previous
		with self.assertRaises(frappe.ValidationError):
			service.validate_evidence(self.doc)

	def test_caption_limit_and_draft_caption_edits_with_retry_conflicts(self):
		self.upload(evidence_caption="Original")
		previous = EvidenceDocument(evidence=[frappe._dict(self.doc.evidence[0])])
		self.doc.get_doc_before_save.return_value = previous
		self.doc.evidence[0].caption = "Edited"
		self.db.get_value.return_value = "FILE"
		file = frappe._dict(get_content=photo)
		with patch.object(service.frappe, "get_doc", return_value=file):
			service.validate_evidence(self.doc)
		self.assertEqual(self.doc.evidence[0].caption, "Edited")
		with self.assertRaises(frappe.ValidationError):
			self.upload(evidence_caption="Original")
		for caption in ("x" * 141, 42):
			with self.assertRaises(frappe.ValidationError):
				service.metadata("id", caption=caption)
		self.assertEqual(len(service.metadata("id", caption="x" * 140)["caption"]), 140)
		previous.docstatus = 1
		with self.assertRaises(frappe.ValidationError):
			service.validate_evidence(self.doc)

	def test_incident_array_validated_before_any_writes(self):
		attachment = {
			"evidence_id": "one",
			"source": "Gallery",
			"caption": "",
			"content": base64.b64encode(photo()).decode(),
			"content_encoding": "base64",
		}
		self.assertEqual(
			len(
				service.prepare_attachments(
					{"attachments": [attachment, {**attachment, "evidence_id": "two"}]}
				)
			),
			2,
		)
		for payload in (
			{"attachments": [attachment] * 11},
			{"attachments": [attachment, attachment]},
			{"attachments": [attachment, {**attachment, "content": "bad"}]},
			{"attachments": [attachment], "attachment": attachment},
		):
			with self.assertRaises(frappe.ValidationError):
				service.prepare_attachments(payload)
		self.save.assert_not_called()

	def test_incident_multiphoto_persists_rows_and_returns_stable_ids(self):
		incident = EvidenceDocument(
			doctype="Vehicle Incident", name="INCIDENT", insert=Mock(), add_comment=Mock()
		)
		attachment = {
			"evidence_id": "one",
			"source": "Camera",
			"caption": "Damage",
			"filename": "client.png",
			"content": base64.b64encode(photo()).decode(),
			"content_encoding": "base64",
		}
		payload = {
			"request_id": "a" * 32,
			"incident_type": "Accident",
			"description": "Incident",
			"attachments": [attachment, {**attachment, "evidence_id": "two"}],
		}
		with (
			patch.object(
				incidents,
				"_lock_assigned_trip",
				return_value=(
					frappe._dict(name="DRIVER", full_name="Driver"),
					frappe._dict(name="TRIP", company="Company", vehicle="Vehicle"),
				),
			),
			patch.object(incidents, "_require_started_trip"),
			patch.object(incidents, "get_delivery_trip_load_names", return_value=[]),
			patch.object(incidents.frappe, "get_doc", return_value=incident),
		):
			result = incidents.report_mobile_trip_incident.__wrapped__("INSTALL", "TRIP", payload)
			self.assertEqual([row["evidence_id"] for row in result["evidence"]], ["one", "two"])
			self.assertEqual(self.save.call_count, 2)
			incident.insert.assert_called_once_with(ignore_permissions=True)
			incident.save.assert_called_once_with(ignore_permissions=True)
			incident.insert.reset_mock()
			self.save.reset_mock()
			payload["attachments"][1]["content"] = "invalid!"
			with self.assertRaises(frappe.ValidationError):
				incidents.report_mobile_trip_incident.__wrapped__("INSTALL", "TRIP", payload)
			incident.insert.assert_not_called()
			self.save.assert_not_called()

	def test_valid_submit_preserves_server_fields_and_serializer_child_identity(self):
		self.upload(evidence_source="Gallery", evidence_caption="Door")
		self.doc.evidence[0].name = "CHILD"
		row = self.doc.evidence[0]
		service.apply_evidence(
			self.doc, [{key: row.get(key) for key in ("evidence_id", "image", "source", "caption")}]
		)
		self.assertTrue(self.doc.evidence[0].content_hash)
		self.assertTrue(self.doc.evidence[0].uploaded_on)
		self.assertIn("name", service.serialize_evidence(self.doc)[0])
		self.assertEqual(service.serialize_evidence(self.doc)[0]["name"], "CHILD")
