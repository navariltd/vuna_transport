// Copyright (c) 2026, Yovuna Technologies Limited and contributors
// For license information, please see license.txt

function add_shipment_diversion_action(frm) {
	if (
		frm.doc.docstatus !== 1 ||
		frm.doc.return_context === "Depot" ||
		!frm.doc.proof_of_delivery ||
		!frm.doc.delivery_note ||
		["Closed", "Cancelled", "Resolved"].includes(frm.doc.status) ||
		!frm.perm?.[0]?.write ||
		!frappe.model.can_create("Shipment Diversion")
	)
		return;
	frm.add_custom_button(
		__("Divert Shipment"),
		() => {
			if (frm.is_dirty())
				return frappe.msgprint(
					__("Save the Return Request before preparing a diversion.")
				);
			frappe.model.open_mapped_doc({
				method: "vuna_transport.services.execution.shipment_diversion_service.make_shipment_diversion",
				frm,
			});
		},
		__("Create")
	);
}

function add_return_receipt_action(frm) {
	if (
		frm.doc.docstatus !== 1 ||
		frm.doc.return_context === "Depot" ||
		frm.doc.shipment_diversion ||
		frm.doc.__onload?.has_receipt_diversion ||
		["Closed", "Cancelled"].includes(frm.doc.status) ||
		!frm.perm?.[0]?.write ||
		!frm.doc.items?.length
	)
		return;
	frm.add_custom_button(
		__("Record Receipt Outcomes"),
		() => frm.trigger("record_receipt_outcome"),
		__("Create")
	);
}

function style_return_create_menu(frm) {
	apply_return_action_context(frm);
	const create = frm.page.get_inner_group_button?.(__("Create"));
	if (!create?.length) return;
	frm.page.set_inner_btn_group_as_primary(__("Create"));
	const actions = frm.page.get_inner_group_button(__("Actions"));
	if (actions.length) create.insertAfter(actions);
}

function apply_return_action_context(frm) {
	const context = frm.doc.__onload?.return_actions;
	if (!context) return;
	const allowed = (key) => !!context.actions[key]?.allowed;
	const remove = (labels, group) =>
		labels.forEach((label) => frm.remove_custom_button(__(label), __(group)));
	if (!allowed("record")) remove(["Record Receipt Outcomes"], "Create");
	if (!allowed("pickup")) remove(["Assign Pickup to Delivery Trip"], "Actions");
	if (!allowed("divert")) remove(["Divert Shipment"], "Create");
	if (!allowed("plan")) remove(["Transport Demand", "Plan Depot Pickup"], "Create");
	remove(["Proof of Collection"], "Create");
	if (allowed("collect") && context.collection_tasks?.length) {
		frm.add_custom_button(
			__("Proof of Collection"),
			() => create_return_collection_proof(frm, context.collection_tasks),
			__("Create")
		);
	}
	remove(
		[
			"Sales Return",
			"Credit Note",
			"Return Stock Entry",
			"Stock Entry",
			"End Transit Stock Entry",
		],
		"Create"
	);
	remove(["Return Inspection"], "Create");
	remove(["Inspect Return"], "Next Action");
	const depot = frm.doc.return_context === "Depot";
	if (allowed("receive")) {
		frm.add_custom_button(
			__(depot ? "Return Stock Entry" : "Sales Return"),
			() => {
				if (frm.is_dirty()) return frappe.msgprint(__("Save your changes first."));
				if (context.document_workflow || (depot && !frm.doc.proof_of_delivery))
					return frm.trigger("create_return_documents");
				if (!depot) return prepare_return_stock_document(frm);
				return frappe.call({
					method: "vuna_transport.services.execution.depot_return_receiving_service.create_vehicle_receipt",
					args: { return_request: frm.doc.name },
					freeze: true,
					callback: ({ message }) =>
						message && frappe.set_route("Form", "Stock Entry", message),
				});
			},
			__("Create")
		);
	}
	if (allowed("inspect"))
		frm.add_custom_button(
			__("Return Inspection"),
			() => frm.trigger("create_return_inspections"),
			__("Create")
		);
	frm.toggle_display("create_return_documents", allowed("receive") && context.document_workflow);
	frm.toggle_display(
		"create_return_inspections",
		allowed("inspect") && context.document_workflow
	);
	frm.toggle_display("review_receipt_outcome", allowed("review"));
	if (context.notices.length)
		frm.set_intro(
			context.notices.map((text) => frappe.utils.escape_html(text)).join("<br>"),
			"yellow"
		);
}

