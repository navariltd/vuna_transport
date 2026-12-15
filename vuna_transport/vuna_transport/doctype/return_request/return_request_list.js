frappe.listview_settings["Return Request"] = {
	add_fields: ["status"],
	has_indicator_for_draft: true,
	get_indicator(doc) {
		const status =
			doc.docstatus === 2 ? "Cancelled" : doc.docstatus === 0 ? "Draft" : doc.status;
		const colors = {
			Draft: "gray",
			"Awaiting Pickup": "orange",
			"Partially Collected": "orange",
			"Partially Received": "orange",
			"Awaiting Receipt": "blue",
			"Awaiting Sales Return": "blue",
			"Awaiting Return Submission": "orange",
			"Awaiting Inspection": "yellow",
			"Awaiting Disposition": "yellow",
			"Awaiting Commercial Resolution": "blue",
			Resolved: "green",
			Closed: "gray",
			Cancelled: "red",
		};
		return [__(status), colors[status] || "gray", `status,=,${status}`];
	},
};
