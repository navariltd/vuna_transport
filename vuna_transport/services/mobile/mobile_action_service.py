"""Transactional receipts for mobile actions; never an alternative to authentication.

The User row serializes first posts with retries and device replacement. Business
writes and the receipt share the caller's transaction: no commits, cache or TTL.
"""

import hashlib
import inspect
import json
import re
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import get_system_timezone, now_datetime

from vuna_transport.services.mobile.mobile_device_service import (
	_find_device,
	_require_mobile_driver,
)

RECEIPT_DOCTYPE = "Transport Mobile Action Receipt"
REQUEST_ID_PATTERN = re.compile(r"[a-f0-9-]{16,64}", re.IGNORECASE)
MAX_CAPTURE_AGE_DAYS = 7
MAX_FUTURE_SECONDS = 300
_CURRENT_RECEIPT_KEY = ContextVar("transport_mobile_action_receipt_key", default=None)


def mobile_action_request_key(request_id):
	"""Use the scoped digest in legacy globally-unique document nonce fields."""
	return _CURRENT_RECEIPT_KEY.get() or request_id


def validate_occurred_at(value):
	"""Validate original device time before converting it to the site's timezone."""
	if value is None:
		return
	try:
		if not isinstance(value, str) or "T" not in value:
			raise ValueError
		captured = datetime.fromisoformat(value.replace("Z", "+00:00"))
		if captured.tzinfo is None or captured.utcoffset() is None:
			raise ValueError
		age = datetime.now(UTC) - captured.astimezone(UTC)
		if not -timedelta(seconds=MAX_FUTURE_SECONDS) <= age <= timedelta(days=MAX_CAPTURE_AGE_DAYS):
			raise ValueError
	except ValueError, TypeError, OverflowError:
		frappe.throw(
			_("Capture time must be timezone-aware ISO 8601, within 7 days past or 5 minutes future.")
		)


def action_datetime(value):
	if value is None:
		return now_datetime()
	validate_occurred_at(value)
	return (
		datetime.fromisoformat(value.replace("Z", "+00:00"))
		.astimezone(ZoneInfo(get_system_timezone()))
		.replace(tzinfo=None)
	)


def durable_mobile_action(action):
	"""Keep the legacy signature/response; opt in with a stable request_id.

	Payload actions already require an ID. Top-level request_id is an alias, not
	a second identity. An ID cannot be reused for another action, trip or payload.
	Only authenticated matching driver/device owners may read a saved response,
	even when the trip has since completed, been cancelled or been reassigned.
	"""

	def decorate(function):
		signature = inspect.signature(function)

		@wraps(function)
		def execute(*args, **kwargs):
			bound = signature.bind(*args, **kwargs)
			bound.apply_defaults()
			values = bound.arguments
			payload = values.get("payload")
			if "payload" in values:
				payload = frappe.parse_json(payload) if isinstance(payload, str) else payload
				if not isinstance(payload, dict):
					frappe.throw(_("Mobile action payload must be an object."))
				payload = dict(payload)
				# Ten base64 photos of 1 MiB each, plus bounded incident metadata.
				payload_limit = 14 * 1024 * 1024 if action == "report_incident" else 250_000
				if len(frappe.as_json(payload).encode()) > payload_limit:
					frappe.throw(_("Mobile action payload is too large."))
				values["payload"] = payload
			request_id = values.get("request_id")
			payload_id = payload.get("request_id") if payload is not None else None
			if request_id is not None and payload_id is not None and request_id != payload_id:
				frappe.throw(_("Top-level and payload request IDs must match."))
			request_id = request_id if request_id is not None else payload_id
			if request_id is None and payload is None:
				validate_occurred_at(values.get("occurred_at"))
				return function(*bound.args, **bound.kwargs)
			if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(request_id):
				frappe.throw(_("A valid mobile request ID is required."))
			if payload is not None:
				payload["request_id"] = request_id

			# Scope to the registered device, not a caller-controlled hardware ID.
			if frappe.session.user == "Guest":
				frappe.throw(_("You must be logged in."), frappe.AuthenticationError)
			user = frappe.qb.DocType("User")
			frappe.qb.from_(user).select(user.name).where(user.name == frappe.session.user).for_update().run()
			driver = _require_mobile_driver(values["installation_id"], values["device_identifier"])
			device = _find_device(values["installation_id"], values["device_identifier"])
			if not device or device.user != frappe.session.user or device.status != "Active":
				frappe.throw(_("This device is not active for the logged-in user."), frappe.PermissionError)
			key = _digest([frappe.session.user, device.name, request_id])
			data = {
				key: value
				for key, value in values.items()
				if key not in {"installation_id", "device_identifier", "request_id"}
			}
			fingerprint = _digest([action, data])
			# A locking read sees the winner's receipt even under REPEATABLE READ.
			receipt_table = frappe.qb.DocType(RECEIPT_DOCTYPE)
			receipts = (
				frappe.qb.from_(receipt_table)
				.select(
					receipt_table.owner,
					receipt_table.device,
					receipt_table.driver,
					receipt_table.fingerprint,
					receipt_table.response,
				)
				.where(receipt_table.name == key)
				.for_update()
				.run(as_dict=True)
			)
			if receipts:
				receipt = receipts[0]
				if (receipt.owner, receipt.device, receipt.driver) != (
					frappe.session.user,
					device.name,
					driver.name,
				):
					frappe.throw(
						_("This action receipt belongs to another driver or device."), frappe.PermissionError
					)
				if receipt.fingerprint != fingerprint:
					frappe.throw(_("This request ID was already used with different action data."))
				return json.loads(receipt.response)

			validate_occurred_at(values.get("occurred_at"))
			if payload is not None:
				for field in ("occurred_at", "captured_at"):
					validate_occurred_at(payload.get(field))
			# Roll back partial business writes if an in-process caller catches an error.
			frappe.db.savepoint("mobile_action_post")
			token = _CURRENT_RECEIPT_KEY.set(key)
			try:
				response = function(*bound.args, **bound.kwargs)
				serialized = frappe.as_json(response)
				captured_at = (
					values.get("occurred_at")
					or (payload or {}).get("occurred_at")
					or (payload or {}).get("captured_at")
				)
				frappe.get_doc(
					{
						"doctype": RECEIPT_DOCTYPE,
						"name": key,
						"receipt_key": key,
						"device": device.name,
						"driver": driver.name,
						"request_id": request_id,
						"action": action,
						"delivery_trip": values["trip_name"],
						"occurred_at": action_datetime(captured_at) if captured_at is not None else None,
						"fingerprint": fingerprint,
						"response": serialized,
					}
				).insert(ignore_permissions=True)
				return json.loads(serialized)
			except Exception:
				frappe.db.rollback(save_point="mobile_action_post")
				raise
			finally:
				_CURRENT_RECEIPT_KEY.reset(token)

		return execute

	return decorate


def _digest(value):
	try:
		serialized = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
	except TypeError, ValueError:
		frappe.throw(_("Mobile action data must contain finite JSON values."))
	return hashlib.sha256(serialized.encode()).hexdigest()