function create_return_collection_proof(frm, tasks) {
	if (frm.is_dirty()) return frappe.msgprint(__("Save your changes first."));
	const open = (name) => {
		if (frm.is_dirty()) return frappe.msgprint(__("Save your changes first."));
		if (!tasks.some((task) => task.name === name))
			return frappe.msgprint(__("Select an available pickup."));
		return frappe.model.open_mapped_doc({
			method: "vuna_transport.services.execution.transfer_proof_service.make_transfer_proof",
			source_name: name,
		});
	};
	if (tasks.length === 1) return open(tasks[0].name);
	const dialog = new frappe.ui.Dialog({
		title: __("Select Pickup"),
		fields: [
			{
				fieldname: "pickup_task",
				fieldtype: "Select",
				label: __("Pickup"),
				reqd: 1,
				options: tasks.map((task) => ({
					value: task.name,
					label: __("{0} · Stop {1} · {2}", [
						task.delivery_trip,
						task.sequence || task.delivery_stop,
						task.address || task.name,
					]),
				})),
			},
		],
		primary_action_label: __("Create Proof of Collection"),
		primary_action: ({ pickup_task }) => {
			if (!tasks.some((task) => task.name === pickup_task))
				return frappe.msgprint(__("Select an available pickup."));
			dialog.hide();
			return open(pickup_task);
		},
	});
	dialog.show();
}

function update_pickup_assignment_action(dialog) {
	const selected = dialog.get_value("delivery_stop");
	const ready =
		!dialog._pickup_stops_loading &&
		dialog.get_value("delivery_trip") &&
		(dialog._pickup_stop_options || []).some((stop) => stop.value === selected);
	if (ready) dialog.enable_primary_action();
	else dialog.disable_primary_action();
}

async function load_pickup_assignment_stops(dialog, request_name) {
	const trip = dialog.get_value("delivery_trip");
	const version = (dialog._pickup_stop_version || 0) + 1;
	dialog._pickup_stop_version = version;
	dialog._pickup_stops_loading = true;
	dialog._pickup_stop_options = [];
	dialog.disable_primary_action();
	const current = () =>
		dialog._pickup_stop_version === version && dialog.get_value("delivery_trip") === trip;
	const set_stop = (value) => {
		// Frappe dialog setters are asynchronous. Serialize writes so an old
		// field reset cannot erase a newer trip's automatically selected stop.
		const write = async () => {
			if (current()) await dialog.set_value("delivery_stop", value);
		};
		dialog._pickup_stop_write = (dialog._pickup_stop_write || Promise.resolve()).then(
			write,
			write
		);
		return dialog._pickup_stop_write;
	};
	try {
		await set_stop("");
		if (!current()) return;
		dialog.set_df_property("delivery_stop", "options", [""]);
		dialog.set_df_property(
			"delivery_stop",
			"description",
			trip ? __("Loading matching pickup stops…") : __("Select a Delivery Trip first.")
		);
		if (!trip) return;
		const { message } = await frappe.call({
			method: "vuna_transport.services.execution.direct_return_pickup_service.get_assignment_stops",
			args: { return_request: request_name, delivery_trip: trip },
		});
		if (!current()) return;
		const stops = message || [];
		dialog._pickup_stop_options = stops;
		// A blank option prevents an apparent DOM selection with no model value.
		dialog.set_df_property("delivery_stop", "options", ["", ...stops]);
		dialog.set_df_property(
			"delivery_stop",
			"description",
			stops.length
				? __("Choose the matching pickup stop.")
				: __("This trip has no unfinished stop matching this return's depot or customer.")
		);
		if (stops.length === 1) await set_stop(stops[0].value);
	} catch {
		if (current())
			dialog.set_df_property(
				"delivery_stop",
				"description",
				__("Could not load pickup stops. Reselect the Delivery Trip to retry.")
			);
	} finally {
		if (current()) {
			dialog._pickup_stops_loading = false;
			update_pickup_assignment_action(dialog);
		}
	}
}

