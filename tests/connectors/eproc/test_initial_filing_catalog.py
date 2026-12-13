from pathlib import Path

from jurisync.connectors.eproc.filing.catalog import PORTALS, catalog_of
from jurisync.core.filing.catalog import render_guide

GUIDES = Path(__file__).resolve().parents[3] / "docs" / "protocolo" / "guias"


def test_guide_and_catalog_activate_only_the_validated_portal():
    assert "trf4-1g-pr" in PORTALS
    for portal in PORTALS:
        catalog = catalog_of(portal)
        assert catalog.portal == portal
        assert (catalog.write_problem() is None) == (portal in {"trf4-1g-pr", "tjsc-1g"})
        assert (GUIDES / f"{portal}.md").read_text(encoding="utf-8") == render_guide(catalog)
