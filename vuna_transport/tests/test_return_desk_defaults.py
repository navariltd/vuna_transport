import unittest
from unittest.mock import patch

import frappe

from vuna_transport.services.execution import return_defaults_service as defaults
from vuna_transport.services.execution import return_v2_service as inspections
from vuna_transport.tests.test_return_reference_service import Row
from vuna_transport.vuna_transport.doctype.return_request.return_request import ReturnRequest


class TestReturnWarehouseDefaults(unittest.TestCase):
	def test_new_request_defaults_once_without_overwriting_explicit_warehouse(self):
		request = Row(docstatus=0, company="Company", return_warehouse=None, __islocal=True)
		with patch.object(defaults, "default_return_warehouse", return_value="Returns") as lookup:
			ReturnRequest.before_validate(request)
			self.assertEqual(request.return_warehouse, "Returns")
			request.return_warehouse = "Chosen"
			ReturnRequest.before_validate(request)
			self.assertEqual(request.return_warehouse, "Chosen")
			lookup.assert_called_once_with("Company")

	def test_default_requires_same_company_and_an_active_receiving_warehouse(self):
		with patch.object(defaults, "frappe") as framework:
			framework.db.get_single_value.return_value = "Returns"
			for values, expected in (
				(dict(company="Company", disabled=0, is_group=0, warehouse_type="Stores"), "Returns"),
				(dict(company="Other", disabled=0, is_group=0, warehouse_type="Stores"), None),
				(dict(company="Company", disabled=1, is_group=0, warehouse_type="Stores"), None),
				(dict(company="Company", disabled=0, is_group=1, warehouse_type="Stores"), None),
				(dict(company="Company", disabled=0, is_group=0, warehouse_type="Transit"), None),
			):
				with self.subTest(values=values):
					framework.db.get_value.return_value = frappe._dict(values)
					self.assertEqual(defaults.default_return_warehouse("Company"), expected)

	def test_unconfigured_default_or_missing_company_is_optional(self):
		with patch.object(defaults, "frappe") as framework:
			self.assertIsNone(defaults.default_return_warehouse(None))
			framework.db.get_single_value.assert_not_called()
			framework.db.get_single_value.return_value = None
			self.assertIsNone(defaults.default_return_warehouse("Company"))
			framework.db.get_value.assert_not_called()


class TestReturnInspectionCancellation(unittest.TestCase):
	def setUp(self):
		self.enterContext(
			patch(
				"vuna_transport.services.execution.inspection_transfer_service.guard_inspection_cancellation"
			)
		)

	def test_no_disposition_entry_does_not_require_reversing_receipt_or_request(self):
		with patch.object(inspections, "frappe") as framework:
			inspections.validate_return_inspection_cancellation(frappe._dict(stock_entry=None))
			framework.db.get_value.assert_not_called()

	def test_draft_and_submitted_dispositions_still_block_cancellation(self):
		for status in (0, 1):
			with self.subTest(status=status), patch.object(inspections, "frappe") as framework:
				framework.db.get_value.return_value = status
				framework.throw.side_effect = ValueError("reverse disposition first")
				with self.assertRaises(ValueError):
					inspections.validate_return_inspection_cancellation(frappe._dict(stock_entry="SE"))