frappe.ui.form.on("Return Request", {
	async record_receipt_outcome(frm) {
		await frappe.require("/assets/vuna_transport/js/return_receipt_outcomes.js");
		return vuna_transport.return_receipts.record(frm);
	},

	async review_receipt_outcome(frm) {
		await frappe.require("/assets/vuna_transport/js/return_receipt_outcomes.js");
		return vuna_transport.return_receipts.review(frm);
	},

	onload(frm) {
		frm._return_request_customer = frm.doc.customer;
	},

	setup(frm) {
		frm.set_query("pickup_address", "source_documents", () => ({
			query: "frappe.contacts.doctype.address.address.address_query",
			filters: { link_doctype: "Customer", link_name: frm.doc.customer },
		}));
		frm.set_query("return_reason", "items", () => ({ filters: { disabled: 0 } }));
		frm.set_query("document_type", "source_documents", (doc) => ({
			filters: {
				name: [
					"in",
					doc.return_context === "Depot"
						? ["Stock Entry"]
						: ["Delivery Note", "Sales Invoice"],
				],
			},
		}));
		frm.set_query("pickup_address", () => ({
			query: "frappe.contacts.doctype.address.address.address_query",
			filters: { link_doctype: "Customer", link_name: frm.doc.customer },
		}));
		frm.set_query("source_document", "source_documents", (doc, cdt, cdn) => {
			const row = frappe.get_doc(cdt, cdn);
			const allowed =
				doc.return_context === "Depot"
					? ["Stock Entry"]
					: ["Delivery Note", "Sales Invoice"];
			if (!allowed.includes(row.document_type)) return { filters: { name: ["=", ""] } };
			const excluded = (doc.source_documents || [])
				.filter(
					(source) =>
						source.name !== cdn &&
						source.document_type === row.document_type &&
						source.source_document
				)
				.map((source) => source.source_document);
			if (row.document_type === "Stock Entry") {
				return {
					query: "vuna_transport.services.execution.return_source_search_service.get_return_source_query",
					filters: {
						company: doc.company,
						warehouse: doc.source_warehouse,
						exclude_documents: excluded,
						return_request: frm.is_new?.() ? null : doc.name,
					},
				};
			}
			if (!doc.customer) return { filters: { name: ["=", ""] } };
			const filters = {
				company: doc.company,
				customer: doc.customer,
				docstatus: 1,
				is_return: 0,
			};
			if (row.document_type === "Sales Invoice") filters.update_stock = 1;
			if (excluded.length) filters.name = ["not in", excluded];
			filters.return_request = frm.is_new?.() ? null : doc.name;
			return {
				query: "vuna_transport.services.execution.return_source_search_service.get_return_source_query",
				filters,
			};
		});
		frm.set_query("uom", "items", (doc, cdt, cdn) => {
			const [source_doctype, source_row] = return_uom_source(frappe.get_doc(cdt, cdn));
			return {
				query: "vuna_transport.services.execution.return_uom_service.get_return_uom_query",
				filters: { source_doctype, source_row },
			};
		});
		frm.set_query("source_warehouse", () => ({
			filters: {
				company: frm.doc.company,
				is_group: 0,
				disabled: 0,
				warehouse_type: ["!=", "Transit"],
			},
		}));
		frm.set_query("source_stock_entry", () => ({
			query: "vuna_transport.services.execution.return_source_search_service.get_return_source_query",
			filters: {
				company: frm.doc.company,
				warehouse: frm.doc.source_warehouse,
				return_request: frm.is_new?.() ? null : frm.doc.name,
			},
		}));
		frm.set_query("delivery_note", () => {
			if (!can_select_customer_documents(frm)) return { filters: { name: ["=", ""] } };
			const filters = { docstatus: 1, is_return: 0 };
			filters.customer = frm.doc.customer;
			if (frm.doc.company) filters.company = frm.doc.company;
			filters.return_request = frm.is_new?.() ? null : frm.doc.name;
			return {
				query: "vuna_transport.services.execution.return_source_search_service.get_return_source_query",
				filters,
			};
		});
		frm.set_query("return_warehouse", () => ({
			filters: { company: frm.doc.company, is_group: 0, disabled: 0 },
		}));
		frm.set_query("delivery_trip", () => ({ filters: { company: frm.doc.company } }));
		frm.set_query("delivery_method", () => ({
			filters: {
				disabled: 0,
				[frm.doc.return_context === "Depot" ? "internal" : "selling"]: 1,
			},
		}));
		frm.set_query("resolution_type", "items", () => ({
			filters: { disabled: 0 },
		}));
		frm.set_query("quality_inspection", "items", (doc, cdt, cdn) => ({
			filters: {
				reference_type: frm.doc.delivery_note ? "Delivery Note" : "Sales Invoice",
				reference_name: frm.doc.return_stock_document || frm.doc.credit_note,
				item_code: frappe.get_doc(cdt, cdn).item_code,
			},
		}));
		[
			"sales_invoice",
			"proof_of_delivery",
			"credit_note",
			"replacement_delivery_reference",
			"replacement_sales_order",
			"refund_payment_entry",
		].forEach((fieldname) => {
			frm.set_query(fieldname, () => {
				if (!can_select_customer_documents(frm)) {
					return { filters: { name: ["=", ""] } };
				}
				if (fieldname === "sales_invoice") {
					return {
						query: "vuna_transport.services.execution.return_source_search_service.get_return_source_query",
						filters: {
							...get_customer_scoped_query_filters(frm, fieldname).filters,
							return_request: frm.is_new?.() ? null : frm.doc.name,
						},
					};
				}
				return get_customer_scoped_query_filters(frm, fieldname);
			});
		});
	},

	refresh(frm) {
		update_goods_location_control(frm);
		set_default_return_warehouse(frm);
		update_return_source_notice(frm);
		update_return_entry_controls(frm);
		for (const row of frm.doc.items || []) row._return_uom = row.uom;
		for (const field of ["customer", "sales_order", "credit_note", "return_stock_document"])
			frm.toggle_display(field, frm.doc.return_context !== "Depot");
		if ((frm.doc.source_documents || []).length > 1 || frm.doc.receipt_outcomes?.length) {
			for (const field of [
				"return_stock_document",
				"credit_note",
				"replacement_sales_order",
				"replacement_delivery_reference",
				"refund_payment_entry",
			])
				frm.toggle_display(field, false);
		}
		if ((frm.doc.source_documents || []).length <= 1) add_shipment_diversion_action(frm);
		add_return_receipt_action(frm);
		if (
			frm.doc.docstatus === 1 &&
			frm.perm?.[0]?.write &&
			(!frm.doc.transport_arranged_by || frm.doc.transport_arranged_by === "Company") &&
			!["Closed", "Cancelled", "Resolved"].includes(frm.doc.status)
		) {
			frm.add_custom_button(
				__("Assign Pickup to Delivery Trip"),
				async () => {
					if (frm.is_dirty()) return frappe.msgprint(__("Save your changes first."));
					if (frm.doc.transport_arranged_by !== "Company")
						return frappe.msgprint(
							__(
								"Select and save a company-arranged Delivery Method to assign this pickup."
							)
						);
					if (
						frm.doc.return_context !== "Depot" &&
						(frm.doc.source_documents || []).some((row) => row.pickup_address)
					) {
						await frappe.require(
							"/assets/vuna_transport/js/return_pickup_assignment.js"
						);
						return vuna_transport.return_pickups.show(frm);
					}
					const dialog = new frappe.ui.Dialog({
						title: __("Assign Approved Return Pickup"),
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
								onchange: () => load_pickup_assignment_stops(dialog, frm.doc.name),
							},
							{
								fieldname: "delivery_stop",
								fieldtype: "Select",
								label: __("Pickup Stop"),
								reqd: 1,
								options: [],
								description: __("Select a Delivery Trip first."),
								onchange: () => update_pickup_assignment_action(dialog),
							},
						],
						primary_action_label: __("Assign Pickup"),
						primary_action: (values) =>
							frappe.call({
								method: "vuna_transport.services.execution.direct_return_pickup_service.assign_return_pickup",
								args: { return_request: frm.doc.name, ...values },
								freeze: true,
								callback: ({ message }) => {
									dialog.hide();
									if (message)
										frappe.set_route("Form", "Transport Trip Task", message);
								},
							}),
					});
					dialog.show();
					dialog.disable_primary_action();
				},
				__("Actions")
			);
		}
		if ((frm.doc.source_documents || []).length > 1) {
			add_multi_source_return_actions(frm);
			style_return_create_menu(frm);
			return;
		}
		if (frm.doc.return_context === "Depot") {
			[
				"customer",
				"delivery_note",
				"sales_invoice",
				"sales_order",
				"credit_note",
				"return_stock_document",
			].forEach((field) => frm.toggle_display(field, false));
			frm.ignore_doctypes_on_cancel_all = ["Proof of Delivery"];
			if (frm.doc.docstatus === 1) {
				if (
					!frm.doc.proof_of_delivery &&
					!frm.doc.shipment_diversion &&
					!["Closed", "Resolved", "Cancelled"].includes(frm.doc.status)
				)
					frm.add_custom_button(
						__("Return Stock Entry"),
						() => frm.trigger("create_return_documents"),
						__("Create")
					);
				if (
					(frm.doc.items || []).some(
						(row) => row.custody_warehouse && flt(row.remaining_qty) > 0
					) &&
					frm.doc.proof_of_delivery &&
					["Still With Vehicle", "Split Custody"].includes(frm.doc.custody)
				) {
					frm.add_custom_button(
						__(frm.doc.shipment_diversion ? "Stock Entry" : "End Transit Stock Entry"),
						() =>
							frappe.call({
								method: "vuna_transport.services.execution.depot_return_receiving_service.create_vehicle_receipt",
								args: { return_request: frm.doc.name },
								freeze: true,
								callback: ({ message }) => {
									if (message) frappe.set_route("Form", "Stock Entry", message);
								},
							}),
						__("Create")
					);
				}
				if (frm.doc.transport_arranged_by === "Company")
					frm.add_custom_button(
						__("Transport Demand"),
						() =>
							frappe
								.call({
									method: "vuna_transport.services.demand.transport_demand_service.create_transport_demands",
									args: {
										source_doctype: "Return Request",
										source_name: frm.doc.name,
									},
									freeze: true,
								})
								.then(({ message }) => {
									if (message?.length === 1)
										frappe.set_route("Form", "Transport Demand", message[0]);
									else if (message?.length)
										frappe.set_route("List", "Transport Demand", {
											name: ["in", message],
										});
								}),
						__("Create")
					);
				frm.page.set_inner_btn_group_as_primary(__("Create"));
			}
			style_return_create_menu(frm);
			return;
		}
		// The POD is historical delivery evidence, not a dependent transaction
		// that should be cancelled together with its Return Request.
		frm.ignore_doctypes_on_cancel_all = [
			...new Set([...(frm.ignore_doctypes_on_cancel_all || []), "Proof of Delivery"]),
		];
		if (frm.is_new()) return;
		if (frm.doc.process_version === "Custody and Inspection") {
			add_v2_return_actions(frm);
			style_return_create_menu(frm);
			return;
		}

		frm.remove_custom_button(__("Create Sales Return"), __("Next Action"));
		frm.remove_custom_button(__("Sales Return"), __("Next Action"));
		if (frm.doc.docstatus === 1 && frm.doc.status === "Awaiting Sales Return") {
			frm.add_custom_button(
				__(frm.doc.delivery_note ? "Sales Return" : "Credit Note"),
				() => prepare_return_stock_document(frm),
				__("Create")
			);
			frm.page.set_inner_btn_group_as_primary(__("Create"));
		}
		if (frm.doc.docstatus === 1 && frm.doc.status === "Awaiting Inspection") {
			if ((frm.doc.items || []).some((row) => !row.quality_inspection)) {
				frm.add_custom_button(
					__("Inspect Return"),
					() =>
						frappe.set_route(
							"Form",
							frm.doc.delivery_note ? "Delivery Note" : "Sales Invoice",
							frm.doc.return_stock_document || frm.doc.credit_note
						),
					__("Next Action")
				);
			}
		}
		if (frm.doc.status === "Resolved") {
			frm.add_custom_button(
				__("Close Return Request"),
				() => transition(frm, "close"),
				__("Actions")
			);
		}
		style_return_create_menu(frm);
	},

	async get_items(frm) {
		if (frm.doc.return_context === "Depot" ? !frm.doc.source_warehouse : !frm.doc.customer) {
			frappe.msgprint(
				frm.doc.return_context === "Depot"
					? __("Select the pickup depot before getting items.")
					: __("Select a customer before getting items.")
			);
			return;
		}
		const sources = frm.doc.source_documents || [];
		const legacySource =
			frm.doc.return_context === "Depot"
				? frm.doc.source_stock_entry
				: frm.doc.delivery_note || frm.doc.sales_invoice;
		if (
			(!sources.length && !legacySource) ||
			sources.some((row) => !row.document_type || !row.source_document)
		) {
			frappe.msgprint(
				__("Select a source document in each source row before getting items.")
			);
			return;
		}
		const { message: added } = await frm.call({
			doc: frm.doc,
			method: "get_items",
			freeze: true,
			freeze_message: __("Loading returnable items..."),
		});
		frm.refresh_fields();
		update_return_entry_controls(frm);
		update_return_source_notice(frm);
		frm.dirty();
		frappe.show_alert({
			message: added
				? __("{0} return item(s) added", [added])
				: __("No new returnable items. Your existing items are unchanged."),
			indicator: "green",
		});
	},

	async create_return_documents(frm) {
		if (frm.is_dirty()) {
			frappe.msgprint(__("Save your changes before creating return documents."));
			return;
		}
		const { message: documents } = await frappe.call({
			method: "vuna_transport.services.execution.multi_source_return_service.create_return_documents",
			args: { return_request: frm.doc.name },
			freeze: true,
			freeze_message: __("Preparing source-specific return drafts..."),
		});
		await frm.reload_doc();
		if (documents?.length === 1) {
			frappe.set_route("Form", documents[0].doctype, documents[0].name);
			return;
		}
		frappe.show_alert({
			message: documents?.length
				? __("{0} return draft(s) ready. Review them under Return Documents.", [
						documents.length,
				  ])
				: __("All approved return quantities already have submitted return documents."),
			indicator: "green",
		});
	},

	async create_return_inspections(frm) {
		if (frm.is_dirty()) return frappe.msgprint(__("Save the Return Request first."));
		const { message: documents } = await frappe.call({
			method: "vuna_transport.services.execution.return_followup_service.create_inspections",
			args: { return_request: frm.doc.name },
			freeze: true,
		});
		await frm.reload_doc();
		frappe.show_alert({
			message: __("{0} inspection draft(s) ready under Return Documents.", [
				documents?.length || 0,
			]),
			indicator: "green",
		});
	},

	resolve_return_source(frm) {
		if (frm.is_dirty()) return frappe.msgprint(__("Save the Return Request first."));
		const dialog = new frappe.ui.Dialog({
			title: __("Resolve a Return Source"),
			fields: [
				{
					fieldname: "source",
					fieldtype: "Select",
					label: __("Original Source"),
					reqd: 1,
					options: (frm.doc.source_documents || []).map((row) => ({
						value: row.name,
						label: `${row.source_document} · ${__(
							row.commercial_resolution || "Pending"
						)}`,
					})),
				},
				{
					fieldname: "action",
					fieldtype: "Select",
					label: __("Commercial Decision"),
					reqd: 1,
					options: [
						"",
						"Credit Customer",
						"Replacement",
						"Refund",
						"No Further Action",
					].map((value) => ({ value, label: __(value) })),
				},
				{
					fieldname: "remarks",
					fieldtype: "Small Text",
					label: __("Decision Remarks"),
					mandatory_depends_on: "eval:doc.action == 'No Further Action'",
				},
			],
			primary_action_label: __("Continue"),
			async primary_action(values) {
				const source = (frm.doc.source_documents || []).find(
					(row) => row.name === values.source
				);
				if (!source) return;
				const { message: documents } = await frappe.call({
					method: "vuna_transport.services.execution.return_followup_service.resolve_source",
					args: {
						return_request: frm.doc.name,
						source_type: source.document_type,
						source_name: source.source_document,
						action: values.action,
						remarks: values.remarks || "",
					},
					freeze: true,
				});
				dialog.hide();
				await frm.reload_doc();
				const prepared = (documents || []).map((entry) =>
					entry.document ? frappe.model.sync(entry.document)[0] : entry
				);
				if (prepared.length === 1) {
					frappe.set_route("Form", prepared[0].doctype, prepared[0].name);
				} else if (prepared.length > 1) {
					frappe.msgprint({
						title: __("Review Prepared Documents"),
						message: prepared
							.map((entry) =>
								frappe.utils.get_form_link(entry.doctype, entry.name, true)
							)
							.join("<br>"),
					});
				}
			},
		});
		dialog.show();
	},

	close_multi_source_return(frm) {
		transition(frm, "close");
	},

	delivery_method(frm) {
		frm.remove_custom_button(__("Assign Pickup to Delivery Trip"), __("Actions"));
		frm.remove_custom_button(__("Transport Demand"), __("Create"));
	},

	company(frm) {
		set_default_return_warehouse(frm);
		update_return_entry_controls(frm);
	},

	async return_context(frm) {
		if (frm.doc.docstatus !== 0 || frm.doc.proof_of_delivery || frm.doc.shipment_diversion)
			return;
		await clear_return_source_context(frm, true);
		await frm.refresh();
	},

	source_warehouse(frm) {
		if (frm._resetting_return_context) return;
		if (!frm.doc.proof_of_delivery && frm.doc.docstatus === 0) {
			frm.clear_table("source_documents");
			frm.set_value("source_stock_entry", null);
			frm.clear_table("items");
			frm.refresh_field("source_documents");
			frm.refresh_field("items");
		}
		update_return_entry_controls(frm);
	},

	source_stock_entry(frm) {
		if (frm._resetting_return_context) return;
		if (!frm.doc.proof_of_delivery && frm.doc.docstatus === 0) {
			frm.clear_table("items");
			frm.refresh_field("items");
		}
	},

	async customer(frm) {
		update_return_entry_controls(frm);
		const previous_customer = frm._return_request_customer;
		frm._return_request_customer = frm.doc.customer;
		if (
			frm._resetting_return_context ||
			frm.doc.docstatus !== 0 ||
			frm.doc.proof_of_delivery ||
			frm.doc.shipment_diversion ||
			!previous_customer ||
			previous_customer === frm.doc.customer
		) {
			return;
		}

		await clear_return_source_context(frm);
	},
});

