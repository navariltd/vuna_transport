"""A resource change is not proof of stock custody or permission to rewrite receipts."""

import json
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe

from vuna_transport.services.execution import shipment_diversion_documents as documents
from vuna_transport.services.execution import shipment_diversion_reallocation as service
from vuna_transport.tests.test_shipment_diversion_documents import Document


class TestDiversionReallocation(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))

		def fail(message, *args, **kwargs):
			raise ValueError(message)

		self.framework.throw.side_effect = fail
		self.framework.get_all.return_value = []
		self.framework.db.exists.return_value = False
		self.framework.db.get_value.return_value = 1
		self.enterContext(patch.object(service, "_", side_effect=lambda text: text))
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))
		self.doc = Document(
			name="SD",
			docstatus=1,
			status="Approved",
			company="Company",
			return_request="RR",
			delivery_trip="TRIP",
			vehicle="OLD",
			driver="OLD DRIVER",
			vehicle_warehouse="OLD WH",
			modified="2026-12-05 10:00:00",
			custody_confirmed=1,
			items=[Document(name="ROW", item_code="Milk", batch_no="BATCH", stock_qty=48, serial_no="")],
			db_set=MagicMock(),
			add_comment=MagicMock(),
		)
		self.trip = Document(
			name="TRIP",
			docstatus=1,
			status="In Transit",
			company="Company",
			vehicle="OLD",
			driver="OLD DRIVER",
			vuna_current_vehicle="NEW",
			vuna_current_driver="NEW DRIVER",
			vuna_current_vehicle_allocation="VA2",
		)
		self.old = Document(name="VA1", company="Company", docstatus=1, vehicle="OLD", driver="OLD DRIVER")
		self.new = Document(
			name="VA2",
			company="Company",
			docstatus=1,
			status="In Transit",
			vehicle="NEW",
			driver="NEW DRIVER",
			replacement_of="VA1",
		)
		self.receipt = Document(name="RETURN", posting_date="2026-12-05", posting_time="09:00:00")
		self.entry = Document(
			name="TRANSFER",
			docstatus=1,
			company="Company",
			purpose="Material Transfer",
			posting_date="2026-12-05",
			posting_time="11:00:00",
			items=[
				Document(
					item_code="Milk",
					s_warehouse="OLD WH",
					t_warehouse="NEW WH",
					transfer_qty=48,
					batch_no="BATCH",
					serial_no="",
					serial_and_batch_bundle=None,
				)
			],
		)
		self.records = {
			("Shipment Diversion", "SD"): self.doc,
			("Delivery Trip", "TRIP"): self.trip,
			("Vehicle Allocation", "VA1"): self.old,
			("Vehicle Allocation", "VA2"): self.new,
			("Stock Entry", "TRANSFER"): self.entry,
		}
		self.created = []

		def get_doc(kind, name=None, **kwargs):
			if isinstance(kind, dict):
				log = Document(
					**kind, name="HANDOVER", flags=frappe._dict(), insert=MagicMock(), submit=MagicMock()
				)
				self.created.append(log)
				return log
			return self.records[kind, name]

		self.framework.get_doc.side_effect = get_doc
		self.enterContext(patch.object(service, "resolve_vehicle_transit_warehouse", return_value="NEW WH"))
		self.enterContext(patch.object(documents, "existing_document", return_value=None))

	def test_execution_view_preserves_original_approval_and_receipt_warehouse(self):
		self.doc.execution_reallocation = "HANDOVER"
		self.records[service.AUDIT, "HANDOVER"] = Document(
			name="HANDOVER",
			docstatus=1,
			shipment_diversion="SD",
			company="Company",
			delivery_trip="TRIP",
			to_vehicle="NEW",
			to_driver="NEW DRIVER",
			to_vehicle_warehouse="NEW WH",
			transfer_stock_entry="TRANSFER",
			manifest=json.dumps(service._manifest(self.doc)),
		)
		view = service.execution_view(self.doc)
		self.assertEqual((view.vehicle, view.driver, view.vehicle_warehouse), ("NEW", "NEW DRIVER", "NEW WH"))
		self.assertEqual(
			(self.doc.vehicle, self.doc.driver, self.doc.vehicle_warehouse), ("OLD", "OLD DRIVER", "OLD WH")
		)
		self.assertEqual(view._approved_vehicle_warehouse, "OLD WH")
		self.assertIs(service.execution_view(view), view)

	def test_cancelled_or_changed_handover_cannot_authorize_execution(self):
		self.doc.execution_reallocation = "HANDOVER"
		self.records[service.AUDIT, "HANDOVER"] = Document(
			docstatus=2,
			shipment_diversion="SD",
			company="Company",
			delivery_trip="TRIP",
			manifest=json.dumps(service._manifest(self.doc)),
		)
		with self.assertRaisesRegex(ValueError, "no longer matches"):
			service.execution_view(self.doc)

	def test_followup_inherits_root_handover_without_receiving_stock_twice(self):
		from vuna_transport.services.execution import shipment_diversion_followup as followup

		self.doc.execution_reallocation = "HANDOVER"
		self.records[service.AUDIT, "HANDOVER"] = Document(
			name="HANDOVER",
			docstatus=1,
			shipment_diversion="SD",
			company="Company",
			delivery_trip="TRIP",
			to_vehicle="NEW",
			to_driver="NEW DRIVER",
			to_vehicle_warehouse="NEW WH",
			transfer_stock_entry="TRANSFER",
			manifest=json.dumps(service._manifest(self.doc)),
		)
		child = Document(
			**{
				**self.doc.__dict__,
				"name": "FOLLOWUP",
				"previous_diversion": "SD",
				"items": [
					Document(name="CHILD ROW", item_code="Milk", batch_no="BATCH", stock_qty=12, serial_no="")
				],
			}
		)
		with patch.object(followup, "root_diversion", return_value=self.doc):
			view = service.execution_view(child)
		self.assertEqual(view.vehicle_warehouse, "NEW WH")
		self.assertEqual(view._approved_vehicle_warehouse, "OLD WH")
		self.assertEqual(view.items[0].stock_qty, 12)
		self.assertEqual(self.created, [])

	def test_replacement_must_descend_from_approved_resources(self):
		self.old.vehicle = "UNRELATED"
		with self.assertRaisesRegex(ValueError, "previously approved allocation"):
			service._replacement(self.doc)

	def test_current_trip_and_replacement_must_agree(self):
		self.new.driver = "OTHER"
		with self.assertRaisesRegex(ValueError, "current vehicle and driver"):
			service._replacement(self.doc)

	def test_existing_onward_documents_block_warehouse_handover(self):
		with patch.object(documents, "existing_document", return_value=Document(name="DN")):
			with self.assertRaisesRegex(ValueError, "Cancel or delete"):
				service._check_documents(self.doc, "NEW WH")

	def test_external_sales_order_can_remain_but_generated_order_cannot(self):
		self.doc.use_existing_sales_order = 1
		with patch.object(
			documents,
			"existing_document",
			side_effect=lambda doc, kind: Document(name="SO") if kind == "Sales Order" else None,
		):
			service._check_documents(self.doc, "NEW WH")
			self.doc.use_existing_sales_order = 0
			with self.assertRaisesRegex(ValueError, "Sales Order"):
				service._check_documents(self.doc, "NEW WH")

	def test_transfer_matches_stock_quantities_not_selling_uom(self):
		service._check_transfer(self.entry, self.doc, self.doc, "NEW WH", self.receipt)
		self.entry.items[0].transfer_qty = 2
		with self.assertRaisesRegex(ValueError, "does not cover"):
			service._check_transfer(self.entry, self.doc, self.doc, "NEW WH", self.receipt)

	def test_wrong_warehouse_batch_or_cancelled_transfer_is_rejected(self):
		for field, value in (
			("s_warehouse", "OTHER WH"),
			("t_warehouse", "OTHER WH"),
			("batch_no", "OTHER BATCH"),
		):
			with self.subTest(field=field):
				original = self.entry.items[0].get(field)
				setattr(self.entry.items[0], field, value)
				with self.assertRaisesRegex(ValueError, "does not cover"):
					service._check_transfer(self.entry, self.doc, self.doc, "NEW WH", self.receipt)
				setattr(self.entry.items[0], field, original)
		self.entry.docstatus = 2
		with self.assertRaisesRegex(ValueError, "submitted direct Material Transfer"):
			service._check_transfer(self.entry, self.doc, self.doc, "NEW WH", self.receipt)

	def test_earlier_transfer_is_not_proof_of_returned_cargo(self):
		self.entry.posting_time = "08:00:00"
		with self.assertRaisesRegex(ValueError, "after the vehicle Sales Return"):
			service._check_transfer(self.entry, self.doc, self.doc, "NEW WH", self.receipt)

	def test_reserved_transfer_quantities_cannot_be_reused(self):
		self.framework.get_all.return_value = ["ANOTHER HANDOVER"]
		self.framework.db.get_value.return_value = json.dumps(service._manifest(self.doc))
		with self.assertRaisesRegex(ValueError, "unreserved quantities"):
			service._check_transfer(self.entry, self.doc, self.doc, "NEW WH", self.receipt)

	def test_serial_identity_must_be_transferred(self):
		self.doc.items[0].serial_no = "S1\nS2"
		self.doc.items[0].stock_qty = 2
		self.entry.items[0].serial_no = "S1\nS3"
		self.entry.items[0].transfer_qty = 2
		with self.assertRaisesRegex(ValueError, "batches and serials"):
			service._check_transfer(self.entry, self.doc, self.doc, "NEW WH", self.receipt)

	def _reconcile(self, **overrides):
		args = dict(
			shipment_diversion="SD",
			allocation="VA2",
			modified=str(self.doc.modified),
			reason="Physical handover",
			custody_confirmed=True,
			transfer_stock_entry="TRANSFER",
		)
		args.update(overrides)
		return service.reconcile_reallocation(**args)

	def test_reconciliation_records_evidence_and_does_not_rewrite_or_post_stock(self):
		with (
			patch.object(service, "_read", return_value=self.doc),
			patch.object(documents, "document_context", return_value=self.doc),
			patch.object(documents, "posted_return", return_value=self.receipt),
			patch.object(documents, "check_vehicle_stock") as stock,
		):
			self.assertEqual(self._reconcile(), "HANDOVER")
			self.doc.db_set.assert_called_once_with("execution_reallocation", "HANDOVER")
			self.assertEqual((self.doc.vehicle, self.doc.vehicle_warehouse), ("OLD", "OLD WH"))
			self.assertEqual(stock.call_args.args[0].vehicle_warehouse, "NEW WH")
			self.assertEqual(self.created[0].sales_return, "RETURN")
			self.assertEqual(self.created[0].from_allocation, "VA1")
			self.framework.db.commit.assert_not_called()

	def test_failed_stock_check_leaves_diversion_and_audit_unchanged(self):
		with (
			patch.object(service, "_read", return_value=self.doc),
			patch.object(documents, "document_context", return_value=self.doc),
			patch.object(documents, "posted_return", return_value=self.receipt),
			patch.object(documents, "check_vehicle_stock", side_effect=ValueError("insufficient stock")),
		):
			with self.assertRaisesRegex(ValueError, "insufficient stock"):
				self._reconcile()
			self.assertEqual(self.created, [])
			self.doc.db_set.assert_not_called()

	def test_stale_dialog_and_unconfirmed_custody_do_not_write(self):
		with patch.object(service, "_read", return_value=self.doc):
			for overrides, error in (
				({"modified": "OLD"}, "diversion changed"),
				({"custody_confirmed": False}, "Confirm custody"),
				({"allocation": "OLD"}, "allocation changed"),
			):
				with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, error):
					self._reconcile(**overrides)
		self.assertEqual(self.created, [])
		self.doc.db_set.assert_not_called()

	def test_driver_only_change_requires_no_stock_transfer(self):
		self.new.vehicle = "OLD"
		self.trip.vuna_current_vehicle = "OLD"
		with (
			patch.object(service, "_read", return_value=self.doc),
			patch.object(service, "resolve_vehicle_transit_warehouse", return_value="OLD WH"),
			patch.object(documents, "document_context", return_value=self.doc),
			patch.object(documents, "posted_return", return_value=self.receipt),
			patch.object(documents, "check_vehicle_stock") as stock,
		):
			self._reconcile(transfer_stock_entry=None)
			stock.assert_not_called()
			self.assertFalse(self.created[0].transfer_stock_entry)

	def test_two_vehicles_in_one_shared_warehouse_still_require_a_real_transfer(self):
		with patch.object(service, "dimensioned_warehouse", return_value=True):
			self.assertTrue(service._movement_required(self.doc, "OLD WH", "NEW"))
			self.assertFalse(service._movement_required(self.doc, "OLD WH", "OLD"))
			with patch.object(documents, "existing_document", return_value=Document(name="ONWARD")):
				with self.assertRaisesRegex(ValueError, "Cancel or delete"):
					service._check_documents(self.doc, "OLD WH", "NEW")

	def test_shared_warehouse_transfer_evidence_must_move_the_correct_vehicle_dimensions(self):
		from vuna_transport.services.execution.vehicle_inventory_service import FIELD, TARGET_FIELD

		self.entry.items[0].t_warehouse = "OLD WH"
		setattr(self.entry.items[0], FIELD, "OLD")
		setattr(self.entry.items[0], TARGET_FIELD, "NEW")
		with patch.object(service, "dimensioned_warehouse", return_value=True):
			service._check_transfer(self.entry, self.doc, self.doc, "OLD WH", self.receipt, "NEW")
			setattr(self.entry.items[0], TARGET_FIELD, "UNRELATED")
			with self.assertRaisesRegex(ValueError, "does not cover"):
				service._check_transfer(self.entry, self.doc, self.doc, "OLD WH", self.receipt, "NEW")

	def test_permission_failure_is_not_bypassed(self):
		self.permission.side_effect = PermissionError("no write permission")
		with self.assertRaises(PermissionError):
			service.get_reallocation_context("SD")
		self.doc.db_set.assert_not_called()

	def test_assignment_history_prevents_handover(self):
		self.doc.execution_task = "TASK"
		with self.assertRaisesRegex(ValueError, "without a trip assignment"):
			service._read("SD")

	def test_undo_cancels_audit_and_restores_previous_handover_without_reversing_stock(self):
		self.doc.execution_reallocation = "HANDOVER"
		log = Document(
			name="HANDOVER",
			docstatus=1,
			shipment_diversion="SD",
			previous_reallocation=None,
			from_vehicle_warehouse="OLD WH",
			to_vehicle_warehouse="NEW WH",
			flags=frappe._dict(),
			cancel=MagicMock(),
		)
		self.records[service.AUDIT, "HANDOVER"] = log
		with patch.object(service, "_read", return_value=self.doc):
			self.assertEqual(service.undo_reallocation("SD", "Incorrect handover", "HANDOVER"), "HANDOVER")
		self.doc.db_set.assert_called_once_with("execution_reallocation", None)
		log.cancel.assert_called_once()
		self.assertEqual(self.entry.docstatus, 1)
		self.framework.db.commit.assert_not_called()

	def test_undo_warehouse_handover_refuses_active_onward_documents(self):
		self.doc.execution_reallocation = "HANDOVER"
		log = Document(
			name="HANDOVER",
			docstatus=1,
			shipment_diversion="SD",
			from_vehicle_warehouse="OLD WH",
			to_vehicle_warehouse="NEW WH",
			cancel=MagicMock(),
		)
		self.records[service.AUDIT, "HANDOVER"] = log
		with (
			patch.object(service, "_read", return_value=self.doc),
			patch.object(documents, "existing_document", return_value=Document(name="DN")),
		):
			with self.assertRaisesRegex(ValueError, "before undoing"):
				service.undo_reallocation("SD", "Incorrect handover", "HANDOVER")
		self.doc.db_set.assert_not_called()
		log.cancel.assert_not_called()

	def test_stale_undo_cannot_cancel_a_newer_handover(self):
		self.doc.execution_reallocation = "NEWER"
		with patch.object(service, "_read", return_value=self.doc):
			with self.assertRaisesRegex(ValueError, "active handover changed"):
				service.undo_reallocation("SD", "Mistake", "OLDER")
		self.doc.db_set.assert_not_called()

	def test_trip_validation_uses_reconciled_resources(self):
		from vuna_transport.services.execution import shipment_diversion_execution as execution

		view = Document(**{**self.doc.__dict__, "vehicle": "NEW", "driver": "NEW DRIVER"})
		with (
			patch.object(execution, "execution_view", return_value=view),
			patch.object(execution, "frappe", self.framework),
			patch.object(execution, "require_document_permission"),
		):
			self.assertIs(execution._trip(self.doc), self.trip)
		self.assertEqual(self.doc.vehicle, "OLD")

	def test_posted_return_stays_in_historical_warehouse_after_handover(self):
		self.doc.vehicle_warehouse = "NEW WH"
		self.doc._approved_vehicle_warehouse = "OLD WH"
		self.doc.original_customer = "Customer"
		self.doc.delivery_note = "ORIGINAL"
		receipt = Document(
			name="RETURN",
			docstatus=1,
			is_return=1,
			return_against="ORIGINAL",
			company="Company",
			customer="Customer",
			items=[Document(warehouse="OLD WH")],
		)
		with (
			patch.object(documents, "existing_document", return_value=receipt),
			patch.object(documents, "validate_rows"),
		):
			self.assertIs(documents.posted_return(self.doc), receipt)
		self.assertEqual(receipt.items[0].warehouse, "OLD WH")
