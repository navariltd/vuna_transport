"""Install the source dashboard and backfill existing order progress once."""


def execute():
	from vuna_transport.install import ensure_sales_order_transport_progress
	from vuna_transport.services.planning.source_transport_progress_service import backfill_progress

	ensure_sales_order_transport_progress()
	backfill_progress()