function add_v2_return_actions(frm) {
	if (frm.doc.docstatus !== 1) return;
	if (["Awaiting Sales Return", "Awaiting Receipt"].includes(frm.doc.status)) {
		frm.add_custom_button(
			__("Sales Return"),
			() => {
				frappe.call({
					method: "vuna_transport.services.execution.return_service.create_return_stock_document",
					args: { return_request: frm.doc.name },
					freeze: true,
					callback: ({ message }) => {
						if (message)
							frappe.set_route(
								"Form",
								message.doctype || "Delivery Note",
								message.name || message
							);
					},
				});
			},
			__("Create")
		);
		frm.page.set_inner_btn_group_as_primary(__("Create"));
	}
	if (frm.doc.status === "Awaiting Inspection" && frm.doc.return_stock_document) {
		frm.add_custom_button(
			__("Return Inspection"),
			() =>
				frappe.call({
					method: "vuna_transport.services.execution.return_v2_service.create_return_inspection_from_sales_return",
					args: { sales_return: frm.doc.return_stock_document },
					freeze: true,
					callback: ({ message }) => {
						if (message) frappe.set_route("Form", "Return Inspection", message);
					},
				}),
			__("Create")
		);
		frm.page.set_inner_btn_group_as_primary(__("Create"));
	}
}

