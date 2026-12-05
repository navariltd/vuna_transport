"""Redelivery policy is per item and includes every rejection in a diversion chain."""

from unittest import TestCase
from unittest.mock import patch

import frappe

from vuna_transport.services.execution import shipment_diversion_review as service
from vuna_transport.tests.test_shipment_diversion_service import Document


class TestRedeliveryReviewReasons(TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))

		def fail(message):
			raise ValueError(message)

		self.framework.throw.side_effect = fail
		self.enterContext(patch.object(service, "_", side_effect=lambda value: value))
		self.selected = frappe._dict(name="SDI", return_request_item="RRI", proof_of_delivery_item="PI")
		self.diversion = Document(
			name="SD", return_request="RR", proof_of_delivery="POD", items=[self.selected]
		)
		self.proof_row = frappe._dict(name="PI", rejection_reason="Unavailable")
		self.request_row = frappe._dict(name="RRI", return_reason="Unavailable")
		self.documents = {
			("Return Request", "RR"): Document(items=[self.request_row]),
			("Proof of Delivery", "POD"): Document(items=[self.proof_row]),
			("Rejection Reason", "Unavailable"): frappe._dict(requires_redelivery_review=0),
			("Rejection Reason", "Damaged"): frappe._dict(requires_redelivery_review=1),
		}
		self.framework.get_doc.side_effect = lambda kind, name: self.documents[(kind, name)]

	def test_policy_uses_actual_item_reasons_not_an_unrelated_header_or_client_flag(self):
		self.documents[("Proof of Delivery", "POD")].rejection_reasons = [
			frappe._dict(rejection_reason="Damaged")
		]
		self.selected.requires_redelivery_review = 1
		self.assertEqual(service.redelivery_review_reasons(self.diversion), {"SDI": []})
		self.proof_row.rejection_reason = "Damaged"
		self.selected.requires_redelivery_review = 0
		self.assertEqual(service.redelivery_review_reasons(self.diversion), {"SDI": ["Damaged"]})

	def test_request_item_reason_and_header_fallback_cannot_hide_a_quality_concern(self):
		self.request_row.return_reason = "Damaged"
		self.assertEqual(service.redelivery_review_reasons(self.diversion), {"SDI": ["Damaged"]})
		self.request_row.return_reason = self.proof_row.rejection_reason = None
		self.documents[("Return Request", "RR")].return_reasons = [frappe._dict(rejection_reason="Damaged")]
		self.assertEqual(service.redelivery_review_reasons(self.diversion), {"SDI": ["Damaged"]})

	def test_only_affected_selected_goods_need_review(self):
		self.documents[("Proof of Delivery", "POD")].items.append(
			frappe._dict(name="PI2", rejection_reason="Damaged")
		)
		self.documents[("Return Request", "RR")].items.append(frappe._dict(name="RRI2"))
		self.diversion.items.append(
			frappe._dict(name="SDI2", return_request_item="RRI2", proof_of_delivery_item="PI2")
		)
		self.assertEqual(service.redelivery_review_reasons(self.diversion), {"SDI": [], "SDI2": ["Damaged"]})

	def test_later_commercial_rejection_does_not_erase_an_intermediate_quality_concern(self):
		root_row = frappe._dict(self.selected, name="ROOT-ITEM")
		root = Document(name="ROOT", return_request="RR", execution_task="ROOT-TASK", items=[root_row])
		parent_row = frappe._dict(self.selected, name="PARENT-ITEM", source_diversion_item="ROOT-ITEM")
		parent = Document(
			name="PARENT",
			return_request="RR",
			previous_diversion="ROOT",
			previous_proof_of_delivery="FIRST-REJECTION",
			execution_task="PARENT-TASK",
			items=[parent_row],
		)
		self.diversion.previous_diversion = "PARENT"
		self.diversion.previous_proof_of_delivery = "LATEST-REJECTION"
		self.selected.source_diversion_item = "PARENT-ITEM"
		self.documents.update(
			{
				("Shipment Diversion", "ROOT"): root,
				("Shipment Diversion", "PARENT"): parent,
				("Proof of Delivery", "FIRST-REJECTION"): Document(
					docstatus=1,
					transport_trip_task="ROOT-TASK",
					items=[frappe._dict(source_row="ROOT-ITEM", rejection_reason="Damaged")],
				),
				("Proof of Delivery", "LATEST-REJECTION"): Document(
					docstatus=1,
					transport_trip_task="PARENT-TASK",
					items=[frappe._dict(source_row="PARENT-ITEM", rejection_reason="Unavailable")],
				),
			}
		)
		self.assertEqual(service.redelivery_review_reasons(self.diversion), {"SDI": ["Damaged"]})
		self.documents[("Proof of Delivery", "LATEST-REJECTION")].docstatus = 2
		with self.assertRaises(ValueError):
			service.redelivery_review_reasons(self.diversion)

	def test_missing_rejection_source_fails_closed(self):
		self.selected.proof_of_delivery_item = "MISSING"
		with self.assertRaises(ValueError):
			service.redelivery_review_reasons(self.diversion)
