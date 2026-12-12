"""Bounded offline access, issued only after active driver/device authorization."""

import time

import frappe
from frappe import _


def validate_offline_hours(value):
	if value is None:
		return 24
	try:
		hours = float(value)
	except (ValueError, TypeError):
		hours = -1.0
	if not hours.is_integer() or not 0 <= hours <= 168:
		frappe.throw(
			_(
				"Offline Access Hours must be a whole number between 0 and 168. Use 0 to disable offline unlocking."
			)
		)
	return int(hours)


def issue_offline_access(installation_id, device_identifier, driver):
	# The manifest service has already checked the active installation and driver.
	# This is not a whitelisted endpoint and does not grant server/API authority.
	if not installation_id or not driver or frappe.session.user == "Guest":
		return None
	hours = validate_offline_hours(
		frappe.db.get_single_value("Transport Settings", "mobile_offline_access_hours")
	)
	issued = int(time.time() * 1000)
	return {
		"version": 1,
		"allowed": hours > 0,
		"user": frappe.session.user,
		"driver": driver,
		"installation_id": installation_id,
		"device_identifier": device_identifier,
		"issued_at": issued,
		"expires_at": issued + hours * 60 * 60 * 1000,
	}
