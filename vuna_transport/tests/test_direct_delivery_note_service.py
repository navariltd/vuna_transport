"""Direct deliveries must not consume another load's reservation silently."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from vuna_transport.services.execution import direct_delivery_note_service as service


class Doc(SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


class TestDirectDeliveryNote(TestCase):
	def setUp(self):
		self.item = frappe._dict(
			name="DNI",
			idx=1,
			against_sales_order="SO",
			so_detail="SOI",
			item_code="F01",
			qty=2,
			uom="Carton",
			stock_uom="Pcs",
			conversion_factor=10,
			warehouse="Store",
			vuna_delivery_load_order=None,
		)
		self.note = Doc(
			name="DN",
			docstatus=0,
			company="Company",
			customer="Customer",
			is_return=0,
			modified="original",
			shipping_address_name="Address",
			items=[self.item],
			vuna_delivery_load=None,
			save=Mock(),
			add_comment=Mock(),
		)
		self.row = frappe._dict(
			name="LI",
			parent="TL",
			source_item="SOI",
			item_code="F01",
			uom="Carton",
			stock_uom="Pcs",
			conversion_factor=10,
			allocated_quantity=10,
			delivery_address="Address",
			source_warehouse="Store",
			transport_demand="TD",
		)
		self.source_item = frappe._dict(
			name="SOI", item_code="F01", qty=10, delivered_qty=2, conversion_factor=10, stock_uom="Pcs"
		)
		self.sources = {"SOI": ("SO", self.source_item)}
		self.enterContext(patch.object(service, "_", side_effect=lambda text: text))
		self.enterContext(
			patch.object(
				service.frappe, "throw", side_effect=lambda message, **kw: self.fail_validation(message)
			)
		)
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))

	@staticmethod
	def fail_validation(message):
		raise ValueError(message)

	def test_exact_match_uses_source_row_destination_warehouse_and_transaction_uom(self):
		result = service.match_rows(self.note, [self.row], {})
		self.assertEqual(result[0]["delivery_note_item"], "DNI")
		self.assertEqual(result[0]["load_item"], "LI")
		for key, value in (
			("source_item", "OTHER-SOI"),
			("item_code", "OTHER"),
			("uom", "Pcs"),
			("stock_uom", "Other"),
			("conversion_factor", 1),
			("delivery_address", "Other Address"),
			("source_warehouse", "Other Store"),
		):
			with self.subTest(field=key):
				changed = frappe._dict(self.row)
				changed[key] = value
				self.assertIsNone(service.match_rows(self.note, [changed], {}))

	def test_duplicate_note_rows_count_cumulatively_and_drafts_already_consume_capacity(self):
		self.assertIsNone(service.match_rows(self.note, [self.row], {"LI": 9}))
		self.assertIsNotNone(service.match_rows(self.note, [self.row], {"LI": 8}))
		self.note.items.append(frappe._dict(self.item, name="DNI-2"))
		self.assertIsNone(service.match_rows(self.note, [self.row], {"LI": 7}))
		self.assertIsNone(
			service.match_rows(self.note, [self.row, frappe._dict(self.row, name="AMBIGUOUS")], {})
		)

	def test_incomplete_or_nonfinite_matching_never_guesses_a_mapping(self):
		for qty in (0, -1, float("inf"), float("nan")):
			with self.subTest(qty=qty):
				self.item.qty = qty
				self.assertIsNone(service.match_rows(self.note, [self.row], {}))
		self.item.qty = 2
		self.note.items.append(frappe._dict(self.item, name="UNRESERVED", so_detail="OTHER-SOI"))
		self.assertIsNone(service.match_rows(self.note, [self.row], {}))

	def test_source_read_checks_exact_order_company_customer_and_excludes_unrelated_rows(self):
		order = Doc(
			name="SO",
			company="Company",
			customer="Customer",
			docstatus=1,
			items=[self.source_item, frappe._dict(name="UNUSED", item_code="OTHER")],
		)
		with patch.object(service.frappe, "get_doc", return_value=order):
			self.assertEqual(set(service._sales_items(self.note)), {"SOI"})
			self.permission.assert_called_with(order, "read")
			order.company = "Other Company"
			with self.assertRaisesRegex(ValueError, "company and customer"):
				service._sales_items(self.note)
			order.company = "Company"
			self.item.so_detail = "UNRELATED"
			with self.assertRaisesRegex(ValueError, "exact Sales Order item"):
				service._sales_items(self.note)

	def guard(self, reserved=60, diversion=0):
		items = [frappe._dict(name="TDI", source_item="SOI")]
		with (
			patch.object(service, "_lock_sales_orders") as lock,
			patch.object(service, "_sales_items", return_value=self.sources) as sources,
			patch.object(service, "_reservation_balances", return_value=({"SOI": reserved}, items)),
			patch.object(service, "_blocking_loads", return_value=[]),
			patch(
				"vuna_transport.services.execution.shipment_diversion_order_service.pending_diversion_stock",
				return_value={"SOI": diversion},
			),
		):
			service.validate_unlinked_submission(self.note)
			lock.assert_called_once_with(self.note)
			if reserved + diversion > service.EPSILON:
				sources.assert_called_once_with(self.note)
			else:
				sources.assert_not_called()

	def test_unreserved_quantities_are_allowed_in_stock_units_even_with_other_reserved_work(self):
		# 80 Pcs outstanding - 60 reserved = 20 Pcs available for direct delivery.
		self.guard()
		self.item.uom, self.item.conversion_factor, self.item.qty = "Pcs", 1, 20
		self.guard()

	def test_overlap_is_blocked_before_posting_with_an_actionable_message(self):
		self.item.qty = 3
		with self.assertRaisesRegex(ValueError, "only 20.0 Pcs is unreserved") as caught:
			self.guard()
		self.assertIn("Link Transport Load", str(caught.exception))
		self.assertIn("Defer Items", str(caught.exception))
		self.note.save.assert_not_called()

	def test_guard_aggregates_duplicate_source_rows_and_respects_diversion_reservations(self):
		self.note.items.append(frappe._dict(self.item, name="DNI-2", qty=1))
		with self.assertRaises(ValueError):
			self.guard()
		self.note.items.pop()
		with self.assertRaises(ValueError):
			self.guard(reserved=50, diversion=20)

	def test_no_reservations_leaves_standard_erpnext_overdelivery_validation_in_charge(self):
		self.item.qty = 100
		self.guard(reserved=0)

	def test_unreserved_submission_adds_no_source_read_permission_or_quantity_rules(self):
		with (
			patch.object(service, "_lock_sales_orders"),
			patch.object(service, "_reservation_balances", return_value=({}, [])),
			patch(
				"vuna_transport.services.execution.shipment_diversion_order_service.pending_diversion_stock",
				return_value={},
			),
			patch.object(service, "_sales_items", side_effect=PermissionError) as sources,
		):
			service.validate_unlinked_submission(self.note)
			sources.assert_not_called()

	def test_returns_linked_notes_and_diversion_notes_keep_their_existing_workflows(self):
		for key, value in (("is_return", 1), ("vuna_delivery_load", "TL"), ("vuna_shipment_diversion", "SD")):
			with self.subTest(key=key), patch.object(service, "_sales_items") as sources:
				setattr(self.note, key, value)
				service.validate_unlinked_submission(self.note)
				sources.assert_not_called()
				setattr(self.note, key, None)

	def test_orphan_item_links_cannot_bypass_the_unlinked_guard(self):
		self.item.vuna_delivery_load_order = "LI"
		with self.assertRaisesRegex(ValueError, "header Transport Load"):
			service.validate_unlinked_submission(self.note)

	def test_balances_subtract_posted_deliveries_but_keep_the_unfulfilled_reservation(self):
		with (
			patch.object(service, "_demand_items", return_value=[frappe._dict(name="DI", source_item="SOI")]),
			patch(
				"vuna_transport.services.planning.transport_load_service.get_committed_quantities",
				return_value={"DI": 100},
			),
			patch(
				"vuna_transport.services.planning.customer_demand_load_service.posted_sales_quantities",
				return_value={"DI": 60},
			),
		):
			balances, _ = service._reservation_balances(self.sources, "Company")
			self.assertEqual(balances["SOI"], 40)

	def test_preview_reports_readable_existing_drafts_instead_of_offering_duplicate_capacity(self):
		other = frappe._dict(name="EXISTING-DRAFT", docstatus=0, vuna_delivery_load_order="LI", qty=10)
		with (
			patch.object(service, "_sales_items", return_value=self.sources),
			patch.object(service, "_candidate_rows", return_value=[self.row]),
			patch.object(service, "_other_notes", return_value=[other]),
			patch.object(service.frappe, "get_list", return_value=["EXISTING-DRAFT"]),
		):
			result = service._options(self.note)
		self.assertEqual(result["loads"], [])
		self.assertEqual(result["existing_drafts"], ["EXISTING-DRAFT"])

	def test_candidate_rows_require_read_access_to_both_load_and_demand(self):
		for visible_loads, visible_demands, expected in (
			([], ["TD"], 0),
			(["TL"], [], 0),
			(["TL"], ["TD"], 1),
		):
			with (
				self.subTest(loads=visible_loads, demands=visible_demands),
				patch.object(service, "_demand_items", return_value=[frappe._dict(name="DI")]),
				patch.object(service.frappe.db, "sql", return_value=[self.row]),
				patch.object(service.frappe, "get_list", side_effect=[visible_loads, visible_demands]),
			):
				self.assertEqual(len(service._candidate_rows(self.note, self.sources)), expected)

	def test_submission_error_can_still_guide_users_without_load_read_permission(self):
		with (
			patch.object(service.frappe, "has_permission", return_value=False),
			patch.object(service.frappe, "get_all") as query,
		):
			self.assertEqual(service._blocking_loads(["DI"], "Company"), [])
			query.assert_not_called()

	def test_guard_is_registered_before_stock_posting_not_only_in_the_desk_button(self):
		from vuna_transport import hooks

		self.assertIn(
			"vuna_transport.services.execution.direct_delivery_note_service.validate_unlinked_submission",
			hooks.doc_events["Delivery Note"]["before_submit"],
		)

	def test_saved_draft_write_permission_is_required_and_submitted_notes_are_rejected(self):
		with patch.object(service.frappe, "get_doc", return_value=self.note):
			service._draft_note("DN")
			self.permission.assert_called_with(self.note, "write")
			self.note.docstatus = 1
			with self.assertRaises(ValueError):
				service._draft_note("DN")
			self.note.docstatus = 0
			self.permission.side_effect = PermissionError
			with self.assertRaises(PermissionError):
				service.get_link_options("DN")

	def apply(self, mapping=None, modified="original"):
		load = Doc(name="TL", company="Company", status="Allocated", docstatus=1)
		with (
			patch.object(service, "_draft_note", return_value=self.note),
			patch.object(service, "_sales_items", return_value=self.sources),
			patch.object(service, "get_locked_delivery_load", return_value=load),
			patch.object(service, "validate_load_is_operational"),
			patch.object(
				service,
				"_options",
				return_value={
					"loads": [{"name": "TL", "rows": service.match_rows(self.note, [self.row], {})}]
				},
			),
			patch(
				"vuna_transport.services.integrations.erpnext_integration._validate_delivery_note_allocation"
			),
			patch(
				"vuna_transport.services.integrations.erpnext_integration._validate_delivery_orders_for_execution"
			),
			patch(
				"vuna_transport.services.planning.load_validation_service.validate_load_allocations"
			) as validate,
			patch(
				"vuna_transport.services.integrations.erpnext_integration._set_delivery_note_transporter_info"
			),
			patch(
				"vuna_transport.services.fleet.vehicle_allocation_service.get_active_allocation",
				return_value=None,
			),
			patch.object(service, "get_link_to_form", return_value="TL"),
		):
			result = service.link_transport_load(
				"DN",
				"TL",
				modified,
				mapping if mapping is not None else [{"delivery_note_item": "DNI", "load_item": "LI"}],
			)
			validate.assert_called_once_with(load, for_execution=True)
			return result

	def test_confirmed_mapping_saves_normal_document_lineage_and_audit_comment(self):
		self.assertEqual(self.apply(), "DN")
		self.assertEqual(self.note.vuna_delivery_load, "TL")
		self.assertEqual(self.item.vuna_delivery_load_order, "LI")
		self.note.save.assert_called_once_with()
		self.note.add_comment.assert_called_once()

	def test_stale_preview_tampered_or_duplicate_mapping_never_saves(self):
		with self.assertRaisesRegex(ValueError, "changed"):
			self.apply(modified="old timestamp")
		for mapping in (
			"{}",
			"[{}]",
			"[]",
			'[{"delivery_note_item":"DNI","load_item":"FOREIGN"}]',
			'[{"delivery_note_item":"DNI","load_item":"LI"},{"delivery_note_item":"DNI","load_item":"LI"}]',
		):
			with self.subTest(mapping=mapping), self.assertRaises(ValueError):
				self.apply(mapping=mapping)
		self.note.save.assert_not_called()

	def test_linking_is_post_only_and_not_guest_accessible(self):
		self.assertEqual(
			tuple(frappe.allowed_http_methods_for_whitelisted_func[service.link_transport_load]), ("POST",)
		)
		self.assertNotIn(service.link_transport_load, frappe.guest_methods)
