"""Draft of a petição inicial in PJe-JT (KZ) portals over its REST API: prepare, verify and delete; never file."""

from jurisync.connectors.pje.kz_filing.adapter import KzFilingAdapter
from jurisync.connectors.pje.kz_filing.api import KzFilingApi
from jurisync.connectors.pje.kz_filing.catalog import PORTALS
from jurisync.connectors.pje.kz_filing.plan import PHASES, KzPlan, plan_from_spec, spec_from_payload

__all__ = ["PHASES", "PORTALS", "KzFilingAdapter", "KzFilingApi", "KzPlan", "plan_from_spec", "spec_from_payload"]
