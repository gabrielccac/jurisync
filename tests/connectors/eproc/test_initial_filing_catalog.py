from pathlib import Path

from jurisync.connectors.eproc.filing.catalog import PORTALS, catalog_of
from jurisync.core.filing.catalog import render_guide

GUIDES = Path(__file__).resolve().parents[3] / "docs" / "protocolo" / "guias"


def test_observed_catalog_and_guide_keep_writing_unavailable():
    assert "trf4-1g-pr" in PORTALS
    for portal in PORTALS:
        catalog = catalog_of(portal)
        assert catalog.portal == portal
        assert catalog.write_problem()
        assert (GUIDES / f"{portal}.md").read_text(encoding="utf-8") == render_guide(catalog)
