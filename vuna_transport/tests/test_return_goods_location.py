"""A rejection location is an explicit choice and audited evidence for diversion."""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

from vuna_transport.services.execution import return_goods_location_service as service
from vuna_transport.tests.test_return_reference_service import Row


class TestReturnGoodsLocation(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework.throw.side_effect = lambda message, *args: (_ for _ in ()).throw(ValueError(message))
		self.framework.db.exists.return_value = False
		self.framework.db.get_value.return_value = None
		self.enterContext(patch.object(service, "_", side_effect=lambda message: message))
		self.previous = None
		self.request = Row(
			name="RR",
			docstatus=0,
			status="Draft",
			proof_of_delivery="POD",
			return_context="Customer",
			custody=None,
			custody_events=[],
			get_doc_before_save=lambda: self.previous,
		)
		self.request.append_custody_event = Mock(side_effect=self.append_event)

	def append_event(self, old, current, party):
		self.request.custody_events.append(Row(from_custody=old, to_custody=current, responsible_party=party))

	def persisted(self):
		self.previous = Row(
			**{key: deepcopy(value) for key, value in vars(self.request).items() if not callable(value)}
		)

	def test_pod_can_create_a_draft_without_inventing_a_location(self):
		service.validate_goods_location(self.request)
		self.request.append_custody_event.assert_not_called()
		self.assertIsNone(self.request.custody)

	def test_existing_rejection_draft_requires_an_explicit_location_on_save(self):
		self.persisted()
		with self.assertRaisesRegex(ValueError, "Select Goods Location"):
			service.validate_goods_location(self.request)

	def test_submission_cannot_skip_the_location_choice_or_select_unknown(self):
		self.request.docstatus = 1
		for value in (None, "", "Unknown"):
			self.request.custody = value
			with self.assertRaisesRegex(ValueError, "Select Goods Location"):
				service.validate_goods_location(self.request)

	def test_save_records_location_history_once_and_derives_responsible_party(self):
		self.persisted()
		self.request.custody = "Still With Vehicle"
		service.validate_goods_location(self.request)
		self.assertEqual(self.request.responsible_party, "Driver")
		self.request.append_custody_event.assert_called_once_with(None, "Still With Vehicle", "Driver")
		self.persisted()
		service.validate_goods_location(self.request)
		self.assertEqual(self.request.append_custody_event.call_count, 1)

	def test_submitted_rejection_can_confirm_location_before_downstream_work(self):
		self.request.docstatus = 1
		self.persisted()
		self.request.custody = "Left With Customer"
		service.validate_goods_location(self.request)
		self.assertEqual(self.request.custody_events[-1].responsible_party, "Customer")
		self.framework.db.get_value.assert_called_with("Return Request", "RR", "name", for_update=True)

	def test_each_downstream_document_locks_location_even_when_it_is_a_draft(self):
		self.request.custody = "Still With Vehicle"
		self.persisted()
		self.request.custody = "Left With Customer"
		for kind in (
			"Shipment Diversion",
			"Delivery Note",
			"Sales Invoice",
			"Stock Entry",
			"Return Inspection",
		):
			with self.subTest(kind=kind):
				self.framework.db.exists.side_effect = lambda doctype, filters: doctype == kind
				with self.assertRaisesRegex(ValueError, "cannot change after"):
					service.validate_goods_location(self.request)

	def test_existing_locked_legacy_document_can_save_without_fabricating_history(self):
		self.request.docstatus = 1
		self.persisted()
		self.framework.db.exists.return_value = True
		service.validate_goods_location(self.request)
		self.request.append_custody_event.assert_not_called()

	def test_legacy_receipt_history_does_not_lock_location_but_terminal_status_does(self):
		self.request.receipt_outcomes = [Row(status="Recorded")]
		self.request.custody = "Still With Vehicle"
		self.persisted()
		self.request.custody = "Left With Customer"
		service.validate_goods_location(self.request)
		self.request.status = "Closed"
		self.persisted()
		self.request.custody = "Still With Vehicle"
		with self.assertRaisesRegex(ValueError, "cannot change after"):
			service.validate_goods_location(self.request)

	def test_manual_pickups_and_authoritative_depot_receipts_do_not_require_customer_confirmation(self):
		for values in ({"proof_of_delivery": None}, {"proof_of_delivery": "POD", "return_context": "Depot"}):
			self.request.update(values)
			self.request.docstatus = 1
			self.persisted()
			service.validate_goods_location(self.request)
			self.request.append_custody_event.assert_not_called()

	def test_custody_history_cannot_be_appended_or_rewritten_by_the_client(self):
		self.persisted()
		self.request.custody = "Still With Vehicle"
		self.request.custody_events = [Row(to_custody="Still With Vehicle", user="Administrator")]
		with self.assertRaisesRegex(ValueError, "history cannot be edited"):
			service.validate_goods_location(self.request)

	def test_depot_location_cannot_be_changed_through_an_api_payload(self):
		self.request.return_context = "Depot"
		self.request.custody = "Returned To Depot"
		self.persisted()
		self.request.custody = "Still With Vehicle"
		with self.assertRaisesRegex(ValueError, "controlled by the linked receipt workflow"):
			service.validate_goods_location(self.request)

	def test_mobile_rejection_requires_location_when_the_new_app_sends_the_field(self):
		pod = Row(items=[Row(ordered_qty=10, delivered_qty=6)])
		for value in (None, "", "Unknown", "Nowhere", [], {}, 1):
			with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Goods Location"):
				service.apply_mobile_goods_location(pod, {"goods_location": value})
		service.apply_mobile_goods_location(pod, {"goods_location": "Left With Customer"})
		self.assertEqual(pod.goods_location, "Left With Customer")

	def test_older_queued_pod_does_not_invent_custody_or_block_sync(self):
		pod = Row(items=[Row(ordered_qty=10, delivered_qty=6)])
		service.apply_mobile_goods_location(pod, {})
		self.assertIsNone(pod.get("goods_location"))

	def test_full_acceptance_clears_a_previous_rejection_location(self):
		pod = Row(items=[Row(ordered_qty=10, delivered_qty=10)], goods_location="Still With Vehicle")
		service.apply_mobile_goods_location(pod, {"goods_location": "Still With Vehicle"})
		self.assertIsNone(pod.goods_location)
