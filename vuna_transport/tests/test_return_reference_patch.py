"""Reference backfill must not resubmit historical Return Requests."""

import unittest
from unittest.mock import patch

from vuna_transport.patches import backfill_return_request_references as migration


class TestReturnReferencePatch(unittest.TestCase):
	def setUp(self):
		self.framework = self.enterContext(patch.object(migration, "frappe"))
		self.framework.db.table_exists.return_value = True
		self.backfill = self.enterContext(patch.object(migration, "persist_legacy_reference_metadata"))

	def test_missing_return_tables_are_safe_on_a_fresh_site(self):
		self.framework.db.table_exists.return_value = False
		self.assertEqual(migration.execute()["requests"], 0)
		self.framework.get_all.assert_not_called()

	def test_pages_include_cancelled_requests_without_saving_or_committing(self):
		self.framework.get_all.side_effect = [["RR1", "RR2"], ["RR3"], []]
		self.backfill.return_value = {"changed": 1, "warnings": []}
		result = migration.execute()
		self.assertEqual((result["requests"], result["changed"]), (3, 3))
		self.assertEqual([call.kwargs["start"] for call in self.framework.get_all.call_args_list], [0, 2, 3])
		self.assertTrue(all("filters" not in call.kwargs for call in self.framework.get_all.call_args_list))
		self.framework.get_doc.return_value.save.assert_not_called()
		self.framework.db.commit.assert_not_called()

	def test_unresolved_lineage_is_reported_without_automatic_repair(self):
		self.framework.get_all.side_effect = [["RR1"], []]
		self.backfill.return_value = {"changed": 0, "warnings": ["Original source row missing"]}
		result = migration.execute()
		self.assertEqual(result["warnings"][0]["return_request"], "RR1")
		self.framework.log_error.assert_called_once()
		self.framework.db.delete.assert_not_called()
