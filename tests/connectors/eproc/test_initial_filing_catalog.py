from pathlib import Path
from unittest.mock import Mock

import pytest

from jurisync.connectors.eproc.filing.adapter import EprocFilingAdapter
from jurisync.connectors.eproc.filing.catalog import PORTALS, catalog_of
from jurisync.connectors.eproc.filing.profile import profile_for
from jurisync.core.errors import NotSupported
from jurisync.core.filing.catalog import render_guide

GUIDES = Path(__file__).resolve().parents[3] / "docs" / "protocolo" / "guias"


def test_guide_and_catalog_activate_only_the_validated_portal():
    assert "trf4-1g-pr" in PORTALS
    for portal in PORTALS:
        catalog = catalog_of(portal)
        assert catalog.portal == portal
        assert (catalog.write_problem() is None) == (portal in {"trf4-1g-pr", "trf4-1g-sc", "tjsc-1g"})
        assert (GUIDES / f"{portal}.md").read_text(encoding="utf-8") == render_guide(catalog)


def test_second_instance_profile_does_not_enable_writes():
    profile = profile_for("tjsc-2g")
    assert list(dict(profile.classification)) == ["jurisdicao", "competencia", "classe", "sigilo"]
    assert profile.subject_area == "Direito Público (Câmara)"
    assert not profile.contact_column
    login = Mock()
    with pytest.raises(NotSupported, match="não validada"):
        EprocFilingAdapter(profile.portal, login, Mock())
    login.assert_not_called()