function can_select_customer_documents(frm) {
	// Link queries also run while controls refresh, not just when a user searches.
	return (
		frm.doc.return_context !== "Depot" && !frm._resetting_return_context && !!frm.doc.customer
	);
}

function get_customer_scoped_query_filters(frm, fieldname) {
	const filters = { company: frm.doc.company };
	if (fieldname !== "delivery_trip") filters.customer = frm.doc.customer;
	if (fieldname === "sales_invoice") {
		filters.docstatus = 1;
		filters.is_return = 0;
	}
	if (fieldname === "credit_note") filters.is_return = 1;
	if (fieldname === "refund_payment_entry") {
		delete filters.customer;
		filters.party_type = "Customer";
		filters.party = frm.doc.customer;
	}
	return { filters };
}

async function clear_return_source_context(frm, clear_origin = false) {
	frm._resetting_return_context = true;
	try {
		const values = Object.fromEntries(
			[
				"delivery_note",
				"sales_order",
				"sales_invoice",
				"source_stock_entry",
				"delivery_order",
				"transport_demand",
				"delivery_trip",
				"proof_of_delivery",
				"delivery_address",
				"pickup_address",
				"rejecting_warehouse",
				"return_remarks",
				"custody",
				"responsible_party",
				"physical_resolution",
				"commercial_resolution",
				"return_stock_document",
				"credit_note",
				"replacement_sales_order",
				"replacement_delivery_reference",
				"refund_payment_entry",
				"no_further_action_remarks",
				"resolved_by",
				"resolved_on",
			].map((field) => [field, null])
		);
		if (clear_origin) {
			Object.assign(values, {
				customer: null,
				source_warehouse: null,
				delivery_method: null,
				transport_arranged_by: null,
			});
		}
		Object.assign(values, {
			return_source: "Manual",
			status: "Draft",
			expected_return_qty: 0,
			returned_qty: 0,
			diverted_qty: 0,
			return_difference_qty: 0,
			no_further_action: 0,
		});
		for (const table of [
			"items",
			"source_documents",
			"return_documents",
			"return_reasons",
			"custody_events",
		])
			frm.clear_table(table);
		await frm.set_value(values);
		frm._return_request_customer = frm.doc.customer;
		frm.refresh_fields();
	} finally {
		frm._resetting_return_context = false;
	}
}

