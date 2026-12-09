"""Build an immutable MicrobiomeRepo healthy-control bundle from its catalog parquet files.

Inputs (one directory): ``catalog_sample_metadata_wide.parquet`` and
``all_samples_species_long.parquet`` (Sandpiper 2.0.1, GTDB R232 species profiles).
The output has the same audited layout as the cMD bundle (manifest.json, metadata.tsv,
species_abundance.tsv) and is validated by ``wgs_agent.reporting.mrepo.load_bundle``.
Requires pyarrow (``.venv/bin/python -m pip install pyarrow``); it is only needed here.

The MicrobiomeRepo export drops species rows below a relative-abundance / coverage floor
(currently 0.001 and 0.35).  The floor is detected from the source and stored in
``selection_criteria.qc`` so that the target profile is truncated the same way.
``known_species_fraction`` is ``1 - unassigned_at_species`` (the truncated tail still
counts as species-level coverage).

The selection helpers (``select_subjects``) are shared with the GTDB MR bundle builders.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import statistics
import sys
import tempfile

from wgs_agent.reporting import mrepo
from wgs_agent.reporting.population_reference import (
    DEFAULT_AGE_BANDS, age_band, depth_distribution, present, species_key, stratum_counts, validate_stratification,
)

METADATA_FILE = "catalog_sample_metadata_wide.parquet"
SPECIES_FILE = "all_samples_species_long.parquet"
GENUS_FILE = "all_samples_genus_long.parquet"
METADATA_COLUMNS = (
    "sample_key", "study_accession", "biosample_accession", "secondary_sample", "body_site_code", "sample_type",
    "has_dna", "release_retired", "package_added", "health_condition", "health_condition__confidence",
    "health_condition__route", "health_condition_detail", "health_condition_name", "age_at_collection_days",
    "age_at_collection_days__confidence", "age_category", "age_category_basis", "sample_life_stage", "sex", "country",
    "bmi", "antibiotic_exposure", "antibiotic_exposure__confidence", "intervention", "intervention_detail",
    "medication", "family_role", "in_infant_catalog", "person_key", "days_since_first_sample", "collection_date",
    "seq_reads", "seq_gbp",
)
SPECIES_COLUMNS = ("sample_key", "species", "relabund", "coverage", "taxonomy_db", "taxonomy_version", "sandpiper_version")
EXPECTED_PROFILE_SOURCE = ("GTDB", "R232", "2.0.1")
UNASSIGNED = "unassigned_at_species"
UNASSIGNED_GENUS = "unassigned_at_genus"
# Currently pregnant or lactating; "non-pregnant" and "pregnancy history" do not exclude.
PREGNANCY = re.compile(r"(?<!non-)(?<!non )(?<!not )\bpregnan(?!cy history)|lactat|postpartum|breastfeeding mother"
                       r"|(?<!未)孕期|哺乳期", re.I)
INTERVENTION_DETAIL = re.compile(r"antibiotic|bowel|deworm", re.I)
# Medication classes that indicate a treated condition or directly perturb the gut microbiome.
DISEASE_MEDICATION = re.compile(
    r"antidiabetic|laxative|(?<![a-z])ppi(?![a-z])|antidepressant|antipsychotic|statin|antihypertensive", re.I)
NON_ADULT_STAGES = frozenset({"neonate", "infant", "child", "adolescent"})
MAXIMUM_AGE = 90
MIN_FIELD_CONFIDENCE = 0.7
# A minimum relabund at or above this means the export was truncated at that floor.
TRUNCATION_DETECTION_FLOOR = 1e-4
DAYS_PER_YEAR = 365.25
_DATE = re.compile(r"^\s*(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?")
# ISO 3166-1 alpha-2 -> alpha-3, as used by cMD.  Alpha-3 also keeps Namibia ("NA") from
# being read as a missing value.  Codes outside this table are left blank and counted.
COUNTRY_ALPHA3 = dict(item.split(":") for item in (
    "AE:ARE AO:AGO AR:ARG AT:AUT AU:AUS BB:BRB BD:BGD BE:BEL BF:BFA BG:BGR BI:BDI BL:BLM BN:BRN BO:BOL BR:BRA "
    "BS:BHS BW:BWA BZ:BLZ CA:CAN CD:COD CF:CAF CG:COG CH:CHE CI:CIV CL:CHL CM:CMR CN:CHN CO:COL CR:CRI CY:CYP "
    "CZ:CZE DE:DEU DK:DNK DO:DOM DZ:DZA EC:ECU EE:EST EG:EGY ES:ESP ET:ETH FI:FIN FJ:FJI FM:FSM FR:FRA GA:GAB "
    "GB:GBR GE:GEO GF:GUF GH:GHA GM:GMB GN:GIN GP:GLP GR:GRC GT:GTM GW:GNB HK:HKG HN:HND HR:HRV HT:HTI HU:HUN "
    "ID:IDN IE:IRL IL:ISR IN:IND IQ:IRQ IR:IRN IS:ISL IT:ITA JE:JEY JM:JAM JO:JOR JP:JPN KE:KEN KH:KHM KR:KOR "
    "KW:KWT KZ:KAZ LA:LAO LB:LBN LK:LKA LR:LBR LT:LTU LU:LUX LV:LVA LY:LBY MA:MAR MD:MDA MG:MDG ML:MLI MM:MMR "
    "MN:MNG MO:MAC MT:MLT MW:MWI MX:MEX MY:MYS MZ:MOZ NA:NAM NE:NER NG:NGA NI:NIC NL:NLD NO:NOR NP:NPL NZ:NZL "
    "OM:OMN PA:PAN PE:PER PG:PNG PH:PHL PK:PAK PL:POL PR:PRI PT:PRT PY:PRY QA:QAT RO:ROU RS:SRB RU:RUS RW:RWA "
    "SA:SAU SB:SLB SD:SDN SE:SWE SG:SGP SH:SHN SI:SVN SK:SVK SL:SLE SN:SEN SR:SUR SS:SSD SV:SLV TC:TCA TH:THA "
    "TN:TUN TO:TON TR:TUR TW:TWN TZ:TZA UA:UKR UG:UGA US:USA UY:URY UZ:UZB VE:VEN VN:VNM VU:VUT ZA:ZAF ZM:ZMB "
    "ZW:ZWE").split())


def _pyarrow():
    try:
        import pyarrow.compute as pc
        import pyarrow.parquet as pq
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError("MicrobiomeRepo 建包需要 pyarrow：.venv/bin/python -m pip install pyarrow") from exc
    return pq, pc


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _version_key(value: str):
    return tuple(int(part) if part.isdigit() else 0 for part in re.split(r"[.\-]", value or "0"))


def collection_start(value) -> tuple:
    """Comparable start date of a mixed-format collection date ('2016/2017', '2013-01/2014-05', '2018')."""
    match = _DATE.match(_text(value).split("/")[0])
    if not match:
        return (math.inf,)
    return (int(match[1]), int(match[2] or 1), int(match[3] or 1))


def eligibility(row: dict, *, antibiotics_policy: str, age_policy: str, min_health_confidence: float,
                conditions=(mrepo.PHENOTYPE,), check_medication: bool = True):
    """Return None when the metadata row is eligible, else the first failing criterion."""
    if row.get("release_retired") not in (None, ""):
        return "retired"
    if row.get("body_site_code") != "gut_stool" or row.get("health_condition") not in conditions:
        return "not_selected_condition"
    if row.get("sample_type") != "specimen":
        return "not_specimen"
    if row.get("has_dna") is not True:
        return "no_dna"
    confidence = _number(row.get("health_condition__confidence"))
    if confidence is None or confidence < min_health_confidence:
        return "low_health_label_confidence"
    if PREGNANCY.search(_text(row.get("health_condition_detail")) + " " + _text(row.get("health_condition_name"))):
        return "pregnancy_or_lactation"
    intervention = _text(row.get("intervention")).casefold()
    if intervention and intervention != "no_intervention":
        return "intervention"
    if INTERVENTION_DETAIL.search(_text(row.get("intervention_detail"))):
        return "intervention_detail"
    if check_medication and DISEASE_MEDICATION.search(_text(row.get("medication"))):
        return "disease_medication"
    if _text(row.get("family_role")).casefold() == "mother" and row.get("in_infant_catalog") is True:
        return "perinatal_mother"
    if (_text(row.get("sample_life_stage")).casefold() in NON_ADULT_STAGES
            or _text(row.get("age_category")).casefold() == "child"):
        return "non_adult_life_stage"
    days = _number(row.get("age_at_collection_days"))
    if days is not None:
        if days < 18 * DAYS_PER_YEAR:
            return "under_18"
        if days > MAXIMUM_AGE * DAYS_PER_YEAR:
            return "over_90"
        age_confidence = _number(row.get("age_at_collection_days__confidence"))
        if age_policy == "numeric" and (age_confidence is None or age_confidence < MIN_FIELD_CONFIDENCE):
            return "low_age_confidence"
    elif not (age_policy == "numeric_or_life_stage" and row.get("age_category") in {"adult", "elderly"}):
        return "age_unknown"
    antibiotics = _text(row.get("antibiotic_exposure")).casefold()
    if antibiotics == "yes" or (antibiotics_policy == "no" and antibiotics != "no"):
        return "antibiotics"
    if antibiotics_policy == "no":
        antibiotics_confidence = _number(row.get("antibiotic_exposure__confidence"))
        if antibiotics_confidence is None or antibiotics_confidence < MIN_FIELD_CONFIDENCE:
            return "low_antibiotics_confidence"
    # The bundle loader treats NA/unknown/none as missing, so such identities cannot be used.
    if not all(present(row.get(key)) for key in ("study_accession", "person_key", "sample_key")):
        return "missing_identity"
    return None


def read_candidates(metadata_path: Path, *, conditions=(mrepo.PHENOTYPE,), **criteria) -> tuple[list[dict], dict]:
    pq, _ = _pyarrow()
    names = set(pq.read_schema(metadata_path).names)
    missing = [c for c in METADATA_COLUMNS if c not in names]
    if missing:
        raise ValueError("MicrobiomeRepo metadata lacks columns: " + ", ".join(missing))
    table = pq.read_table(metadata_path, columns=list(METADATA_COLUMNS),
                          filters=[("body_site_code", "=", "gut_stool"), ("health_condition", "in", list(conditions))])
    excluded: dict[str, int] = {}
    candidates, seen = [], set()
    for row in table.to_pylist():
        reason = eligibility(row, conditions=conditions, **criteria)
        if not reason and row["sample_key"] in seen:
            reason = "duplicate_sample_record"
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
        else:
            seen.add(row["sample_key"])
            candidates.append(row)
    return candidates, excluded


def detect_truncation(path: Path, column: str, unassigned: str) -> dict:
    """Relative-abundance / coverage floor of a MicrobiomeRepo long table (0 = not truncated)."""
    pq, pc = _pyarrow()
    table = pq.read_table(path, columns=[column, "relabund", "coverage"])
    keep = pc.not_equal(table[column], unassigned)
    observed_relabund = pc.min(pc.filter(table["relabund"], keep)).as_py()
    observed_coverage = pc.min(pc.filter(table["coverage"], keep)).as_py()
    truncated = observed_relabund is not None and observed_relabund >= TRUNCATION_DETECTION_FLOOR
    return {"observed_min_relabund": observed_relabund, "observed_min_coverage": observed_coverage,
            "min_relabund": float(observed_relabund) if truncated else 0.0,
            "min_coverage": float(observed_coverage or 0.0) if truncated else 0.0}


def read_profiles(species_path: Path, keys: set[str]) -> dict[str, dict]:
    pq, _ = _pyarrow()
    names = set(pq.read_schema(species_path).names)
    if any(c not in names for c in SPECIES_COLUMNS):
        raise ValueError("MicrobiomeRepo species table lacks required columns")
    columns = pq.read_table(species_path, columns=list(SPECIES_COLUMNS),
                            filters=[("sample_key", "in", sorted(keys))]).to_pydict()
    sources = set(zip(columns["taxonomy_db"], columns["taxonomy_version"], columns["sandpiper_version"]))
    if sources and sources != {EXPECTED_PROFILE_SOURCE}:
        raise ValueError(f"unexpected profile source {sorted(sources)}; expected {EXPECTED_PROFILE_SOURCE}")
    profiles: dict[str, dict] = {}
    for sample, name, value, coverage in zip(columns["sample_key"], columns["species"], columns["relabund"],
                                             columns["coverage"]):
        number = _number(value)
        if number is None or number < 0:
            raise ValueError(f"invalid relative abundance for {sample}")
        entry = profiles.setdefault(sample, {"species": {}, "coverage": {}, "names": {}, "unassigned": 0.0})
        if name == UNASSIGNED:
            entry["unassigned"] += number
            continue
        if not str(name).startswith("s__"):
            raise ValueError(f"unexpected species label {name!r}")
        key = species_key(name)
        if key in entry["species"]:
            raise ValueError(f"duplicate species {name!r} in {sample}")
        entry["species"][key] = number
        entry["coverage"][key] = _number(coverage)
        entry["names"][key] = str(name)
    return profiles


def quality(profile: dict | None, row: dict, *, min_known_species_fraction: float, min_species: int,
            min_reads: float):
    if profile is None:
        return "missing_profile", None
    known = math.fsum(profile["species"].values())
    if known <= 0:
        return "no_species_coverage", None
    # The export drops species below the truncation floor, so their coverage is neither listed
    # nor unassigned: the true species-level share is 1 - unassigned.
    fraction = min(1.0, max(0.0, 1.0 - profile["unassigned"]))
    detected = sum(v > 0 for v in profile["species"].values())
    reads = _number(row.get("seq_reads"))
    if fraction < min_known_species_fraction:
        return "low_known_species_fraction", None
    if detected < min_species:
        return "too_few_species", None
    if reads is None or reads < min_reads:
        return "low_or_unknown_depth", None
    return None, {"known_species_fraction": fraction, "n_species_detected": detected, "species_sum": known,
                  "truncated_tail": max(0.0, fraction - known)}


def _priority(row):
    days = _number(row.get("days_since_first_sample"))
    return (days if days is not None else math.inf, collection_start(row.get("collection_date")), row["sample_key"])


def select_subjects(source_dir: Path, *, conditions=(mrepo.PHENOTYPE,), antibiotics_policy="no", age_policy="numeric",
                    min_health_confidence=0.7, min_known_species_fraction=0.5, min_species=10, min_reads=1_000_000,
                    check_medication=True, countries=None):
    """Eligible, QC-passing, one-per-subject rows (earliest sample) plus their species profiles."""
    candidates, excluded = read_candidates(
        source_dir / METADATA_FILE, conditions=tuple(conditions), antibiotics_policy=antibiotics_policy,
        age_policy=age_policy, min_health_confidence=min_health_confidence, check_medication=check_medication)
    if countries:
        wanted = {code.upper() for code in countries}
        kept = [row for row in candidates if COUNTRY_ALPHA3.get(_text(row.get("country")).upper()) in wanted]
        excluded["other_country"] = len(candidates) - len(kept)
        candidates = kept
    profiles = read_profiles(source_dir / SPECIES_FILE, {row["sample_key"] for row in candidates}) if candidates else {}
    passing = []
    for row in candidates:
        reason, summary = quality(profiles.get(row["sample_key"]), row,
                                  min_known_species_fraction=min_known_species_fraction,
                                  min_species=min_species, min_reads=min_reads)
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
        else:
            passing.append({**row, **summary})
    selected: dict[tuple[str, str], dict] = {}
    for row in sorted(passing, key=_priority):
        key = (_text(row["study_accession"]), _text(row["person_key"]))
        if key in selected:
            excluded["repeat_sample_same_subject"] = excluded.get("repeat_sample_same_subject", 0) + 1
        else:
            selected[key] = row
    return selected, profiles, excluded, len(candidates)


def _criteria(args: dict, truncation: dict) -> dict:
    return {"minimum_age": 18, "maximum_age": MAXIMUM_AGE, "age_policy": args["age_policy"],
            "health_condition": mrepo.PHENOTYPE, "body_site_code": "gut_stool", "sample_type": "specimen",
            "nucleic_acid": "DNA", "antibiotics_current_use": args["antibiotics_policy"],
            "exclude_pregnancy_or_lactation": True, "exclude_retired_records": True,
            "exclude_interventions": "intervention not empty/no_intervention, or intervention_detail ~ antibiotic|bowel|deworm",
            "exclude_disease_medication": DISEASE_MEDICATION.pattern,
            "exclude_perinatal_mothers": "family_role=mother in the infant catalog",
            "exclude_non_adult_life_stage": sorted(NON_ADULT_STAGES) + ["age_category=child"],
            "min_age_confidence": MIN_FIELD_CONFIDENCE if args["age_policy"] == "numeric" else None,
            "min_antibiotics_confidence": MIN_FIELD_CONFIDENCE if args["antibiotics_policy"] == "no" else None,
            "deduplicate_by": ["study_id", "subject_id"],
            "identity": "study_accession + MicrobiomeRepo person_key (person_key is only unique within a study)",
            "repeat_selection": ("earliest days_since_first_sample, then collection start date "
                                 "(mixed formats parsed), then sample_key, among QC-passing profiles"),
            "qc": {"min_health_condition_confidence": args["min_health_confidence"],
                   "min_known_species_fraction": args["min_known_species_fraction"],
                   "known_species_fraction": "1 - unassigned_at_species",
                   "min_species": args["min_species"], "min_reads": args["min_reads"],
                   "min_species_relabund": truncation["min_relabund"],
                   "min_species_coverage": truncation["min_coverage"]}}


def build(source_dir: Path, output: Path, *, source_version: str, stratify_by=(), age_band_boundaries=DEFAULT_AGE_BANDS,
          antibiotics_policy="no", age_policy="numeric", min_health_confidence=0.7,
          min_known_species_fraction=0.5, min_species=10, min_reads=1_000_000):
    stratify_by, age_band_boundaries = list(stratify_by), [float(v) for v in age_band_boundaries]
    validate_stratification(stratify_by, age_band_boundaries)
    if antibiotics_policy not in mrepo.ANTIBIOTICS_POLICIES or age_policy not in mrepo.AGE_POLICIES:
        raise ValueError("unknown selection policy")
    if not str(source_version).strip():
        raise ValueError("source version required")
    metadata_path, species_path = source_dir / METADATA_FILE, source_dir / SPECIES_FILE
    source_files = {path.name: {"sha256": _sha256(path), "bytes": path.stat().st_size}
                    for path in (metadata_path, species_path)}
    truncation = detect_truncation(species_path, "species", UNASSIGNED)
    options = dict(antibiotics_policy=antibiotics_policy, age_policy=age_policy,
                   min_health_confidence=min_health_confidence,
                   min_known_species_fraction=min_known_species_fraction, min_species=min_species, min_reads=min_reads)
    criteria = _criteria(options, truncation)
    if output.exists():
        manifest = mrepo.load_bundle(output)[0]
        same = (manifest.get("selection_criteria") == criteria and manifest.get("stratify_by") == stratify_by
                and manifest.get("age_band_boundaries") == age_band_boundaries
                and manifest.get("source_files") == source_files
                and manifest.get("source_package_version") == source_version)
        if not same:
            raise ValueError("output already holds a bundle built with different inputs; choose a new directory")
        return {"status": "already_built", "n_subjects": manifest["n_subjects"], "output": str(output)}

    selected, profiles, excluded, n_candidates = select_subjects(source_dir, **options)
    if len(selected) < 30:
        raise ValueError("insufficient eligible independent controls")

    labels, matrix, names, unmapped_countries, tails = [], {}, {}, 0, []
    for (study, person), row in sorted(selected.items()):
        sid = f"{study}::{row['sample_key']}"
        profile = profiles[row["sample_key"]]
        total = row["species_sum"]
        tails.append(row["truncated_tail"])
        matrix[sid] = {k: 100 * v / total for k, v in profile["species"].items() if v > 0}
        for key in matrix[sid]:
            name = profile["names"][key]
            if names.setdefault(key, name) != name:
                raise ValueError(f"species key collision: {names[key]!r} / {name!r}")
        days = _number(row.get("age_at_collection_days"))
        age = f"{days / DAYS_PER_YEAR:.2f}" if days is not None else ""
        country_code = _text(row.get("country")).upper()
        country = COUNTRY_ALPHA3.get(country_code, "")
        unmapped_countries += bool(country_code and not country)
        gbp = _number(row.get("seq_gbp"))
        labels.append({
            "sample_id": sid, "original_sample_id": row["sample_key"], "subject_id": person, "study_id": study,
            "phenotype": mrepo.PHENOTYPE, "source_runs": "",
            "source_samples": ",".join(v for v in (_text(row.get("sample_key")), _text(row.get("biosample_accession")),
                                                   _text(row.get("secondary_sample"))) if v),
            "age": age, "age_category": _text(row.get("age_category")), "age_source": _text(row.get("age_category_basis")),
            "sex": _text(row.get("sex")), "country": country, "BMI": _text(row.get("bmi")), "body_site": "stool",
            "age_band": age_band(age, age_band_boundaries) if age else "",
            "antibiotic_exposure": _text(row.get("antibiotic_exposure")),
            "health_condition_route": _text(row.get("health_condition__route")),
            "health_condition_confidence": _text(row.get("health_condition__confidence")),
            "known_species_fraction": f"{row['known_species_fraction']:.6g}",
            "n_species_detected": row["n_species_detected"],
            "number_reads": str(int(_number(row["seq_reads"]))),
            "number_bases": str(int(round(gbp * 1e9))) if gbp is not None and gbp > 0 else ""})
    counts = stratum_counts(labels, stratify_by, age_band_boundaries)
    for key, count in sorted(counts.items()):
        print(json.dumps({"stratum": json.loads(key), "n_subjects": count,
                          "available_before_self_exclusion": count >= 30}, ensure_ascii=False), file=sys.stderr)
    features = sorted(names)
    package_versions = sorted({_text(r.get("package_added")) for r in selected.values() if _text(r.get("package_added"))},
                              key=_version_key)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mrepo-build-", dir=output.parent) as directory:
        stage = Path(directory) / "bundle"
        stage.mkdir(mode=0o750)
        with (stage / "metadata.tsv").open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(labels[0]), delimiter="\t")
            writer.writeheader()
            writer.writerows(labels)
        with (stage / "species_abundance.tsv").open("w", newline="") as handle:
            writer = csv.writer(handle, delimiter="\t")
            writer.writerow(["sample_id", *(names[key] for key in features)])
            for sid in sorted(matrix):
                values = matrix[sid]
                writer.writerow([sid, *(format(values[k], ".12g") if k in values else "0" for k in features)])
        manifest = {
            "schema_version": mrepo.VERSION, "cohort_id": "microbiomerepo-healthy-adult-stool",
            "cohort_version": f"{source_version}-{source_files[METADATA_FILE]['sha256'][:12]}",
            "source_package": mrepo.SOURCE_PACKAGE, "source_package_version": source_version,
            "source_url": mrepo.SOURCE_URL, "profile_source": mrepo.PROFILE_SOURCE,
            "source_files": source_files, "source_package_added_versions": package_versions,
            "pipeline": mrepo.PIPELINE, "source_profiler_minor_version": None,
            "source_pipeline_evidence": "Sandpiper 2.0.x changelog: GTDB R232 community profiles; per-run SingleM pipe versions not published.",
            "target_pipeline": mrepo.TARGET_PIPELINE, "normalization": mrepo.NORMALIZATION, "unit": "%",
            "phenotype": mrepo.PHENOTYPE, "body_site": "stool", "complete_species_profiles": True,
            "feature_level": "species", "taxonomy": mrepo.TAXONOMY, "minimum_subjects": 30,
            "stratify_by": stratify_by, "age_band_boundaries": age_band_boundaries,
            "stratum_subject_counts": counts, "depth_distribution": depth_distribution(labels),
            "selection_criteria": criteria,
            "truncation": {"species": truncation,
                           "truncated_tail_fraction": {"mean": statistics.fmean(tails), "median": statistics.median(tails)}},
            "n_subjects": len(labels), "n_species": len(features), "n_studies": len({r["study_id"] for r in labels}),
            "n_numeric_age": sum(bool(r["age"]) for r in labels), "n_country_unmapped": unmapped_countries,
            "n_candidate_records": n_candidates, "exclusions": dict(sorted(excluded.items())),
            "limitations": list(mrepo.LIMITATIONS),
            "files": {name: mrepo.digest((stage / name).read_bytes()) for name in ("metadata.tsv", "species_abundance.tsv")},
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        mrepo.load_bundle(stage)
        for path in stage.iterdir():
            path.chmod(0o640)
        stage.rename(output)
    return {"status": "built", "output": str(output), "n_subjects": len(labels), "n_species": len(features),
            "n_studies": manifest["n_studies"], "exclusions": manifest["exclusions"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-dir", type=Path, required=True, help=f"directory holding {METADATA_FILE} and {SPECIES_FILE}")
    parser.add_argument("--source-version", required=True, help="MicrobiomeRepo data package version, e.g. 1.35.1")
    parser.add_argument("--output", type=Path, required=True, help="new bundle directory (never overwritten)")
    parser.add_argument("--stratify-by", nargs="+", choices=("country", "sex", "age_band"), default=[])
    parser.add_argument("--age-band-boundaries", nargs="+", type=float, default=list(DEFAULT_AGE_BANDS))
    parser.add_argument("--antibiotics-policy", choices=mrepo.ANTIBIOTICS_POLICIES, default="no")
    parser.add_argument("--age-policy", choices=mrepo.AGE_POLICIES, default="numeric",
                        help="numeric: age_at_collection >= 18; numeric_or_life_stage: also adult/elderly without numeric age")
    parser.add_argument("--min-health-confidence", type=float, default=0.7,
                        help="minimum MicrobiomeRepo confidence of the healthy_control label (0-1)")
    parser.add_argument("--min-known-species-fraction", type=float, default=0.5,
                        help="minimum share of coverage assigned to the species level (also applied to the target)")
    parser.add_argument("--min-species", type=int, default=10, help="minimum detected species (also applied to the target)")
    parser.add_argument("--min-reads", type=float, default=1_000_000, help="minimum sequenced reads of the reference run")
    args = parser.parse_args()
    result = build(args.source_dir, args.output, source_version=args.source_version, stratify_by=args.stratify_by,
                   age_band_boundaries=args.age_band_boundaries, antibiotics_policy=args.antibiotics_policy,
                   age_policy=args.age_policy, min_health_confidence=args.min_health_confidence,
                   min_known_species_fraction=args.min_known_species_fraction, min_species=args.min_species,
                   min_reads=args.min_reads)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
