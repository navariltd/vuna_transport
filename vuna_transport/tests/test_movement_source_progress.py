"""Collection, arrival and disposition remain separate, stock-unit milestones."""

from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from vuna_transport.services.planning import movement_source_progress_service as service
from vuna_transport.services.planning import source_transport_progress_service as progress
from vuna_transport.tests.test_source_transport_progress import Doc


class TestMovementSourceProgress(TestCase):
	def setUp(self):
		self.source = Doc(
			doctype="Material Request",
			name="SOURCE",
			company="Company",
			supplier="Supplier",
			docstatus=1,
			status="Submitted",
			material_request_type="Material Transfer",
			vuna_delivery_method=None,
			items=[
				frappe._dict(
					name="ROW",
					idx=1,
					item_code="MILK",
					item_name="Milk",
					uom="Carton",
					stock_uom="Pcs",
					conversion_factor=24,
					stock_qty=240,
					requested_return_qty=10,
					warehouse="Destination",
					received_qty=5,
				)
			],
		)
		self.data = {"refs": {"TDI": "ROW"}, "loads": [], "tasks": [], "proofs": [], "groups": {}}
		self.enterContext(
			patch(
				"vuna_transport.services.demand.source_policy_service.get_source_policy",
				return_value=frappe._dict(enabled=True),
			)
		)

	def stock(self, **values):
		return frappe._dict(
			name="SED",
			material_request_item="ROW",
			outgoing_request_item=None,
			document="SE",
			docstatus=1,
			add_to_transit=1,
			t_warehouse="Transit",
			transfer_qty=240,
			**values,
		)

	def test_transfer_receipt_uses_original_outbound_row_after_material_request_links_are_cleared(self):
		outbound = self.stock()
		receipt = frappe._dict(outbound)
		receipt.update(
			name="RECEIPT",
			material_request_item=None,
			outgoing_request_item="ROW",
			add_to_transit=0,
			t_warehouse="Destination",
			transfer_qty=120,
		)
		with patch.object(service, "_stock_rows", return_value=[outbound, receipt]):
			result = service.build_snapshot(self.source, self.data)
		self.assertEqual(result["metrics"]["sent"]["percentage"], 100)
		self.assertEqual(result["metrics"]["received"]["percentage"], 50)
		self.assertEqual(result["rows"][0]["outstanding"], 120)
		self.assertEqual(result["execution_status"], "Partially Received")

	def test_draft_or_cancelled_transfers_do_not_count_as_receipts(self):
		for status in (0, 2):
			stock = self.stock()
			stock.update(docstatus=status, add_to_transit=0, t_warehouse="Destination")
			with self.subTest(status=status), patch.object(service, "_stock_rows", return_value=[stock]):
				result = service.build_snapshot(self.source, self.data)
				self.assertEqual(result["rows"][0]["received"], 0)

	def test_direct_assignments_reserve_until_the_trip_is_submitted(self):
		self.data["tasks"] = [
			frappe._dict(direct_assignment=1, trip_docstatus=0, transport_demand_item="TDI", stock_qty=240)
		]
		with patch.object(service, "_stock_rows", return_value=[]):
			result = service.build_snapshot(self.source, self.data)
		self.assertEqual(result["rows"][0]["bundled"], 0)
		self.assertEqual(result["rows"][0]["reserved"], 240)

	def test_purchase_collection_is_not_destination_receipt_or_counted_twice_with_its_proof(self):
		self.source.doctype = "Purchase Order"
		self.data["proofs"] = [
			frappe._dict(
				proof_type="Supplier Pickup",
				source_row="ROW",
				transport_trip_task="TASK",
				delivered_qty=10,
				conversion_factor=24,
			)
		]
		receipt = frappe._dict(
			name="PRI",
			purchase_order_item="ROW",
			stock_qty=240,
			received_qty=10,
			rejected_qty=0,
			conversion_factor=24,
			warehouse_type="Transit",
			document="PR",
			docstatus=1,
			vuna_pickup_task="TASK",
			vuna_pickup_transit_warehouse="Transit",
		)
		query = MagicMock()
		for method in ("join", "on", "left_join", "select", "where"):
			getattr(query, method).return_value = query
		query.run.side_effect = [[receipt], []]
		with patch.object(service.frappe.qb, "from_", return_value=query):
			result = service.build_snapshot(self.source, self.data)
		self.assertEqual(result["rows"][0]["collected"], 240)
		self.assertEqual(result["rows"][0]["received"], 0)
		self.assertEqual(result["execution_status"], "Stock In Transit")

	def test_purchase_split_arrivals_use_submitted_receipt_provenance(self):
		self.source.doctype = "Purchase Order"
		receipt = frappe._dict(
			name="PRI",
			purchase_order_item="ROW",
			stock_qty=240,
			received_qty=10,
			rejected_qty=0,
			conversion_factor=24,
			warehouse_type="Transit",
			document="PR",
			docstatus=1,
			vuna_pickup_task="TASK",
			vuna_pickup_transit_warehouse="Transit",
		)
		transfers = [
			frappe._dict(
				document="SE",
				docstatus=status,
				vuna_supplier_receipt_item="PRI",
				vuna_supplier_purchase_receipt=parent,
				transfer_qty=qty,
			)
			for status, parent, qty in ((1, "PR", 48), (1, "PR", 72), (0, "PR", 120), (1, "OTHER", 120))
		]
		query = MagicMock()
		for method in ("join", "on", "left_join", "select", "where"):
			getattr(query, method).return_value = query
		query.run.side_effect = [[receipt], transfers]
		with patch.object(service.frappe.qb, "from_", return_value=query):
			result = service.build_snapshot(self.source, self.data)
		self.assertEqual(result["rows"][0]["received"], 120)
		self.assertEqual(result["metrics"]["received"]["percentage"], 50)

	def test_return_inspection_coverage_uses_actual_receipt_not_requested_quantity(self):
		self.source.doctype = "Return Request"

		def outcomes(source, data, rows):
			rows["ROW"].update(
				collected=240,
				received=120,
				inspection_required=120,
				inspected=120,
				accepted=96,
				rejected=24,
				transferred=48,
				transfer_reserved=72,
			)

		with patch.object(service, "_returns", side_effect=outcomes):
			result = service.build_snapshot(self.source, self.data)
		self.assertEqual(result["metrics"]["received"]["percentage"], 50)
		self.assertEqual(result["metrics"]["inspected"]["percentage"], 100)
		self.assertEqual(result["metrics"]["transferred"]["percentage"], 40)
		self.assertEqual(result["rows"][0]["transfer_reserved"], 72)

	def test_invalid_source_doctype_is_rejected_before_document_lookup(self):
		with patch.object(progress.frappe, "get_doc") as read:
			with self.assertRaises(frappe.ValidationError):
				progress.get_source_progress("User", "Administrator")
		read.assert_not_called()

	def test_generic_dashboard_reads_require_permission_and_never_refresh_or_write(self):
		self.source.doctype = "Return Request"
		setattr(self.source, progress.DATA_FIELD, frappe.as_json({"rows": []}))
		with (
			patch.object(progress.frappe, "get_doc", return_value=self.source),
			patch.object(progress, "require_document_permission") as permission,
			patch.object(service, "graph", return_value=self.data),
			patch.object(service, "related_groups", return_value={}),
			patch.object(progress, "refresh_source") as refresh,
			patch.object(progress.frappe.db, "set_value") as write,
		):
			self.assertEqual(
				progress.get_source_progress("Return Request", "SOURCE")["snapshot"], {"rows": []}
			)
			permission.assert_called_once_with(self.source, "read")
			write.assert_not_called()
			refresh.assert_not_called()
			permission.side_effect = frappe.PermissionError
			with self.assertRaises(frappe.PermissionError):
				progress.get_source_progress("Return Request", "SOURCE")

	def test_original_rejection_matches_exact_source_rows_not_duplicate_item_codes(self):
		self.source.doctype = "Return Request"
		self.source.proof_of_delivery = "POD"
		self.source.custody = "Still With Vehicle"
		self.source.items[0].update(delivery_note_item="DNI1", source_pod_item="PI1", received_qty=0)
		second = frappe._dict(self.source.items[0])
		second.update(name="ROW2", idx=2, delivery_note_item="DNI2", source_pod_item="PI2")
		self.source.items.append(second)
		proof = Doc(
			docstatus=1,
			proof_type="Customer Delivery",
			items=[
				frappe._dict(name="PI1", delivery_note_item="DNI1", rejected_qty=3, conversion_factor=24),
				frappe._dict(name="PI2", delivery_note_item="DNI2", rejected_qty=2, conversion_factor=24),
			],
		)
		query = MagicMock()
		for method in ("join", "on", "select", "where"):
			getattr(query, method).return_value = query
		query.run.return_value = []
		with (
			patch.object(service.frappe, "get_doc", return_value=proof),
			patch.object(service.frappe, "get_all", return_value=[]),
			patch.object(service.frappe.qb, "from_", return_value=query),
		):
			result = service.build_snapshot(self.source, self.data)
		self.assertEqual([row["collected"] for row in result["rows"]], [72, 48])

	def test_extension_keeps_native_connections_fields_in_their_existing_tab(self):
		from vuna_transport.install import ensure_other_source_transport_progress

		with patch("frappe.custom.doctype.custom_field.custom_field.create_custom_fields") as create:
			ensure_other_source_transport_progress()
		fields = {
			next(iter(call.args[0])): next(iter(call.args[0].values())) for call in create.call_args_list
		}
		for kind, anchor in (
			("Return Request", "receipt_outcomes"),
			("Material Request", "connections_tab"),
			("Purchase Order", "connections_tab"),
		):
			self.assertEqual(fields[kind][0]["insert_after"], anchor)
