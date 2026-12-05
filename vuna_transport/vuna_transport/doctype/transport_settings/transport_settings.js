// Copyright (c) 2026, Yovuna Technologies Limited and contributors
// For license information, please see license.txt

frappe.ui.form.on("Transport Settings", {
	refresh(frm) {
		frm.fields_dict.google_optimization_service_account?.disable_password_checks();
		frm.fields_dict.google_maps_android_api_key?.disable_password_checks();
		frm.fields_dict.google_maps_ios_api_key?.disable_password_checks();
	},
	setup(frm) {
		frm.set_query("default_transit_warehouse", () => ({
			filters: { is_group: 0, disabled: 0, warehouse_type: "Transit" },
		}));
		frm.set_query("default_return_warehouse", () => ({
			filters: { is_group: 0, disabled: 0, warehouse_type: ["!=", "Transit"] },
		}));
		frm.set_query("source_document_type", "demand_sources", () => ({
			query: "vuna_transport.services.demand.source_policy_service.get_supported_source_query",
		}));
	},
});
