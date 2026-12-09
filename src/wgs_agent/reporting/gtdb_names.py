"""GTDB R232 <-> MetaPhlAn (NCBI) species names, shared by reporting and the consumer web.

``mpa_name`` maps a GTDB R232 species (suffixes such as ``_A`` or `` D`` ignored) to the
MetaPhlAn spelling; MetaPhlAn names pass through unchanged, so applying it to both sides
of a comparison gives a common key.  Species that GTDB R232 splits into several branches
(e.g. *Faecalibacterium prausnitzii* -> *F. duncaniae*, *F. longum*, ...) map to the same
MetaPhlAn name: a single branch is never the whole MetaPhlAn species, and callers must say so
(``split_branches``).

``MR_R232_BRIDGE`` renames the older GTDB release used by the MR summary statistics to R232
(checked against the MicrobiomeRepo R232 species/genus lists).
"""
from __future__ import annotations

import re
from collections import defaultdict

# GTDB R232 (and earlier GTDB) species -> MetaPhlAn species.
R232_TO_MPA: dict[str, str] = {
    # Eubacterium rectale moved to Agathobacter (older GTDB) and to Roseburia in R232.
    "roseburia rectalis": "eubacterium rectale",
    "agathobacter rectalis": "eubacterium rectale",
    "faecalibacterium prausnitzii": "faecalibacterium prausnitzii",
    "faecalibacterium duncaniae": "faecalibacterium prausnitzii",
    "faecalibacterium longum": "faecalibacterium prausnitzii",
    "faecalibacterium taiwanense": "faecalibacterium prausnitzii",
    "methanocatella smithii": "methanobrevibacter smithii",
    "mediterraneibacter gnavus": "ruminococcus gnavus",
    "allocoprococcus comes": "coprococcus comes",
    "bariatricus comes": "coprococcus comes",
    "anaerobutyricum hallii": "eubacterium hallii",
    "anaerobutyricum soehngenii": "eubacterium hallii",
    "lachnospira eligens": "eubacterium eligens",
    "ruminiclostridium siraeum": "eubacterium siraeum",
    "holdemanella biformis": "eubacterium biforme",
    "segatella copri": "prevotella copri",
    "phocaeicola vulgatus": "bacteroides vulgatus",
    "phocaeicola dorei": "bacteroides dorei",
    "phocaeicola massiliensis": "bacteroides massiliensis",
    "phocaeicola plebeius": "bacteroides plebeius",
    "phocaeicola coprocola": "bacteroides coprocola",
    "phocaeicola coprophilus": "bacteroides coprophilus",
    "phocaeicola sartorii": "bacteroides sartorii",
    "phocaeicola salanitronis": "bacteroides salanitronis",
    "mediterraneibacter torques": "ruminococcus torques",
    "mediterraneibacter lactaris": "ruminococcus lactaris",
    "mediterraneibacter faecis": "ruminococcus faecis",
    "blautia obeum": "ruminococcus obeum",
    "enterocloster bolteae": "clostridium bolteae",
    "enterocloster citroniae": "clostridium citroniae",
    "enterocloster clostridioformis": "clostridium clostridioforme",
    "enterocloster lavalensis": "clostridium lavalense",
    "enterocloster aldenensis": "clostridium aldenense",
    "enterocloster asparagiformis": "clostridium asparagiforme",
    "thomasclavelia ramosa": "clostridium ramosum",
    "hungatella hathewayi": "clostridium hathewayi",
    "intestinibacter bartlettii": "clostridium bartlettii",
    "lactiplantibacillus plantarum": "lactobacillus plantarum",
    "lacticaseibacillus rhamnosus": "lactobacillus rhamnosus",
    "lacticaseibacillus paracasei": "lactobacillus paracasei",
    "lacticaseibacillus casei": "lactobacillus casei",
    "limosilactobacillus reuteri": "lactobacillus reuteri",
    "limosilactobacillus fermentum": "lactobacillus fermentum",
    "limosilactobacillus mucosae": "lactobacillus mucosae",
    "ligilactobacillus salivarius": "lactobacillus salivarius",
    "ligilactobacillus ruminis": "lactobacillus ruminis",
}
# MetaPhlAn names that MetaPhlAn itself spells differently between releases.
MPA_SYNONYMS: dict[str, str] = {
    "erysipelatoclostridium ramosum": "clostridium ramosum",
}

# MR traits (older GTDB) -> GTDB R232, species and genus.
MR_R232_BRIDGE: dict[str, str] = {
    "agathobacter rectalis": "roseburia rectalis",
    "bariatricus comes": "allocoprococcus comes",
    "dysosmobacter welbionis": "oscillibacter welbionis",
}
MR_R232_GENUS_BRIDGE: dict[str, str] = {
    "agathobacter": "roseburia",
    "bariatricus": "allocoprococcus",
    "dysosmobacter": "oscillibacter",
}
# Misspellings in the MR source tables.
MR_TYPOS: dict[str, str] = {"instestinimonas gabonensis": "intestinimonas gabonensis"}

_ACCESSION = re.compile(r"^(?:GC[AF]_\d+(?:\.\d+)?)$", re.I)


def strip_suffix(name: object) -> str:
    """'s__Blautia_A wexlerae' / 'Faecalibacterium prausnitzii D' / 'Blautia A, GCA_1' -> 'blautia wexlerae'."""
    text = str(name or "").split(",")[0].strip()
    for part in text.split("|"):
        if part.startswith(("s__", "g__")):
            text = part
    text = re.sub(r"^[sg]__", "", text).replace("_", " ").casefold()
    tokens = [t for t in text.split() if not _ACCESSION.match(t)]
    return " ".join(t for i, t in enumerate(tokens) if i == 0 or not (len(t) <= 2 and t.isalpha()))


def mpa_name(name: object) -> str:
    """Common MetaPhlAn-style key for a GTDB R232 or MetaPhlAn species name."""
    key = strip_suffix(name)
    key = R232_TO_MPA.get(key, key)
    return MPA_SYNONYMS.get(key, key)


def split_branches(names) -> dict[str, list[str]]:
    """MetaPhlAn key -> the distinct GTDB names that map onto it (only keys with >1 branch)."""
    groups: dict[str, set[str]] = defaultdict(set)
    for name in names:
        groups[mpa_name(name)].add(strip_suffix(name))
    return {key: sorted(values) for key, values in groups.items() if len(values) > 1}


def mr_species_r232(name: object) -> str:
    """An MR species trait name in GTDB R232 terms (suffix-free key)."""
    key = strip_suffix(name)
    key = " ".join(key.split()[:2])
    key = MR_TYPOS.get(key, key)
    return MR_R232_BRIDGE.get(key, key)


def mr_genus_r232(name: object) -> str:
    key = strip_suffix(name).split()[0] if strip_suffix(name) else ""
    return MR_R232_GENUS_BRIDGE.get(key, key)
