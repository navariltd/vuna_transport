"""Source dashboards retain transport outcomes without changing ERPNext status."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import call, patch

import frappe

from vuna_transport.services.planning import source_transport_progress_service as service


class Doc(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


class TestSourceTransportProgress(TestCase):
	def setUp(self):
		self.source = Doc(
			doctype="Sales Order",
			name="SO",
			company="Company",
			docstatus=1,
			status="To Bill",
			vuna_delivery_method=None,
			items=[
				frappe._dict(
					name="SOI",
					idx=1,
					item_code="MILK",
					item_name="Milk",
					qty=20,
					stock_qty=480,
					conversion_factor=24,
					uom="Carton",
				)
			],
		)
		self.graph = {
			"references": {("transport_demand_item", "TDI"): "SOI"},
			"demands": {"TD"},
			"loads": [
				frappe._dict(
					name="LI",
					source_item="SOI",
					document="LOAD",
					docstatus=1,
					allocated_stock_qty=480,
					allocated_quantity=20,
					conversion_factor=24,
					status="Dispatched",
				)
			],
			"notes": [
				frappe._dict(
					name="NI",
					so_detail="SOI",
					document="DN",
					stock_qty=480,
					conversion_factor=24,
					docstatus=1,
					vuna_dispatch_status="Dispatched",
					vuna_delivery_load_order="LI",
				)
			],
			"proofs": [
				frappe._dict(
					delivery_note_item="NI",
					document="POD",
					delivered_qty=14,
					rejected_qty=6,
					conversion_factor=24,
				)
			],
			"trips": [],
		}
		self.enterContext(
			patch(
				"vuna_transport.services.demand.source_policy_service.get_source_policy",
				return_value=frappe._dict(enabled=True),
			)
		)
		self.eligibility = self.enterContext(
			patch.object(service, "item_requires_transport", return_value=True)
		)

	def test_proof_quantities_are_converted_once_and_later_returns_do_not_erase_delivery(self):
		self.source.items[0].delivered_qty = 10
		result = service.build_snapshot(self.source, self.graph)
		self.assertEqual(result["planning_status"], "Fully Bundled")
		self.assertEqual(result["execution_status"], "Partially Delivered")
		self.assertEqual(result["metrics"]["accepted"]["percentage"], 70)
		row = result["rows"][0]
		self.assertEqual(
			(row["required"], row["accepted"], row["rejected"], row["outstanding"]), (480, 336, 144, 144)
		)
		self.assertEqual(row["uom"], "Carton")

	def test_removing_the_proof_reopens_acceptance_without_erasing_dispatch(self):
		self.graph["proofs"] = []
		result = service.build_snapshot(self.source, self.graph)
		self.assertEqual(result["execution_status"], "Dispatched")
		self.assertEqual(result["rows"][0]["accepted"], 0)
		self.assertEqual(result["rows"][0]["outstanding"], 480)

	def test_delivery_in_pieces_is_reported_in_the_ordered_carton_uom(self):
		self.graph["notes"][0].conversion_factor = 1
		self.graph["proofs"][0].update(conversion_factor=1, delivered_qty=336, rejected_qty=144)
		row = service.build_snapshot(self.source, self.graph)["rows"][0]
		self.assertEqual(row["accepted"] / row["conversion_factor"], 14)
		self.assertEqual(row["rejected"] / row["conversion_factor"], 6)

	def test_completed_deliveries_without_a_trip_need_an_explicit_non_trip_method(self):
		self.graph["proofs"] = []
		self.graph["loads"][0].status = "Completed"
		self.graph["loads"][0].delivery_method = "Direct"
		for requirement, expected in ((None, 0), (1, 0), (0, 480)):
			with (
				self.subTest(requirement=requirement),
				patch.object(service.frappe.db, "get_value", return_value=requirement),
			):
				self.assertEqual(
					service.build_snapshot(self.source, self.graph)["rows"][0]["accepted"], expected
				)

	def test_duplicate_evidence_for_the_same_note_item_is_not_added_twice(self):
		self.graph["proofs"].append(
			frappe._dict(delivery_note_item="NI", delivered_qty=20, rejected_qty=0, conversion_factor=24)
		)
		result = service.build_snapshot(self.source, self.graph)
		self.assertEqual(result["rows"][0]["accepted"], 336)

	def test_drafts_reserve_but_do_not_count_as_confirmed_bundling(self):
		self.graph["loads"][0].docstatus = 0
		self.graph["notes"] = []
		self.graph["proofs"] = []
		result = service.build_snapshot(self.source, self.graph)
		self.assertEqual(result["planning_status"], "Reserved in Drafts")
		self.assertEqual(result["rows"][0]["reserved"], 480)
		self.assertEqual(result["metrics"]["bundled"]["percentage"], 0)

	def test_nontransport_items_are_excluded_but_existing_execution_remains_visible_after_opt_out(self):
		self.source.items.append(frappe._dict(name="SERVICE", item_code="SERVICE", idx=2))
		self.eligibility.return_value = False
		result = service.build_snapshot(self.source, self.graph)
		self.assertEqual([row["source_item"] for row in result["rows"]], ["SOI"])
		self.source.items[1].update(
			item_name="Delivery Fee", qty=1, stock_qty=1, conversion_factor=1, uom="Nos"
		)
		self.graph["notes"].append(
			frappe._dict(
				name="FEE-NI",
				so_detail="SERVICE",
				document="DN",
				docstatus=1,
				vuna_dispatch_status="Dispatched",
			)
		)
		self.graph["proofs"].append(
			frappe._dict(delivery_note_item="FEE-NI", delivered_qty=1, rejected_qty=0, conversion_factor=1)
		)
		self.assertEqual(
			[row["source_item"] for row in service.build_snapshot(self.source, self.graph)["rows"]], ["SOI"]
		)

	def test_mixed_units_use_line_coverage_not_a_sum_of_unlike_quantities(self):
		rows = [
			dict(required=1000, reserved=0, bundled=1000, dispatched=1000, accepted=1000, rejected=0),
			dict(required=10, reserved=0, bundled=5, dispatched=0, accepted=0, rejected=0),
		]
		result = service.summarize(rows)
		self.assertEqual(result["metrics"]["bundled"]["percentage"], 75)
		self.assertEqual(result["metrics"]["accepted"]["percentage"], 50)
		self.assertEqual(result["planning_status"], "Partially Bundled")
		self.assertEqual(result["execution_status"], "Partially Delivered")

	def test_repeat_deliveries_do_not_exceed_100_percent_or_produce_negative_outstanding(self):
		self.graph["notes"].append(
			frappe._dict(
				name="NI2",
				so_detail="SOI",
				document="DN2",
				stock_qty=192,
				conversion_factor=24,
				docstatus=1,
				vuna_dispatch_status="Dispatched",
			)
		)
		self.graph["proofs"].append(
			frappe._dict(delivery_note_item="NI2", delivered_qty=8, rejected_qty=0, conversion_factor=24)
		)
		row = service.build_snapshot(self.source, self.graph)
		self.assertEqual(row["metrics"]["accepted"]["percentage"], 100)
		self.assertEqual(row["rows"][0]["outstanding"], 0)

	def test_backend_events_persist_progress_and_publish_only_when_values_change(self):
		with (
			patch.object(service.frappe, "get_meta") as meta,
			patch.object(service.frappe, "get_doc", return_value=self.source),
			patch.object(service, "_graph", return_value=self.graph),
			patch.object(service.frappe.db, "set_value") as write,
			patch.object(service.frappe, "publish_realtime") as publish,
		):
			meta.return_value.has_field.return_value = True
			service.refresh_sales_order("SO")
			self.assertFalse(write.call_args.kwargs["update_modified"])
			values = write.call_args.args[2]
			self.assertEqual(values["vuna_transport_execution_status"], "Partially Delivered")
			self.assertNotIn("status", values)
			self.assertNotIn("per_delivered", values)
			self.assertNotIn("per_billed", values)
			setattr(self.source, service.DATA_FIELD, values[service.DATA_FIELD])
			service.refresh_sales_order("SO")
			write.assert_called_once()
			publish.assert_called_once_with(
				"vuna_transport_progress",
				{"sales_order": "SO"},
				doctype="Sales Order",
				docname="SO",
				after_commit=True,
			)

	def test_read_endpoint_requires_source_permission_and_never_recalculates_or_writes(self):
		setattr(
			self.source, service.DATA_FIELD, frappe.as_json(service.build_snapshot(self.source, self.graph))
		)
		with (
			patch.object(service.frappe, "get_doc", return_value=self.source),
			patch.object(service, "require_document_permission") as permission,
			patch.object(service, "_graph", return_value=self.graph),
			patch.object(service, "_visible_movements", return_value=[]),
			patch.object(service, "refresh_sales_order") as refresh,
			patch.object(service.frappe.db, "set_value") as write,
		):
			result = service.get_sales_order_progress("SO")
			self.assertEqual(result["snapshot"]["metrics"]["accepted"]["percentage"], 70)
			permission.assert_called_once_with(self.source, "read")
			refresh.assert_not_called()
			write.assert_not_called()
			permission.side_effect = frappe.PermissionError
			with self.assertRaises(frappe.PermissionError):
				service.get_sales_order_progress("SO")

	def test_related_documents_are_filtered_by_company_and_document_permission(self):
		self.graph["loads"][0].active_vehicle_allocation = None
		with (
			patch.object(
				service.frappe,
				"has_permission",
				side_effect=lambda kind, *args, **kwargs: kind == "Transport Demand"
				and kwargs.get("doc") != "HIDDEN",
			),
			patch.object(
				service.frappe,
				"get_list",
				return_value=[
					frappe._dict(name="TD", docstatus=1, status="Open"),
					frappe._dict(name="HIDDEN", docstatus=1, status="Open"),
				],
			) as listing,
		):
			result = service._visible_movements(self.source, self.graph)
			self.assertEqual(result, [{"doctype": "Transport Demand", "name": "TD", "status": "Open"}])
			self.assertEqual(listing.call_args.kwargs["filters"]["company"], "Company")

	def test_changing_load_membership_updates_both_old_and_new_source_orders(self):
		load = Doc(
			doctype="Transport Load",
			delivery_orders=[frappe._dict(transport_demand_item="NEW")],
			get_doc_before_save=lambda: Doc(
				doctype="Transport Load", delivery_orders=[frappe._dict(transport_demand_item="OLD")]
			),
		)

		def lookup(kind, **kwargs):
			if kind == "Transport Demand":
				return []
			if kind == "Transport Demand Item":
				return kwargs["filters"]["name"][1]
			return ["SO-" + value for value in kwargs["filters"]["name"][1]]

		with (
			patch.object(service.frappe, "get_meta") as meta,
			patch.object(service.frappe, "get_all", side_effect=lookup),
			patch.object(service.frappe.db, "exists", return_value=True),
			patch.object(service, "refresh_sales_order") as refresh,
		):
			meta.return_value.has_field.return_value = True
			service.sync_document(load)
			self.assertEqual(refresh.call_args_list, [call("SO-NEW"), call("SO-OLD")])

	def test_dashboard_fields_are_optional_and_saved_summaries_are_not_copied_to_new_orders(self):
		from vuna_transport.install import ensure_sales_order_transport_progress

		with patch("frappe.custom.doctype.custom_field.custom_field.create_custom_fields") as create:
			ensure_sales_order_transport_progress()
		fields = {row["fieldname"]: row for row in create.call_args.args[0]["Sales Order"]}
		self.assertEqual(fields["vuna_transport_progress_tab"]["insert_after"], "connections_tab")
		for name in (service.DATA_FIELD, "vuna_transport_planning_status", "vuna_transport_execution_status"):
			self.assertEqual(fields[name]["no_copy"], 1)
			self.assertEqual(fields[name]["read_only"], 1)
			self.assertEqual(fields[name]["allow_on_submit"], 1)
		self.assertTrue(all(not row.get("reqd") for row in fields.values()))