function add_multi_source_return_actions(frm) {
	for (const field of [
		"commercial_resolution",
		"no_further_action",
		"no_further_action_remarks",
		"resolved_by",
		"resolved_on",
	])
		frm.toggle_display(field, false);
	if (
		frm.doc.return_context === "Depot" &&
		frm.doc.docstatus === 1 &&
		frm.doc.transport_arranged_by === "Company" &&
		frm.perm?.[0]?.write &&
		!["Closed", "Resolved", "Cancelled"].includes(frm.doc.status)
	) {
		frm.add_custom_button(
			__("Plan Depot Pickup"),
			async () => {
				const { message: names } = await frappe.call({
					method: "vuna_transport.services.demand.transport_demand_service.create_transport_demands",
					args: { source_doctype: "Return Request", source_name: frm.doc.name },
					freeze: true,
				});
				if (names?.length === 1) frappe.set_route("Form", "Transport Demand", names[0]);
				else if (names?.length)
					frappe.set_route("List", "Transport Demand", { name: ["in", names] });
			},
			__("Create")
		);
	}
}

function update_return_source_notice(frm) {
	frm.set_intro?.(
		frm.doc.docstatus === 0 && (frm.doc.source_documents || []).length > 1
			? __(
					"Create one return document per source, inspect each receipt, then resolve each source separately."
			  )
			: "",
		"blue"
	);
}

