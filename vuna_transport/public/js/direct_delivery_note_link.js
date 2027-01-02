frappe.provide("vuna_transport.direct_delivery_note_link");

vuna_transport.direct_delivery_note_link.show = async function (frm) {
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save this Delivery Note before reviewing Transport Load matches."));
		return;
	}
	const name = frm.doc.name;
	const { message: options } = await frappe.call({
		method: "vuna_transport.services.execution.direct_delivery_note_service.get_link_options",
		args: { delivery_note: name },
		freeze: true,
	});
	if (frm.doc.name !== name || frm.is_dirty()) return;
	const escape = (value) => frappe.utils.escape_html(String(value ?? ""));
	const drafts = (options.existing_drafts || [])
		.map(
			(draft) =>
				`<li><a href="${escape(
					frappe.utils.get_form_link("Delivery Note", draft)
				)}">${escape(draft)}</a></li>`
		)
		.join("");
	const notice = drafts
		? `<div class="alert alert-info">${__(
				"Existing delivery drafts already cover some of this transport work. Open the appropriate draft instead of duplicating it."
		  )}<ul>${drafts}</ul></div>`
		: "";
	if (!options.loads.length) {
		frappe.msgprint({
			title: __("No Matching Transport Load"),
			indicator: "orange",
			message:
				notice +
				__(
					"No submitted, undispatched load has enough remaining quantity to cover every item on this Delivery Note with the same destination, loading warehouse and UOM. Approve the relevant draft load first. If the items span different loads, use the allocation-generated Delivery Notes or split this draft."
				),
		});
		return;
	}
	let dialog,
		linking = false;
	const update_matches = () => {
		if (!dialog) return;
		const selected = options.loads.find(
			(load) => load.name === dialog.get_value("transport_load")
		);
		dialog.fields_dict.matches.df.data = selected?.rows || [];
		dialog.refresh_field("matches");
		dialog.get_primary_btn().prop("disabled", !selected);
	};
	dialog = new frappe.ui.Dialog({
		title: __("Link Transport Load"),
		size: "extra-large",
		fields: [
			{ fieldtype: "HTML", fieldname: "existing_drafts", options: notice },
			{
				fieldtype: "Select",
				fieldname: "transport_load",
				label: __("Transport Load"),
				options: ["", ...options.loads.map((load) => load.name)],
				reqd: 1,
				onchange: update_matches,
			},
			{
				fieldtype: "Table",
				fieldname: "matches",
				label: __("Item Matches"),
				read_only: 1,
				cannot_add_rows: true,
				cannot_delete_rows: true,
				data: [],
				fields: [
					{
						fieldname: "row_no",
						label: __("Row"),
						fieldtype: "Int",
						in_list_view: 1,
						columns: 1,
						read_only: 1,
					},
					{
						fieldname: "sales_order",
						label: __("Sales Order"),
						fieldtype: "Data",
						in_list_view: 1,
						columns: 2,
						read_only: 1,
					},
					{
						fieldname: "item_code",
						label: __("Item"),
						fieldtype: "Data",
						in_list_view: 1,
						columns: 3,
						read_only: 1,
					},
					{
						fieldname: "quantity",
						label: __("Delivery Qty"),
						fieldtype: "Float",
						in_list_view: 1,
						columns: 2,
						read_only: 1,
					},
					{
						fieldname: "uom",
						label: __("UOM"),
						fieldtype: "Data",
						in_list_view: 1,
						columns: 2,
						read_only: 1,
					},
				],
			},
		],
		primary_action_label: __("Link Transport Load"),
		async primary_action() {
			if (linking) return;
			if (frm.doc.name !== name || frm.is_dirty()) {
				frappe.msgprint(
					__("The Delivery Note changed. Save it and review the matches again.")
				);
				return;
			}
			const selected = options.loads.find(
				(load) => load.name === dialog.get_value("transport_load")
			);
			if (!selected) return;
			linking = true;
			dialog.get_primary_btn().prop("disabled", true);
			try {
				await frappe.call({
					method: "vuna_transport.services.execution.direct_delivery_note_service.link_transport_load",
					type: "POST",
					freeze: true,
					args: {
						delivery_note: name,
						transport_load: selected.name,
						modified: options.modified,
						mapping: selected.rows.map((row) => ({
							delivery_note_item: row.delivery_note_item,
							load_item: row.load_item,
						})),
					},
				});
				dialog.hide();
				await frm.reload_doc();
				frappe.show_alert({
					message: __("Delivery Note linked to Transport Load"),
					indicator: "green",
				});
			} catch {
				// Frappe displays the server's validation error; keep this review open.
			} finally {
				linking = false;
				dialog.get_primary_btn().prop("disabled", false);
			}
		},
	});
	dialog.show();
	if (options.loads.length === 1)
		await dialog.set_value("transport_load", options.loads[0].name);
	update_matches();
};
