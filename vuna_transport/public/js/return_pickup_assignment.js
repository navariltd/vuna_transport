frappe.provide("vuna_transport.return_pickups");

async function load_customer_pickup_plan(dialog, request) {
	const trip = dialog.get_value("delivery_trip");
	const sequence = (dialog._plan_sequence = (dialog._plan_sequence || 0) + 1);
	const table = dialog.fields_dict.pickups;
	dialog.disable_primary_action();
	dialog._plan_loading = true;
	table.df.data = [];
	table.grid.refresh();
	if (!trip) {
		dialog._plan_loading = false;
		return;
	}
	const current = () =>
		sequence === dialog._plan_sequence && dialog.get_value("delivery_trip") === trip;
	try {
		const { message } = await frappe.call({
			type: "GET",
			method: "vuna_transport.services.execution.direct_return_pickup_service.get_pickup_assignment_plan",
			args: { return_request: request, delivery_trip: trip },
		});
		if (!current()) return;
		table.df.data = (message || []).map((row) => ({ ...row, __checked: true }));
		table.grid.refresh();
		dialog.set_df_property(
			"pickups",
			"description",
			table.df.data.length
				? __(
						"Select pickups for this trip. Matching stops are reused; missing stops are added."
				  )
				: __(
						"No unassigned pickups remain. Other locations may already be assigned to a trip."
				  )
		);
		if (table.df.data.length) dialog.enable_primary_action();
	} finally {
		if (current()) dialog._plan_loading = false;
	}
}

vuna_transport.return_pickups.show = (frm) => {
	if (frm.is_dirty()) return frappe.msgprint(__("Save your changes first."));
	const dialog = new frappe.ui.Dialog({
		title: __("Assign Customer Pickups"),
		size: "extra-large",
		fields: [
			{
				fieldname: "delivery_trip",
				fieldtype: "Link",
				options: "Delivery Trip",
				label: __("Delivery Trip"),
				reqd: 1,
				get_query: () => ({
					query: "vuna_transport.services.execution.direct_return_pickup_service.get_assignment_trip_query",
					filters: { return_request: frm.doc.name },
				}),
				onchange: () => load_customer_pickup_plan(dialog, frm.doc.name),
			},
			{
				fieldname: "pickups",
				fieldtype: "Table",
				label: __("Pickup Locations"),
				cannot_add_rows: true,
				cannot_delete_rows: true,
				in_place_edit: true,
				data: [],
				fields: [
					{
						fieldname: "pickup_address",
						fieldtype: "Link",
						options: "Address",
						label: __("Pickup Address"),
						in_list_view: 1,
						read_only: 1,
						columns: 4,
					},
					{
						fieldname: "source_documents",
						fieldtype: "Data",
						label: __("Sources"),
						in_list_view: 1,
						read_only: 1,
						columns: 3,
					},
					{
						fieldname: "item_count",
						fieldtype: "Int",
						label: __("Items"),
						in_list_view: 1,
						read_only: 1,
						columns: 1,
					},
					{
						fieldname: "stop_label",
						fieldtype: "Data",
						label: __("Stop"),
						in_list_view: 1,
						read_only: 1,
						columns: 2,
					},
				],
			},
		],
		primary_action_label: __("Assign Pickups"),
		primary_action: async (values) => {
			if (dialog._plan_loading) return;
			const addresses = dialog.fields_dict.pickups.grid
				.get_selected_children()
				.map((row) => row.pickup_address);
			if (!addresses.length)
				return frappe.msgprint(__("Select at least one pickup location."));
			const { message } = await frappe.call({
				method: "vuna_transport.services.execution.direct_return_pickup_service.assign_customer_pickups",
				args: {
					return_request: frm.doc.name,
					delivery_trip: values.delivery_trip,
					pickup_addresses: addresses,
				},
				freeze: true,
				freeze_message: __("Assigning pickup locations..."),
			});
			dialog.hide();
			await frm.reload_doc();
			frappe.show_alert({
				message: __("{0} pickup location(s) assigned", [(message || []).length]),
				indicator: "green",
			});
		},
	});
	dialog.show();
	dialog.disable_primary_action();
};