function update_return_entry_controls(frm) {
	const manual =
		frm.doc.docstatus === 0 && !frm.doc.proof_of_delivery && !frm.doc.shipment_diversion;
	frm.toggle_display("get_items", manual);
	// Reset per-form grid flags when moving between submitted/proof-linked
	// requests and manual drafts. Permissions still govern grid editability.
	frm.set_df_property?.("source_documents", "read_only", !manual);
	const sources = frm.fields_dict?.source_documents?.grid;
	if (sources) {
		sources.cannot_add_rows = !manual;
		sources.cannot_delete_rows = !manual;
		sources.refresh();
	}
	const items = frm.fields_dict?.items?.grid;
	if (items) {
		items.cannot_add_rows = true;
		items.refresh();
	}
}

function update_goods_location_control(frm) {
	const visible = !!frm.doc.proof_of_delivery;
	const editable =
		visible &&
		frm.doc.return_context !== "Depot" &&
		frm.doc.docstatus !== 2 &&
		!["Closed", "Cancelled", "Resolved"].includes(frm.doc.status) &&
		!frm.doc.shipment_diversion &&
		(frm.doc.__onload?.goods_location_editable ?? frm.doc.docstatus === 0);
	frm.toggle_display("custody", visible);
	frm.toggle_reqd?.("custody", editable);
	frm.set_df_property?.("custody", "read_only", !editable);
}

