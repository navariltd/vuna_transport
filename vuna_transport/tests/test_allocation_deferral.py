"""Deferrals are exact source-row reductions, never pooled item-code edits."""

from unittest import TestCase
from unittest.mock import patch

import frappe

from vuna_transport.services.planning import allocation_deferral_service as service
from vuna_transport.tests.test_source_transport_progress import Doc


class TestAllocationDeferral(TestCase):
	def setUp(self):
		self.row = frappe._dict(
			name="ROW",
			parent="LOAD",
			allocated_quantity=20,
			conversion_factor=24,
			uom="Carton",
			item_code="MILK",
			customer="BKN",
			sales_order="SO1",
			precision=lambda field: 6,
		)
		self.other = frappe._dict(self.row)
		self.other.update(name="OTHER", customer="ABC", sales_order="SO2")
		self.load = Doc(
			name="LOAD", movement_type="Customer Delivery", delivery_orders=[self.row, self.other]
		)
		self.note = Doc(
			name="DN",
			docstatus=0,
			is_return=0,
			items=[
				frappe._dict(name="DNI", vuna_delivery_load_order="ROW", qty=20, conversion_factor=24),
				frappe._dict(name="DNI2", vuna_delivery_load_order="OTHER", qty=20, conversion_factor=24),
			],
		)
		self.enterContext(patch.object(service.frappe, "get_cached_value", return_value=0))

	def test_selection_keeps_duplicate_item_codes_separate_by_allocated_row(self):
		selected = service._selection([{"load_item": "ROW", "defer_qty": 5}], [self.load])
		self.assertEqual(selected, {"ROW": 5})
		plans = service._note_plan([self.note], selected, {"ROW": self.row, "OTHER": self.other})
		self.assertEqual(plans, {"DN": {"DNI": 15}})
		self.assertNotIn("DNI2", plans["DN"])

	def test_invalid_duplicate_foreign_or_nonpositive_quantities_are_rejected(self):
		invalid = [
			[],
			[{}],
			[{"load_item": "FOREIGN", "defer_qty": 1}],
			[{"load_item": "ROW", "defer_qty": 1}, {"load_item": "ROW", "defer_qty": 2}],
		]
		invalid += [
			[{"load_item": "ROW", "defer_qty": value}]
			for value in (0, -1, 21, float("nan"), float("inf"), "bad", None)
		]
		for rows in invalid:
			with self.subTest(rows=rows), self.assertRaises(frappe.ValidationError):
				service._selection(rows, [self.load])

	def test_whole_number_uoms_cannot_be_deferred_in_fractions(self):
		with patch.object(service.frappe, "get_cached_value", return_value=1):
			with self.assertRaises(frappe.ValidationError):
				service._selection([{"load_item": "ROW", "defer_qty": 0.5}], [self.load])

	def test_stock_uom_integrality_is_checked_after_conversion(self):
		self.row.stock_uom = "Pcs"
		with patch.object(
			service.frappe, "get_cached_value", side_effect=lambda kind, name, field: name == "Pcs"
		):
			with self.assertRaisesRegex(frappe.ValidationError, "stock UOM"):
				service._selection([{"load_item": "ROW", "defer_qty": 0.1}], [self.load])
			self.assertEqual(
				service._selection([{"load_item": "ROW", "defer_qty": 0.5}], [self.load]), {"ROW": 0.5}
			)

	def test_split_draft_notes_reduce_the_latest_rows_without_double_deferring(self):
		first = Doc(
			name="FIRST",
			docstatus=0,
			is_return=0,
			items=[
				frappe._dict(name="FIRST-ROW", vuna_delivery_load_order="ROW", qty=10, conversion_factor=24)
			],
		)
		second = Doc(
			name="SECOND",
			docstatus=0,
			is_return=0,
			items=[
				frappe._dict(name="SECOND-ROW", vuna_delivery_load_order="ROW", qty=10, conversion_factor=24)
			],
		)
		plans = service._note_plan([first, second], {"ROW": 15}, {"ROW": self.row})
		self.assertEqual(plans, {"SECOND": {"SECOND-ROW": 0}, "FIRST": {"FIRST-ROW": 5}})

	def test_submitted_notes_and_serial_quality_assignments_block_deferral(self):
		with (
			patch.object(service, "_load_block", return_value=None),
			patch.object(service, "has_departed", return_value=False),
		):
			self.note.docstatus = 1
			self.assertIn("submitted", service._row_block(self.load, self.row, [self.note]))
			self.note.docstatus = 0
			for field in ("quality_inspection", "serial_and_batch_bundle", "serial_no"):
				self.note.items[0][field] = "ASSIGNED"
				self.assertIn("Resolve", service._row_block(self.load, self.row, [self.note]))
				self.note.items[0][field] = None
			self.assertIsNone(service._row_block(self.load, self.row, [self.note]))

	def test_existing_note_load_quantity_mismatch_is_not_silently_guessed(self):
		self.note.items[0].qty = 10
		with (
			patch.object(service, "_load_block", return_value=None),
			patch.object(service, "has_departed", return_value=False),
		):
			self.assertIn("do not match", service._row_block(self.load, self.row, [self.note]))

	def test_plan_rejects_stale_review_and_emptying_the_entire_allocation(self):
		with self.assertRaisesRegex(frappe.ValidationError, "changed"):
			service._plan_context(None, [self.load], [self.note], "NEW", [], "OLD")
		with patch.object(service, "_row_block", return_value=None):
			with self.assertRaisesRegex(frappe.ValidationError, "empty the allocation"):
				service._plan_context(
					None,
					[self.load],
					[self.note],
					"STAMP",
					[{"load_item": "ROW", "defer_qty": 20}, {"load_item": "OTHER", "defer_qty": 20}],
					"STAMP",
				)

	def test_preview_is_read_only_and_reports_empty_drafts_before_confirmation(self):
		second_load = Doc(name="OTHERLOAD", movement_type="Customer Delivery", delivery_orders=[self.other])
		self.load.delivery_orders = [self.row]
		self.note.items = [self.note.items[0]]
		with (
			patch.object(
				service, "_context", return_value=(None, [self.load, second_load], [self.note], "STAMP")
			),
			patch.object(service, "_row_block", return_value=None),
			patch.object(service, "require_document_permission"),
			patch.object(service.frappe.db, "set_value") as write,
		):
			result = service.preview_deferral("VA", [{"load_item": "ROW", "defer_qty": 20}], "STAMP")
			self.assertEqual(result["deleted_notes"], ["DN"])
			self.assertEqual(result["cancelled_loads"], ["LOAD"])
			write.assert_not_called()

	def test_post_only_mutation_rolls_back_the_action_when_a_downstream_save_fails(self):
		self.assertEqual(set(frappe.allowed_http_methods_for_whitelisted_func[service.defer_items]), {"POST"})
		with (
			patch.object(service.frappe.db, "savepoint") as start,
			patch.object(service.frappe.db, "rollback") as rollback,
			patch.object(service, "_apply", side_effect=frappe.ValidationError("Later save failed")),
		):
			with self.assertRaises(frappe.ValidationError):
				service.defer_items("VA", [{"load_item": "ROW", "defer_qty": 1}], "STAMP", "Production delay")
			start.assert_called_once_with("allocation_deferral")
			rollback.assert_called_once_with(save_point="allocation_deferral")

	def test_direct_removal_and_reduction_require_action_not_client_document_flags(self):
		old = Doc(items=[frappe._dict(self.note.items[0])])
		self.note.is_new = lambda: False
		self.note.get_doc_before_save = lambda: old
		self.note.flags = frappe._dict(vuna_deferral_note_names=["DN"])
		with patch.object(
			service.frappe.db,
			"get_value",
			side_effect=lambda kind, *args, **kwargs: {
				"Transport Load Item": "LOAD",
				"Transport Load": "VA",
				"Vehicle Allocation": 1,
			}[kind],
		):
			self.note.items[0].qty = 15
			with self.assertRaisesRegex(frappe.ValidationError, "Defer Items"):
				service.guard_delivery_note_edits(self.note)
			self.note.items = []
			with self.assertRaisesRegex(frappe.ValidationError, "Defer Items"):
				service.guard_delivery_note_edits(self.note)
			with service._editing_notes(["DN"]):
				service.guard_delivery_note_edits(self.note)
			self.assertNotIn("DN", frappe.flags.get("vuna_deferral_note_names") or set())

	def test_internal_scope_is_restored_even_on_failure(self):
		original = frappe.flags.get("vuna_deferral_note_names")
		with self.assertRaises(ValueError):
			with service._editing_notes(["DN"]):
				raise ValueError("Failed save")
		self.assertEqual(frappe.flags.get("vuna_deferral_note_names"), original)

	def test_unrelated_edits_and_unallocated_notes_remain_editable(self):
		old = Doc(items=[frappe._dict(self.note.items[0])])
		self.note.is_new = lambda: False
		self.note.get_doc_before_save = lambda: old
		with patch.object(service.frappe.db, "get_value", return_value=None) as lookup:
			service.guard_delivery_note_edits(self.note)
			lookup.assert_not_called()
			self.note.items = []
			service.guard_delivery_note_edits(self.note)
