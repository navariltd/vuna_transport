"""Depot source searches exclude selected documents without bypassing permissions."""

import unittest
from unittest.mock import patch

import frappe

from vuna_transport.services.execution import manual_depot_return_service as service


class TestDepotSourceSearchExclusions(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(service, "frappe"))
		self.framework.parse_json.side_effect = frappe.parse_json
		self.framework.throw.side_effect = ValueError
		self.framework.get_list.return_value = ["SE-2"]
		self.framework.db.sql.return_value = [["SE-2"]]
		self.permission = self.enterContext(patch.object(service, "require_document_permission"))

	def search(self, **values):
		return service.get_depot_receipt_query(
			"Stock Entry", "", "name", 0, 20, {"company": "Company", "warehouse": "Depot", **values}
		)

	def test_excludes_selected_documents_in_permission_checked_parent_search(self):
		self.assertEqual(self.search(exclude_documents=["SE-1"]), [["SE-2"]])
		filters = self.framework.get_list.call_args.kwargs["filters"]
		self.assertEqual(
			filters, {"docstatus": 1, "add_to_transit": 0, "company": "Company", "name": ["not in", ["SE-1"]]}
		)
		self.permission.assert_called_once()
		self.assertEqual(self.framework.db.sql.call_args.args[1]["names"], ["SE-2"])

	def test_legacy_search_without_exclusions_is_unchanged(self):
		self.search()
		self.assertNotIn("name", self.framework.get_list.call_args.kwargs["filters"])

	def test_no_remaining_permitted_documents_does_not_query_child_rows(self):
		self.framework.get_list.return_value = []
		self.assertEqual(self.search(exclude_documents=["SE-1"]), [])
		self.framework.db.sql.assert_not_called()

	def test_malformed_exclusions_are_rejected(self):
		for value in ("SE-1", {"name": "SE-1"}, [1], [None]):
			with self.subTest(value=value), self.assertRaises(ValueError):
				self.search(exclude_documents=value)
		self.framework.get_list.assert_not_called()