async function set_default_return_warehouse(frm) {
	if (!frm.is_new() || !frm.doc.company || frm.doc.return_warehouse) return;
	const company = frm.doc.company;
	const warehouse = await frappe.db.get_single_value(
		"Transport Settings",
		"default_return_warehouse"
	);
	if (!warehouse) return;
	const { message: details } = await frappe.db.get_value("Warehouse", warehouse, [
		"company",
		"disabled",
		"is_group",
		"warehouse_type",
	]);
	if (
		frm.is_new() &&
		frm.doc.company === company &&
		!frm.doc.return_warehouse &&
		details?.company === company &&
		!details.disabled &&
		!details.is_group &&
		details.warehouse_type !== "Transit"
	)
		await frm.set_value("return_warehouse", warehouse);
}

frappe.ui.form.on("Return Request Source", {
	source_documents_add(frm, cdt, cdn) {
		update_return_entry_controls(frm);
		update_return_source_notice(frm);
		frappe.model.set_value(
			cdt,
			cdn,
			"document_type",
			frm.doc.return_context === "Depot" ? "Stock Entry" : "Delivery Note"
		);
	},
	source_documents_remove(frm) {
		update_return_entry_controls(frm);
		update_return_source_notice(frm);
	},
	document_type(frm, cdt, cdn) {
		update_return_entry_controls(frm);
		frappe.model.set_value(cdt, cdn, {
			source_document: null,
			posting_date: null,
			customer: null,
			pickup_warehouse: null,
			shipping_address: null,
			pickup_address: null,
		});
	},
	async source_document(frm, cdt, cdn) {
		update_return_entry_controls(frm);
		const row = frappe.get_doc(cdt, cdn);
		const reference = row.source_document;
		const kind = row.document_type;
		const customer = frm.doc.customer;
		const company = frm.doc.company;
		await frappe.model.set_value(cdt, cdn, {
			posting_date: null,
			customer: null,
			pickup_warehouse: null,
			shipping_address: null,
			pickup_address: null,
		});
		if (!reference || !customer || !company || frm.doc.return_context === "Depot") return;
		const { message } = await frappe.call({
			type: "GET",
			method: "vuna_transport.services.execution.return_pickup_address_service.get_source_pickup_details",
			args: { document_type: kind, source_document: reference, customer, company },
		});
		if (
			row.source_document === reference &&
			row.document_type === kind &&
			frm.doc.customer === customer &&
			frm.doc.company === company &&
			frm.doc.return_context !== "Depot"
		)
			await frappe.model.set_value(cdt, cdn, {
				...message,
				pickup_address: row.pickup_address || message.pickup_address,
			});
	},
});

function return_uom_source(row) {
	if (row.delivery_note_item) return ["Delivery Note Item", row.delivery_note_item];
	if (row.sales_invoice_item) return ["Sales Invoice Item", row.sales_invoice_item];
	if (row.source_pod_item) return ["Proof of Delivery Item", row.source_pod_item];
	return ["Stock Entry Detail", row.stock_entry_detail];
}

frappe.ui.form.on("Return Request Item", {
	async uom(frm, cdt, cdn) {
		const row = frappe.get_doc(cdt, cdn);
		if (frm.doc.docstatus !== 0 || row._changing_return_uom || !row.uom) return;
		const sources = return_uom_source(row);
		if (!sources[1]) return;
		const previous = row._return_uom;
		const oldFactor = flt(row.conversion_factor) || 1;
		row._changing_return_uom = true;
		try {
			const { message } = await frappe.call({
				method: "vuna_transport.services.execution.return_uom_service.get_return_uom_details",
				args: { source_doctype: sources[0], source_row: sources[1], uom: row.uom },
				freeze: true,
			});
			const ratio = oldFactor / message.conversion_factor;
			await frappe.model.set_value(cdt, cdn, {
				conversion_factor: message.conversion_factor,
				stock_uom: message.stock_uom,
				requested_return_qty: flt(row.requested_return_qty) * ratio,
				delivered_qty: flt(row.delivered_qty) * ratio,
				remaining_qty: flt(row.remaining_qty) * ratio,
			});
			row._return_uom = row.uom;
		} catch (error) {
			await frappe.model.set_value(cdt, cdn, "uom", previous || "");
			throw error;
		} finally {
			row._changing_return_uom = false;
		}
	},
	requested_return_qty(frm, cdt, cdn) {
		const row = frappe.get_doc(cdt, cdn);
		frappe.model.set_value(
			cdt,
			cdn,
			"remaining_qty",
			Math.max(flt(row.requested_return_qty) - flt(row.received_qty), 0)
		);
	},
});

function transition(frm, action) {
	frappe.call({
		method: "vuna_transport.services.execution.return_service.transition_return_request",
		args: { return_request: frm.doc.name, action },
		freeze: true,
		callback: () => frm.reload_doc(),
	});
}

function prepare_return_stock_document(frm) {
	frappe.call({
		method: "vuna_transport.services.execution.return_service.create_return_stock_document",
		args: { return_request: frm.doc.name },
		freeze: true,
		callback: (response) => {
			const target = response.message;
			if (target) {
				frappe.set_route("Form", target.doctype || "Delivery Note", target.name || target);
			}
		},
	});
}
