# SPDX-License-Identifier: Apache-2.0
"""Who belongs to the country groups core ships.

The groups themselves are authored in ``data/country_groups.yaml`` (so their names are
shipped vocabulary a language can translate). Their MEMBERS cannot be authored there:
countries are generated from the ISO list after the data files load, and carry no
identifier a data file could reference. So membership is keyed by ISO 3166 alpha-3 code
here and filled in once the countries exist — at database creation and on every core
update.

Only a group with no members is filled. A company that has edited a seeded group's
countries keeps its edit; a group it emptied is the one case that gets refilled, and
that group is better archived or deleted than left empty anyway.
"""

from fullfinity.engine.base import get_model

EU = (
    "AUT", "BEL", "BGR", "HRV", "CYP", "CZE", "DNK", "EST", "FIN", "FRA", "DEU", "GRC",
    "HUN", "IRL", "ITA", "LVA", "LTU", "LUX", "MLT", "NLD", "POL", "PRT", "ROU", "SVK",
    "SVN", "ESP", "SWE",
)
EFTA = ("ISL", "LIE", "NOR", "CHE")

SEEDED_COUNTRY_GROUPS = {
    "country_group_eu": EU,
    # The EU plus the EFTA states in the single market (Switzerland is not).
    "country_group_eea": EU + ("ISL", "LIE", "NOR"),
    "country_group_efta": EFTA,
    "country_group_gcc": ("ARE", "BHR", "KWT", "OMN", "QAT", "SAU"),
    "country_group_asean": (
        "BRN", "KHM", "IDN", "LAO", "MYS", "MMR", "PHL", "SGP", "THA", "VNM",
    ),
    "country_group_usmca": ("CAN", "MEX", "USA"),
}


async def fill_seeded_country_groups():
    """Link each shipped group that has no countries yet to its member states."""
    CountryGroup = get_model("CountryGroup")
    Country = get_model("Country")
    groups = await CountryGroup.filter(identifier__in=list(SEEDED_COUNTRY_GROUPS)).all()
    if not groups:
        return
    await groups.fetch_related("countries")
    empty = [g for g in groups if not g.countries]
    if not empty:
        return
    codes = {code for g in empty for code in SEEDED_COUNTRY_GROUPS[g.identifier]}
    by_code = {c.code: c.id for c in await Country.filter(code__in=list(codes)).all()}
    if not by_code:
        return  # countries not generated yet; the next call fills them
    for group in empty:
        ids = [by_code[c] for c in SEEDED_COUNTRY_GROUPS[group.identifier] if c in by_code]
        if ids:
            await group.update(countries=[["link", ids]])
