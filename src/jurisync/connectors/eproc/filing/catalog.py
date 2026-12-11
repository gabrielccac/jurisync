"""Carrega o catálogo observado e gera o guia sem acessar o Eproc."""

import argparse
from importlib.resources import files
from pathlib import Path

from jurisync.core.errors import NotSupported
from jurisync.core.filing.catalog import PortalCatalog, render_guide

OBSERVED = files(__package__).joinpath("observed")
PORTALS = frozenset(path.name.removesuffix(".json") for path in OBSERVED.iterdir() if path.name.endswith(".json"))


def catalog_of(portal: str) -> PortalCatalog:
    if portal not in PORTALS:
        raise NotSupported("Ainda não há catálogo de inicial do Eproc para este portal.")
    return PortalCatalog.model_validate_json(OBSERVED.joinpath(f"{portal}.json").read_text(encoding="utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("portal", choices=sorted(PORTALS))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(render_guide(catalog_of(args.portal)), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
