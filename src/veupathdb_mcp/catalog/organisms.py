"""The organisms a site declares, the sites that hold an organism, and the parameter
of a search that names them."""

import asyncio
from collections.abc import Sequence

from pydantic import ConfigDict, Field
from veupathdb.domain import SearchContext
from veupathdb.domain.parameters import VocabOption, exact_entry, vocab_keys
from veupathdb.errors import WDKError
from veupathdb.model import CamelModel
from veupathdb.wdk import WDKParameter, get_site_router

from veupathdb_mcp.catalog.discovery_service import get_discovery_service

TAXON_SEARCH = "SequencesByTaxon"
"""The search whose organism parameter carries the site's taxon tree.

VEuPathDB's own site-search client reads the same one
(``web-monorepo`` ``packages/libs/web-common/src/hooks/organisms.ts``).
"""


def _names(genome: str, wanted: str) -> bool:
    named = genome.casefold()
    return named == wanted or named.startswith(f"{wanted} ")


class OrganismHolders(CamelModel):
    """The component sites whose genomes name an organism, and those that did not answer."""

    model_config = ConfigDict(frozen=True)

    sites: list[str] = Field(default_factory=list)
    unanswered: list[str] = Field(default_factory=list)


async def _genomes(site_id: str, budget_seconds: float) -> list[str] | None:
    try:
        async with asyncio.timeout(budget_seconds):
            return await list_organisms(site_id)
    except WDKError, TimeoutError:
        return None


async def sites_holding_organisms(
    organisms: Sequence[str], *, budget_seconds: float
) -> dict[str, OrganismHolders]:
    """The component sites whose genomes name each organism or one of its strains.

    Each site's genome list is read once, inside ``budget_seconds``, and every name
    is matched against it. A site that fails or does not answer is named in each
    answer's ``unanswered`` and leaves the other sites' answers whole.
    """
    wanted = {name: " ".join(name.split()).casefold() for name in organisms}
    if not any(wanted.values()):
        return {name: OrganismHolders() for name in wanted}
    sites = sorted(
        site.id for site in get_site_router().list_sites() if not site.is_portal
    )
    genomes = await asyncio.gather(*(_genomes(site, budget_seconds) for site in sites))
    read = list(zip(sites, genomes, strict=True))
    unanswered = [site for site, held in read if held is None]
    return {
        name: OrganismHolders(
            sites=[
                site
                for site, held in read
                if held is not None and any(_names(genome, folded) for genome in held)
            ],
            unanswered=unanswered,
        )
        if folded
        else OrganismHolders()
        for name, folded in wanted.items()
    }


async def list_organisms(site_id: str) -> list[str]:
    """Every organism the site declares, sorted. Empty on a non-genomic site."""
    discovery = get_discovery_service()
    catalog = await discovery.get_catalog(site_id)
    record_type = catalog.find_record_type_for_search(TAXON_SEARCH)
    if record_type is None:
        return []
    response = await discovery.get_search_details(
        SearchContext(
            site_id=site_id, record_type=record_type, search_name=TAXON_SEARCH
        ),
    )
    parameters = response.search_data.parameters or []
    marked = _marked_organism(parameters)
    by_name = {p.name: p for p in parameters}
    return [] if marked is None else sorted(vocab_keys(by_name[marked].vocabulary))


def _lists_organisms(parameter: WDKParameter, site: Sequence[VocabOption]) -> bool:
    leaves = vocab_keys(parameter.vocabulary)
    return bool(leaves) and all(exact_entry(site, leaf) is not None for leaf in leaves)


def _marked_organism(parameters: Sequence[WDKParameter]) -> str | None:
    """The parameter that marks reference organisms among its entries."""
    return next((p.name for p in parameters if p.is_organism), None)


async def organism_parameter_of(
    site_id: str, parameters: Sequence[WDKParameter]
) -> str | None:
    """The marked parameter, or else the one with an organism list whose every leaf
    is one of the site's organisms."""
    marked = _marked_organism(parameters)
    listed = [p for p in parameters if "organismProperties" in p.properties]
    if marked is not None or not listed:
        return marked
    site = [VocabOption(value=o, display=o) for o in await list_organisms(site_id)]
    return next((p.name for p in listed if _lists_organisms(p, site)), None)


async def organism_parameter(
    site_id: str, record_type: str, search_name: str
) -> str | None:
    """The organism parameter of the search, or None."""
    details = await get_discovery_service().get_search_details(
        SearchContext(site_id=site_id, record_type=record_type, search_name=search_name)
    )
    return await organism_parameter_of(site_id, details.search_data.parameters or [])
