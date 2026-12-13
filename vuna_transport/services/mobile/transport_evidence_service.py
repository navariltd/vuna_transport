"""Private, parent-scoped photo evidence shared by mobile and Desk.

Source is a client report, not an assertion of capture time or authenticity.
"""

import base64
import hashlib
import re
import secrets
import warnings
from io import BytesIO

import frappe
from frappe import _
from frappe.utils import get_datetime, now_datetime
from frappe.utils.file_manager import save_file
from PIL import Image, ImageOps

MAX_PHOTOS = 10
MAX_CAPTION_LENGTH = 140
MAX_PHOTO_BYTES = 1024 * 1024
MAX_PHOTO_PIXELS = 16_000_000
MAX_BASE64_LENGTH = 4 * ((MAX_PHOTO_BYTES + 2) // 3)
EVIDENCE_FIELDS = ("evidence_id", "image", "caption", "source", "uploaded_on", "content_hash")


def metadata(evidence_id, source=None, caption=None):
	if not isinstance(evidence_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", evidence_id):
		frappe.throw(_("A valid photo evidence ID is required."))
	source = source or "Unknown"
	caption = caption or ""
	if source not in ("Camera", "Gallery", "Unknown"):
		frappe.throw(_("Photo source must be Camera, Gallery or Unknown."))
	if not isinstance(caption, str) or len(caption) > MAX_CAPTION_LENGTH:
		frappe.throw(_("Photo captions cannot exceed 140 characters."))
	return {"evidence_id": evidence_id, "source": source, "caption": caption}


def sanitize_photo(content, *, max_bytes=MAX_PHOTO_BYTES):
	"""Check decoded size and actual format, then discard all ancillary metadata."""
	if not isinstance(content, bytes) or not content or len(content) > max_bytes:
		frappe.throw(_("Photos cannot exceed {0} MiB.").format(max_bytes // (1024 * 1024)))
	try:
		with warnings.catch_warnings():
			warnings.simplefilter("error", Image.DecompressionBombWarning)
			with Image.open(BytesIO(content)) as image:
				if image.format not in ("JPEG", "PNG") or image.width * image.height > MAX_PHOTO_PIXELS:
					raise ValueError
				image.verify()
			with Image.open(BytesIO(content)) as image:
				image_format = image.format
				image = ImageOps.exif_transpose(image)
				# A fresh image, rather than copied info, strips EXIF, comments and profiles.
				mode = "RGBA" if image_format == "PNG" and "A" in image.getbands() else "RGB"
				clean = Image.new(mode, image.size)
				clean.paste(image.convert(mode))
				buffer = BytesIO()
				clean.save(buffer, format=image_format)
				result = buffer.getvalue()
				if len(result) > max_bytes:
					raise ValueError
	except ValueError, OSError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning:
		frappe.throw(
			_("Provide a valid JPEG or PNG no larger than {0} MiB and 16 megapixels.").format(
				max_bytes // (1024 * 1024)
			)
		)
	return result, ".png" if image_format == "PNG" else ".jpg"


def decode_photo(content, content_encoding="base64", *, max_bytes=MAX_PHOTO_BYTES):
	# Internal compatibility override only; never expose max_bytes as an API argument.
	max_base64_length = 4 * ((max_bytes + 2) // 3)
	if content_encoding != "base64" or not isinstance(content, str) or len(content) > max_base64_length:
		frappe.throw(
			_("Photos must be base64 encoded and no larger than {0} MiB.").format(max_bytes // (1024 * 1024))
		)
	try:
		raw = base64.b64decode(content, validate=True)
	except ValueError, TypeError:
		frappe.throw(_("Invalid base64 photo content."))
	clean, extension = sanitize_photo(raw, max_bytes=max_bytes)
	return clean, extension, hashlib.sha256(raw).hexdigest()


def serialize_evidence(doc):
	return [
		{field: _field_value(row, field) for field in ("name", *EVIDENCE_FIELDS)}
		for row in doc.get("evidence") or []
	]


def _field_value(row, field):
	value = row.get(field)
	return str(get_datetime(value)) if field == "uploaded_on" and value else value


def apply_legacy_attachments(doc, payload):
	"""Preserve old references, but never link a newly supplied foreign attachment."""
	for field in ("signature", "delivery_photo"):
		if field not in payload:
			continue
		value = payload[field]
		if value and value != doc.get(field):
			owned = (
				isinstance(value, str)
				and value.startswith("/private/files/")
				and frappe.db.exists(
					"File",
					{
						"file_url": value,
						"is_private": 1,
						"attached_to_doctype": doc.doctype,
						"attached_to_name": doc.name,
					},
				)
			)
			if not owned:
				frappe.throw(_("Attachments must be private files owned by this Proof of Delivery."))
		setattr(doc, field, value)


def prepare_attachments(payload):
	attachments = payload.get("attachments", [])
	if not isinstance(attachments, list) or len(attachments) > MAX_PHOTOS:
		frappe.throw(_("Provide at most 10 photo attachments."))
	if payload.get("attachment") is not None and attachments:
		frappe.throw(_("Use attachments or the legacy attachment, not both."))
	prepared, seen = [], set()
	for attachment in attachments:
		if not isinstance(attachment, dict):
			frappe.throw(_("Each attachment must be an object."))
		row = metadata(attachment.get("evidence_id"), attachment.get("source"), attachment.get("caption"))
		if row["evidence_id"] in seen:
			frappe.throw(_("Photo evidence IDs must be unique."))
		seen.add(row["evidence_id"])
		clean, extension, digest = decode_photo(attachment.get("content"), attachment.get("content_encoding"))
		prepared.append((row, clean, extension, digest))
	return prepared


def append_photo(doc, row, clean, extension, digest):
	file = save_file(
		secrets.token_hex(24) + extension, clean, doc.doctype, doc.name, is_private=1, df="evidence"
	)
	doc.flags.setdefault("evidence_upload_hashes", {})[row["evidence_id"]] = digest
	return doc.append(
		"evidence", {**row, "image": file.file_url, "content_hash": digest, "uploaded_on": now_datetime()}
	)


def upload_evidence(doc, content, content_encoding, evidence_id, evidence_source=None, evidence_caption=None):
	row = metadata(evidence_id, evidence_source, evidence_caption)
	clean, extension, digest = decode_photo(content, content_encoding)
	# Serialize simultaneous retries and the total-photo cap on the parent row.
	frappe.db.get_value(doc.doctype, doc.name, "name", for_update=True)
	doc.reload()
	if doc.docstatus != 0:
		frappe.throw(_("Photos can only be added to a draft document."))
	for existing in doc.get("evidence") or []:
		if existing.evidence_id == evidence_id:
			if (existing.content_hash, existing.source, existing.caption or "") != (
				digest,
				row["source"],
				row["caption"],
			):
				frappe.throw(
					_("This photo evidence ID has already been used with different content or metadata.")
				)
			return {
				"file_url": existing.image,
				"evidence": {key: existing.get(key) for key in EVIDENCE_FIELDS},
			}
	if len(doc.get("evidence") or []) >= MAX_PHOTOS:
		frappe.throw(_("A document can contain at most 10 evidence photos."))
	added = append_photo(doc, row, clean, extension, digest)
	doc.save(ignore_permissions=True)
	return {"file_url": added.image, "evidence": {key: added.get(key) for key in EVIDENCE_FIELDS}}


def apply_evidence(doc, rows):
	"""Mobile submits may select uploaded rows, never manufacture server metadata."""
	if not isinstance(rows, list) or len(rows) > MAX_PHOTOS:
		frappe.throw(_("Provide at most 10 evidence photos."))
	existing = {row.evidence_id: row for row in doc.get("evidence") or []}
	selected, seen = [], set()
	for row in rows:
		if not isinstance(row, dict):
			frappe.throw(_("Each evidence row must be an object."))
		values = metadata(row.get("evidence_id"), row.get("source"), row.get("caption"))
		old = existing.get(values["evidence_id"])
		if not old or values["evidence_id"] in seen or row.get("image") != old.image:
			frappe.throw(_("Evidence must reference this document's uploaded photos."))
		if values["source"] != old.source:
			frappe.throw(_("Uploaded evidence source cannot be changed."))
		seen.add(values["evidence_id"])
		selected.append({field: old.get(field) for field in ("name", *EVIDENCE_FIELDS)})
		selected[-1]["caption"] = values["caption"]
	doc.set("evidence", selected)
	# Normal parent save validates ownership with its before-save snapshot.
	# Running that lifecycle early would mistake loaded rows for new Desk uploads.


def validate_evidence(doc):
	rows = doc.get("evidence") or []
	if len(rows) > MAX_PHOTOS:
		frappe.throw(_("A document can contain at most 10 evidence photos."))
	previous = doc.get_doc_before_save()
	if previous and previous.docstatus != 0 and serialize_evidence(previous) != serialize_evidence(doc):
		frappe.throw(_("Evidence cannot be changed after submission."))
	old_rows = {row.evidence_id: row for row in previous.get("evidence") or []} if previous else {}
	seen, prepared = set(), []
	for row in rows:
		values = metadata(row.evidence_id or secrets.token_hex(16), row.source, row.caption)
		if values["evidence_id"] in seen:
			frappe.throw(_("Photo evidence IDs must be unique."))
		seen.add(values["evidence_id"])
		file_name = (
			frappe.db.get_value(
				"File",
				{
					"file_url": row.image,
					"is_private": 1,
					"attached_to_doctype": doc.doctype,
					"attached_to_name": doc.name,
				},
				"name",
			)
			if row.image and row.image.startswith("/private/files/")
			else None
		)
		if not file_name:
			frappe.throw(_("Evidence must be a private photo attached to this document."))
		file = frappe.get_doc("File", file_name)
		raw = file.get_content()
		clean, extension = sanitize_photo(raw)
		old = old_rows.get(values["evidence_id"])
		if old:
			if any(
				(_field_value(row, field) or "") != (_field_value(old, field) or "")
				for field in EVIDENCE_FIELDS
				if field != "caption"
			):
				frappe.throw(_("Uploaded evidence metadata cannot be changed; add a new photo instead."))
		else:
			prepared.append((row, values, file, clean, extension, raw))
	# All rows have passed before any sanitizing writes (Desk uploads included).
	for row, values, file, clean, extension, raw in prepared:
		row.update(values)
		row.uploaded_on = file.creation
		# Mobile uploads already carry the original-content digest for exact retries.
		trusted_digest = (doc.flags.get("evidence_upload_hashes") or {}).get(row.evidence_id)
		row.content_hash = trusted_digest or hashlib.sha256(raw).hexdigest()
		if not trusted_digest:
			file = save_file(
				secrets.token_hex(24) + extension, clean, doc.doctype, doc.name, is_private=1, df="evidence"
			)
			row.image = file.file_url
