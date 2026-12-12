"""Inspection decisions and stock movements have independent lifecycles."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import frappe

from vuna_transport.services.execution import inspection_transfer_service as service


class Doc(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


class TestInspectionTransfers(TestCase):
	def setUp(self):
		self.accepted = frappe._dict(
			name="A",
			item_code="MILK",
			inspection_qty=100,
			result="Accepted",
			stock_uom="Litre",
			target_warehouse="Sales",
			batch_no="B1",
			serial_no="",
		)
		self.rejected = frappe._dict(
			name="R",
			item_code="MILK",
			inspection_qty=20,
			result="Rejected",
			stock_uom="Litre",
			target_warehouse="Rejected",
			batch_no="B1",
			serial_no="",
		)
		self.inspection = Doc(
			name="RI",
			docstatus=1,
			company="Company",
			source_warehouse="Returns",
			results=[self.accepted, self.rejected],
			stock_entry=None,
			return_request="RR",
		)
		self.docs = {"RI": self.inspection}
		for target, kwargs in [
			("_lock", {}),
			("_movements", {"return_value": []}),
			("require_document_permission", {}),
			("require_doctype_permission", {}),
			("_validate_destination", {}),
		]:
			mock = self.enterContext(patch.object(service, target, **kwargs))
			setattr(self, target + "_mock", mock)
		self.enterContext(
			patch.object(service.frappe, "get_doc", side_effect=lambda kind, name, **kwargs: self.docs[name])
		)
		self.enterContext(
			patch.object(
				service.frappe,
				"throw",
				side_effect=lambda message: (_ for _ in ()).throw(ValueError(message)),
			)
		)

	def row(self, qty=30, target="Sales", result="A", inspection="RI", **values):
		return frappe._dict(
			{
				"vuna_return_inspection": inspection,
				"vuna_return_inspection_result": result,
				"item_code": "MILK",
				"s_warehouse": "Returns",
				"t_warehouse": target,
				"qty": qty,
				"transfer_qty": qty,
				"uom": "Litre",
				"stock_uom": "Litre",
				"conversion_factor": 1,
				"batch_no": "B1",
				"serial_no": "",
				**values,
			}
		)

	def entry(self, rows, **values):
		return Doc(
			name="SE",
			company="Company",
			purpose="Material Transfer",
			items=rows,
			vuna_inspection_transfer=1,
			get_doc_before_save=lambda: None,
			**values,
		)

	def movement(self, qty, result="A", status=0, **values):
		return frappe._dict(
			inspection="RI",
			result_row=result,
			transfer_qty=qty,
			docstatus=status,
			stock_entry="OTHER",
			**values,
		)

	def test_partial_transfers_and_two_destinations_share_one_inspected_allowance(self):
		service.validate_transfer(self.entry([self.row(30, "Tea"), self.row(70, "Sales")]))
		with self.assertRaisesRegex(ValueError, "exceeds"):
			service.validate_transfer(self.entry([self.row(30, "Tea"), self.row(71)]))

	def test_drafts_reserve_without_counting_as_transferred(self):
		rows = service._balances(self.inspection, [self.movement(30), self.movement(40, status=1)])
		self.assertEqual(
			(rows[0].reserved, rows[0].transferred, rows[0].pending, rows[0].available), (30, 40, 60, 30)
		)
		self.assertEqual(rows[1].available, 20)

	def test_accepted_and_rejected_transfers_can_happen_separately(self):
		self._movements_mock.return_value = [self.movement(100, status=1)]
		rows = service.get_transfer_items(["RI"], "Rejected")
		self.assertEqual(len(rows), 1)
		self.assertEqual((rows[0]["vuna_return_inspection_result"], rows[0]["qty"]), ("R", 20))
		self.assertFalse(service.is_disposed(self.inspection))
		self._movements_mock.return_value.append(self.movement(20, "R", status=1))
		self.assertTrue(service.is_disposed(self.inspection))

	def test_multiple_inspections_can_be_loaded_into_one_transfer(self):
		self.docs["RI2"] = Doc(**{**vars(self.inspection), "name": "RI2"})
		rows = service.get_transfer_items(["RI", "RI2"], "Accepted")
		self.assertEqual({row["vuna_return_inspection"] for row in rows}, {"RI", "RI2"})
		service.validate_transfer(self.entry([self.row(30), self.row(40, inspection="RI2")]))

	def test_other_drafts_and_submitted_entries_limit_remaining_quantity(self):
		self._movements_mock.return_value = [self.movement(50), self.movement(40, status=1)]
		service.validate_transfer(self.entry([self.row(10)]))
		with self.assertRaisesRegex(ValueError, "exceeds"):
			service.validate_transfer(self.entry([self.row(11)]))
		self._movements_mock.assert_called_with(["RI"], exclude="SE", lock=True)

	def test_current_draft_is_excluded_so_it_can_be_edited(self):
		self.docs["SE"] = self.entry([], docstatus=0)
		service.get_transfer_items(["RI"], stock_entry="SE")
		self._movements_mock.assert_called_once_with(["RI"], exclude="SE", lock=True)

	def test_legacy_draft_or_submitted_transfer_cannot_be_issued_again(self):
		self.inspection.stock_entry = "LEGACY"
		for status in (0, 1):
			with (
				self.subTest(status=status),
				patch.object(service.frappe.db, "get_value", return_value=status),
			):
				self.assertEqual(service.get_transfer_items(["RI"]), [])
		with patch.object(service.frappe.db, "get_value", return_value=2):
			self.assertEqual(service.get_transfer_items(["RI"])[0]["qty"], 100)

	def test_cancellation_and_deletion_release_only_the_reversed_quantity(self):
		self.assertEqual(service._balances(self.inspection, [self.movement(40, status=1)])[0].available, 60)
		self.assertEqual(service._balances(self.inspection, [])[0].available, 100)

	def test_active_stock_transfers_guard_inspection_cancellation(self):
		self._movements_mock.return_value = [self.movement(30)]
		with self.assertRaisesRegex(ValueError, "Cancel or delete"):
			service.guard_inspection_cancellation(self.inspection)
		self._movements_mock.return_value = []
		service.guard_inspection_cancellation(self.inspection)

	def test_item_warehouse_uom_batch_and_unrelated_rows_are_rejected(self):
		for values in [
			{"item_code": "OTHER"},
			{"s_warehouse": "Other"},
			{"stock_uom": "Carton"},
			{"batch_no": "B2"},
			{"vuna_return_inspection_result": "OTHER"},
			{"vuna_return_inspection": None},
		]:
			with self.subTest(values=values), self.assertRaises(ValueError):
				service.validate_transfer(self.entry([self.row(**values)]))

	def test_draft_cancelled_and_cross_company_inspections_are_rejected(self):
		for values in [{"docstatus": 0}, {"docstatus": 2}, {"company": "Other"}]:
			self.docs["RI"] = Doc(**{**vars(self.inspection), **values})
			with self.subTest(values=values), self.assertRaises(ValueError):
				service.validate_transfer(self.entry([self.row()]))

	def test_quantities_are_positive_finite_and_use_valid_conversion(self):
		for values in [
			{"qty": 0},
			{"transfer_qty": -1},
			{"transfer_qty": float("nan")},
			{"conversion_factor": float("inf")},
			{"qty": 5, "transfer_qty": 30},
			{"conversion_factor": 2, "qty": 15},
		]:
			with self.subTest(values=values), self.assertRaises(ValueError):
				service.validate_transfer(self.entry([self.row(**values)]))

	def test_serials_belong_to_this_result_not_the_whole_receipt_bundle(self):
		self.accepted.serial_no, self.accepted.serial_and_batch_bundle = "S1\nS2", "SOURCE-BUNDLE"
		self.accepted.inspection_qty = 2
		service.validate_transfer(self.entry([self.row(1, serial_no="S1")]))
		for serials in ("S3", "", "S1\nS1"):
			with self.subTest(serials=serials), self.assertRaises(ValueError):
				service.validate_transfer(self.entry([self.row(1, serial_no=serials)]))
		self._movements_mock.return_value = [self.movement(1, serial_no="S1")]
		with self.assertRaisesRegex(ValueError, "already reserved"):
			service.validate_transfer(self.entry([self.row(1, serial_no="S1")]))
		service.validate_transfer(self.entry([self.row(1, serial_no="S2")]))

	def test_reference_stripping_and_transit_transfers_are_rejected(self):
		entry = self.entry([self.row()], add_to_transit=1)
		with self.assertRaises(ValueError):
			service.validate_transfer(entry)
		entry = self.entry([], docstatus=0)
		entry.vuna_inspection_transfer = 0
		entry.get_doc_before_save = lambda: Doc(vuna_inspection_transfer=1, items=[self.row()])
		with self.assertRaisesRegex(ValueError, "cannot be removed"):
			service.validate_transfer(entry)

	def test_picker_rejects_cross_company_inspections_and_malformed_inputs(self):
		self.docs["RI2"] = Doc(**{**vars(self.inspection), "name": "RI2", "company": "Other"})
		for names, result in [(["RI", "RI2"], None), ([], None), ([{}], None), (["RI"], "Other")]:
			with self.subTest(names=names, result=result), self.assertRaises(ValueError):
				service.get_transfer_items(names, result)

	def test_progress_advances_only_for_posted_quantities_and_reopens_on_reversal(self):
		with (
			patch.object(service.frappe.db, "set_value") as update,
			patch(
				"vuna_transport.services.execution.return_service.recalculate_return_request"
			) as recalculate,
		):
			for movements, expected in [
				([self.movement(30)], "Pending Transfer"),
				([self.movement(30, status=1)], "Partially Transferred"),
				([self.movement(100, status=1), self.movement(20, "R", status=1)], "Transferred"),
				([self.movement(100, status=1)], "Partially Transferred"),
				([], "Pending Transfer"),
			]:
				self._movements_mock.return_value = movements
				service.refresh_progress(self.inspection)
				self.assertEqual(update.call_args.args, ("Return Inspection", "RI", "status", expected))
				balance = service._balances(self.inspection, movements)[0]
				self.assertEqual(self.accepted.transferred_stock_qty, balance.transferred)
				self.assertEqual(self.accepted.reserved_stock_qty, balance.reserved)
				self.assertEqual(self.accepted.pending_transfer_stock_qty, balance.pending)
				self.assertEqual(self.accepted.available_transfer_stock_qty, balance.available)
				self.assertEqual(self.accepted.transferred_percentage, balance.transferred)
				update.assert_any_call(
					"Return Inspection Result",
					"A",
					{
						"transferred_stock_qty": balance.transferred,
						"reserved_stock_qty": balance.reserved,
						"pending_transfer_stock_qty": balance.pending,
						"available_transfer_stock_qty": balance.available,
						"transferred_percentage": balance.transferred,
					},
					update_modified=False,
				)
				recalculate.assert_called_with("RR")

	def test_outward_bundle_must_belong_to_this_item_warehouse_and_voucher(self):
		self.accepted.serial_no, self.accepted.inspection_qty = "S1", 1
		bundle = Doc(
			item_code="MILK",
			company="Company",
			warehouse="Returns",
			type_of_transaction="Outward",
			voucher_type="Stock Entry",
			voucher_no="SE",
			entries=[frappe._dict(batch_no="B1", serial_no="S1", qty=-1)],
		)
		self.docs["BUNDLE"] = bundle
		service.validate_transfer(self.entry([self.row(1, serial_and_batch_bundle="BUNDLE")]))
		for key, value in [
			("voucher_no", "OTHER"),
			("item_code", "OTHER"),
			("warehouse", "OTHER"),
			("type_of_transaction", "Inward"),
		]:
			with self.subTest(key=key), patch.object(bundle, key, value), self.assertRaises(ValueError):
				service.validate_transfer(self.entry([self.row(1, serial_and_batch_bundle="BUNDLE")]))

	def test_progress_is_read_only_and_filters_inaccessible_document_links(self):
		self._movements_mock.return_value = [self.movement(30)]
		self.accepted.update(
			reserved_stock_qty=30,
			transferred_stock_qty=40,
			pending_transfer_stock_qty=60,
			available_transfer_stock_qty=30,
			transferred_percentage=40,
		)
		with (
			patch.object(service.frappe, "has_permission", return_value=False),
			patch.object(service.frappe.db, "set_value") as update,
		):
			progress = service.get_progress("RI")
			self.assertEqual(progress["entries"], [])
			self.assertEqual(progress["rows"][0].reserved, 30)
			self.assertNotIn("used_serials", progress["rows"][0])
			self.assertEqual(progress["rows"][0].transferred, 40)
			self.assertEqual(progress["rows"][0].percentage, 40)
			update.assert_not_called()
			self.require_document_permission_mock.assert_called_with(self.inspection, "read")

	def test_grouped_progress_weights_quantities_and_keeps_uoms_and_outcomes_separate(self):
		base = dict(item_code="MILK", stock_uom="Litre", result="Accepted", reserved=0, pending=0)
		rows = [
			frappe._dict(base, inspected=100, transferred=25),
			frappe._dict(base, inspected=25, transferred=0),
			frappe._dict({**base, "result": "Rejected"}, inspected=20, transferred=20),
			frappe._dict({**base, "stock_uom": "Pcs"}, inspected=10, transferred=5),
		]
		groups = service._progress_groups(rows)
		self.assertEqual(len(groups), 3)
		self.assertEqual([row.percentage for row in groups], [20, 100, 50])

	def test_stock_entry_events_refresh_legacy_parent_backlinks_without_item_lineage(self):
		with (
			patch.object(service.frappe, "get_all", return_value=["RI"]) as legacy,
			patch.object(service, "refresh_progress") as refresh,
		):
			service.sync_transfer(self.entry([]))
			legacy.assert_called_once_with("Return Inspection", filters={"stock_entry": "SE"}, pluck="name")
			refresh.assert_called_once_with(self.inspection)
			self._lock_mock.assert_called_with(["RI"])

	def test_permission_failure_stops_picker_before_exposing_rows(self):
		self.require_document_permission_mock.side_effect = PermissionError
		with self.assertRaises(PermissionError):
			service.get_transfer_items(["RI"])
		self.require_doctype_permission_mock.assert_called_once_with("Stock Entry", "create")
