// Copyright (c) 2026, Yovuna Technologies Limited and contributors
// For license information, please see license.txt

frappe.ui.form.on("Transport Settings", {
	refresh(frm) {
		frm.fields_dict.google_optimization_service_account?.disable_password_checks();
		frm.fields_dict.google_maps_android_api_key?.disable_password_checks();
		frm.fields_dict.google_maps_ios_api_key?.disable_password_checks();
		setup_transport_branding_fields(frm);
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

function setup_transport_branding_fields(frm) {
	const is_admin =
		frappe.session.user === "Administrator" || frappe.user.has_role("System Manager");
	if (!is_admin) {
		return;
	}

	const logo_field = frm.get_field("app_logo");
	if (logo_field && !logo_field._vuna_transport_branding_upload_wrapped) {
		logo_field._vuna_transport_branding_upload_wrapped = true;
		const orig_set_upload_options = logo_field.set_upload_options.bind(logo_field);
		logo_field.set_upload_options = function () {
			orig_set_upload_options();
			this.upload_options.make_attachments_public = 1;
			this.upload_options.allow_web_link = false;
			this.upload_options.allow_toggle_private = false;
			this.upload_options.allow_take_photo = false;
			this.upload_options.restrictions = Object.assign(
				{},
				this.upload_options.restrictions,
				{
					allowed_file_types: ["image/png", "image/jpeg", "image/webp"],
					max_file_size: 2 * 1024 * 1024,
				}
			);
		};
	}

	frm.remove_custom_button(__("Restore Default Branding"));
	frm.add_custom_button(__("Restore Default Branding"), () => {
		frm.set_value("app_title", "");
		frm.set_value("app_logo", "");
	});
}
