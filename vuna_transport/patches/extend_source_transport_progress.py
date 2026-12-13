"""Install and initialize source dashboards without changing native ERPNext statuses."""


def execute():
	from vuna_transport.install import ensure_other_source_transport_progress
	from vuna_transport.services.planning.source_transport_progress_service import backfill_other_sources

	ensure_other_source_transport_progress()
	backfill_other_sources()
