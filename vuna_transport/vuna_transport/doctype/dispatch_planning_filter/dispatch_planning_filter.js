// Copyright (c) 2026, Vuna Transport contributors and contributors
// For license information, please see license.txt

frappe.ui.form.on("Dispatch Planning Filter", {
	async refresh(frm) {
		const { message } = await frappe.call({
			method: "vuna_transport.vuna_transport.doctype.dispatch_planning_filter.dispatch_planning_filter.get_available_fields",
		});
		frm.planning_fields = message.fields;
		frm.fields_dict.field_key.set_data(
			message.fields.map((field) => ({
				value: field.fieldname,
				label: field.label,
				description: field.fieldname,
			}))
		);
		frm.set_df_property(
			"field_key",
			"description",
			__("Fields from {0}, including eligible custom fields.", [message.doctype])
		);
		frm.fields_dict.field_key.refresh();
		frm.trigger("field_key");
	},
	field_key(frm) {
		const field = frm.planning_fields?.find((field) => field.fieldname === frm.doc.field_key);
		frm.set_df_property("filter_label", "placeholder", field?.label || "");
	},
});
