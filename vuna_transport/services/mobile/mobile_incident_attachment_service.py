"""Small private incident photos, checked independently of caller MIME claims."""

import base64
import binascii
import re
import warnings
from io import BytesIO

import frappe
from frappe import _
from PIL import Image, UnidentifiedImageError

MAX_PHOTO_BYTES = 1024 * 1024
MAX_PHOTO_PIXELS = 16_000_000
MAX_BASE64_LENGTH = 4 * ((MAX_PHOTO_BYTES + 2) // 3)


def decode_incident_attachment(payload):
	attachment = payload.get("attachment")
	if attachment is None:
		return None
	if not isinstance(attachment, dict) or attachment.get("content_encoding") != "base64":
		frappe.throw(_("Incident attachment must be a base64-encoded JPEG or PNG image."))
	filename, content = attachment.get("filename"), attachment.get("content")
	if (
		not isinstance(filename, str)
		or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}\.(jpg|png)", filename, flags=re.IGNORECASE)
		or not isinstance(content, str)
		or not content
		or len(content) > MAX_BASE64_LENGTH
	):
		frappe.throw(_("Use a safe .jpg or .png filename and an image no larger than 1 MiB."))
	try:
		decoded = base64.b64decode(content, validate=True)
		if not decoded or len(decoded) > MAX_PHOTO_BYTES:
			raise ValueError
		with warnings.catch_warnings():
			warnings.simplefilter("error", Image.DecompressionBombWarning)
			with Image.open(BytesIO(decoded)) as photo:
				expected = "PNG" if filename.lower().endswith(".png") else "JPEG"
				if photo.format != expected or photo.width * photo.height > MAX_PHOTO_PIXELS:
					raise ValueError
				photo.verify()
	except (
		ValueError,
		binascii.Error,
		OSError,
		UnidentifiedImageError,
		Image.DecompressionBombError,
		Image.DecompressionBombWarning,
	):
		frappe.throw(_("Provide a valid JPEG or PNG image no larger than 1 MiB and 16 megapixels."))
	from vuna_transport.services.mobile.transport_evidence_service import sanitize_photo

	clean, _extension = sanitize_photo(decoded)
	return filename, clean
