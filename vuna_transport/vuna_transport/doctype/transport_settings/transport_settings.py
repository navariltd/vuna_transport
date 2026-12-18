# Copyright (c) 2026, Yovuna Technologies Limited and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class TransportSettings(Document):
	def validate(self):
		from vuna_transport.services.mobile.mobile_offline_access_service import validate_offline_hours

		validate_offline_hours(self.get("mobile_offline_access_hours"))
		from vuna_transport.services.mobile.mobile_map_service import (
			MOBILE_MAP_PROVIDERS,
			get_mobile_map_configuration,
		)
		from vuna_transport.services.routing.routing_policy_service import get_limit

		# Hidden settings for inactive services must not block unrelated changes.
		# Runtime quota checks still reject invalid limits before any paid request.
		google_routing = self.get("enabled") and self.get("routing_provider") == "Google"
		limits = []
		if google_routing:
			limits.extend(("routing_max_locations", "routing_daily_request_limit"))
			if self.get("enable_google_optimization"):
				limits.append("routing_daily_shipment_limit")
			if self.get("allow_driver_road_routes"):
				limits.append("routing_mobile_daily_request_limit")
		if (
			self.get("enabled")
			and self.get("allow_driver_navigation")
			and get_mobile_map_configuration(self)["provider"] == "google"
		):
			limits.append("navigation_daily_start_limit")
		for field in limits:
			get_limit(self, field)
		if google_routing and self.get("enable_google_optimization"):
			from vuna_transport.services.routing.google_optimization_service import parse_credentials

			parse_credentials(self.get_password("google_optimization_service_account", raise_exception=False))
		if self.get("routing_provider") and self.routing_provider not in ("Geographic Estimate", "Google"):
			frappe.throw(_("Choose a supported Routing Provider."))
		if self.get("mobile_map_provider") and self.mobile_map_provider not in MOBILE_MAP_PROVIDERS:
			frappe.throw(_("Choose a supported Mobile Map Provider."))
		if self.load_suggestion_option_count < 3 or self.load_suggestion_option_count > 10:
			frappe.throw(_("Load Suggestion Options must be between 3 and 10."))

	def on_update(self):
		frappe.clear_cache(doctype="Transport Settings")
