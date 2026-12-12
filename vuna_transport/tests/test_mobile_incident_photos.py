"""Private incident evidence rejects unsafe encodings, content and filenames."""

import base64
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe
from PIL import Image

from vuna_transport.services.mobile import mobile_incident_attachment_service as photos
from vuna_transport.services.mobile import mobile_trip_execution_service as incidents


def image_bytes(image_format="PNG"):
	buffer = BytesIO()
	Image.new("RGB", (2, 2)).save(buffer, format=image_format)
	return buffer.getvalue()


class TestIncidentPhotos(TestCase):
	def setUp(self):
		self.attachment = {
			"filename": "incident.png",
			"content_encoding": "base64",
			"content": base64.b64encode(image_bytes()).decode(),
		}

	def test_small_jpeg_and_png_decode_with_verified_content(self):
		for filename, format_name in (("incident.png", "PNG"), ("incident.jpg", "JPEG")):
			content = image_bytes(format_name)
			result = photos.decode_incident_attachment(
				{
					"attachment": {
						**self.attachment,
						"filename": filename,
						"content": base64.b64encode(content).decode(),
					}
				}
			)
			self.assertEqual(result[0], filename)
			with Image.open(BytesIO(result[1])) as clean:
				self.assertEqual(clean.format, format_name)
				self.assertFalse(clean.getexif())
		self.assertIsNone(photos.decode_incident_attachment({}))

	def test_unsafe_names_malformed_data_and_mime_mismatch_are_rejected(self):
		for changes in (
			{"filename": "../private.png"},
			{"filename": "image.svg"},
			{"filename": "photo.jpg"},
			{"filename": "image.png\n"},
			{"content": "not base64!"},
			{"content": base64.b64encode(b"<script>alert(1)</script>").decode()},
			{"content_encoding": "utf8"},
			{"content": "A" * (photos.MAX_BASE64_LENGTH + 1)},
			{"content": base64.b64encode(b"A" * (photos.MAX_PHOTO_BYTES + 1)).decode()},
		):
			with self.subTest(changes=list(changes)), self.assertRaises(frappe.ValidationError):
				photos.decode_incident_attachment({"attachment": {**self.attachment, **changes}})
		for value in ([], "not an object"):
			with self.assertRaises(frappe.ValidationError):
				photos.decode_incident_attachment({"attachment": value})

	def test_incident_saves_private_file_only_after_validated_insert(self):
		incident = frappe._dict(name="INCIDENT", insert=Mock(), add_comment=Mock())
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
			patch(
				"frappe.utils.file_manager.save_file",
				return_value=frappe._dict(file_url="/private/files/incident.png"),
			) as save,
		):
			payload = {
				"request_id": "a" * 32,
				"incident_type": "Accident",
				"description": "Incident",
				"attachment": self.attachment,
			}
			response = incidents.report_mobile_trip_incident.__wrapped__("I", "TRIP", payload)
			incident.insert.assert_called_once_with(ignore_permissions=True)
			save.assert_called_once()
			args, kwargs = save.call_args
			self.assertRegex(args[0], r"^[a-f0-9]{48}\.png$")
			self.assertEqual(args[1:], (image_bytes(), "Vehicle Incident", "INCIDENT"))
			self.assertEqual(kwargs, {"is_private": 1})
			self.assertEqual(response["photo_file_url"], "/private/files/incident.png")
			incident.insert.reset_mock()
			save.reset_mock()
			payload["attachment"]["filename"] = "bad.svg"
			with self.assertRaises(frappe.ValidationError):
				incidents.report_mobile_trip_incident.__wrapped__("I", "TRIP", payload)
			incident.insert.assert_not_called()
			save.assert_not_called()
