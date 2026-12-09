"""MicrobiomeRepo cohorts as GTDB R232 MR feature dicts, shared by the GTDB MR bundle builders.

Healthy adults follow the healthy-reference selection (``prepare_mrepo_reference``); patient
cohorts use the same adult, intervention, identity and QC rules (medication is expected in
patients and not excluded; explicit current antibiotic use still is).  Species and genus values
are the MicrobiomeRepo relative abundances (% of root coverage) kept by the detected
truncation floor; the target is truncated identically at scoring time.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import prepare_mrepo_reference as reference  # noqa: E402
from wgs_agent.reporting import disease_risk  # noqa: E402

GENUS_COLUMNS = ("sample_key", "genus", "relabund", "coverage", "taxonomy_db", "taxonomy_version", "sandpiper_version")
_REGEX_CATEGORIES = ("cardiometabolic_other", "neurological_psychiatric", "autoimmune_inflammatory", "liver_disease",
                     "kidney_disease", "other_disease")
# MicrobiomeRepo patient cohorts: (health_condition values, regex on the curated detail/name, label).
PATIENT_GROUPS: dict[str, tuple[tuple[str, ...], str | None, str]] = {
    "type2_diabetes": (("type2_diabetes",), None, "2型糖尿病"),
    "ibd": (("crohns_disease", "ulcerative_colitis", "ibd_unspecified"), None, "炎症性肠病"),
    "obesity": (("obesity",), None, "肥胖"),
    "liver_disease": (("liver_disease",), None, "肝脏疾病"),
    "liver_fibrosis_cirrhosis": (("liver_disease",), r"cirrho|fibros", "肝纤维化/肝硬化"),
    "alcoholic_liver_disease": (("liver_disease",), r"alcohol", "酒精性肝病"),
    "coronary_atherosclerosis": (_REGEX_CATEGORIES, r"coronary|atheroscl|isch(?:a)?emic heart|\bacvd\b|\bcad\b", "冠心病/动脉粥样硬化"),
    "hypertension": (_REGEX_CATEGORIES, r"hypertens", "高血压"),
    "heart_failure": (_REGEX_CATEGORIES, r"heart failure", "心力衰竭"),
    "atrial_fibrillation": (_REGEX_CATEGORIES, r"atrial fibrillation", "心房颤动"),
    "stroke": (_REGEX_CATEGORIES, r"stroke", "卒中"),
    "schizophrenia": (_REGEX_CATEGORIES, r"schizophren", "精神分裂症"),
    "depression": (_REGEX_CATEGORIES, r"depress", "抑郁症"),
    "bipolar_disorder": (_REGEX_CATEGORIES, r"bipolar", "双相情感障碍"),
    "parkinson": (_REGEX_CATEGORIES, r"parkinson", "帕金森病"),
    "alzheimer": (_REGEX_CATEGORIES, r"alzheimer", "阿尔茨海默病"),
    "multiple_sclerosis": (_REGEX_CATEGORIES, r"multiple sclerosis", "多发性硬化"),
    "rheumatoid_arthritis": (_REGEX_CATEGORIES, r"rheumatoid", "类风湿关节炎"),
    "psoriasis": (_REGEX_CATEGORIES, r"psoria", "银屑病"),
    "gout": (_REGEX_CATEGORIES, r"\bgout", "痛风"),
    "hyperlipidaemia": (_REGEX_CATEGORIES, r"hyperlipid|dyslipid|hypercholesterol", "高脂血症"),
}
# FinnGen endpoint -> MicrobiomeRepo patient cohort (first qualifying one wins; >=30 subjects, >=2 studies).
ENDPOINT_GROUPS: dict[str, tuple[str, ...]] = {
    "T2D": ("type2_diabetes",), "T2D_WIDE": ("type2_diabetes",), "K11_IBD_STRICT": ("ibd",),
    "E4_OBESITY": ("obesity",), "K11_LIVER": ("liver_disease",), "K11_FIBROCHIRLIV": ("liver_fibrosis_cirrhosis",),
    "K11_ALCOLIV": ("alcoholic_liver_disease",), "I9_CORATHER": ("coronary_atherosclerosis",),
    "I9_CHD": ("coronary_atherosclerosis",), "I9_IHD": ("coronary_atherosclerosis",), "I9_HYPTENS": ("hypertension",),
    "I9_HYPTENSESS": ("hypertension",), "I9_HEARTFAIL": ("heart_failure",), "I9_AF": ("atrial_fibrillation",),
    "I9_STR": ("stroke",), "F5_SCHZPHR": ("schizophrenia",), "F5_DEPRESSIO": ("depression",),
    "F5_BIPO": ("bipolar_disorder",), "G6_PARKINSON": ("parkinson",), "G6_ALZHEIMER": ("alzheimer",),
    "G6_MS": ("multiple_sclerosis",), "M13_RHEUMA": ("rheumatoid_arthritis",), "L12_PSORIASIS": ("psoriasis",),
    "M13_GOUT": ("gout",), "E4_HYPERLIPNAS": ("hyperlipidaemia",),
}
# Shown to consumers as is, like the cMD labels; the source is in the item's provider and the manifest.
PATIENT_LABELS = {group: label for group, (_c, _r, label) in PATIENT_GROUPS.items()}


@dataclass
class FeatureCohort:
    """Only ``labels`` (sample_id, study_id, subject_id, group, country) is used by ``train``."""
    labels: list[dict]


def source_files(source_dir: Path, names) -> dict:
    result = {}
    for name in names:
        path = source_dir / name
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(8 * 1024 * 1024), b""):
                digest.update(block)
        result[name] = {"sha256": digest.hexdigest(), "bytes": path.stat().st_size}
    return result


def truncation(source_dir: Path) -> dict:
    species = reference.detect_truncation(source_dir / reference.SPECIES_FILE, "species", reference.UNASSIGNED)
    genus = reference.detect_truncation(source_dir / reference.GENUS_FILE, "genus", reference.UNASSIGNED_GENUS)
    return {rank: {"min_relabund": floor["min_relabund"], "min_coverage": floor["min_coverage"],
                   "observed_min_relabund": floor["observed_min_relabund"],
                   "observed_min_coverage": floor["observed_min_coverage"]}
            for rank, floor in (("species", species), ("genus", genus))}


def _kept(relabund, coverage, floor) -> bool:
    return (relabund is not None and relabund > 0 and relabund >= floor["min_relabund"] * (1 - 1e-9)
            and (coverage is None or coverage >= floor["min_coverage"] * (1 - 1e-9)))


def read_genus(path: Path, keys: set[str], floor: dict) -> dict[str, dict[str, float]]:
    pq, _ = reference._pyarrow()
    names = set(pq.read_schema(path).names)
    if any(c not in names for c in GENUS_COLUMNS):
        raise ValueError("MicrobiomeRepo genus table lacks required columns")
    columns = pq.read_table(path, columns=list(GENUS_COLUMNS), filters=[("sample_key", "in", sorted(keys))]).to_pydict()
    sources = set(zip(columns["taxonomy_db"], columns["taxonomy_version"], columns["sandpiper_version"]))
    if sources and sources != {reference.EXPECTED_PROFILE_SOURCE}:
        raise ValueError(f"unexpected genus profile source {sorted(sources)}")
    result: dict[str, dict[str, float]] = {}
    for sample, name, value, coverage in zip(columns["sample_key"], columns["genus"], columns["relabund"], columns["coverage"]):
        if name == reference.UNASSIGNED_GENUS:
            continue
        if not str(name).startswith("g__"):
            raise ValueError(f"unexpected genus label {name!r}")
        value, coverage = reference._number(value), reference._number(coverage)
        if _kept(value, coverage, floor):
            key = str(name)[3:].replace("_", " ").casefold().strip()
            result.setdefault(sample, {})[key] = result.get(sample, {}).get(key, 0.0) + 100 * value
    return result


def species_percent(profile: dict, floor: dict) -> dict[str, float]:
    return {key: 100 * value for key, value in profile["species"].items()
            if _kept(value, profile["coverage"].get(key), floor)}


def load_feature_cohort(source_dir: Path, *, countries=None, antibiotics_policy="no_or_unrecorded", age_policy="numeric",
                        min_health_confidence=0.7, min_known_species_fraction=0.5, min_species=10,
                        min_reads=1_000_000, patients=True):
    """(FeatureCohort, feature dicts, truncation, summary) for the healthy adults and patient cohorts."""
    floors = truncation(source_dir)
    options = dict(age_policy=age_policy, min_health_confidence=min_health_confidence,
                   min_known_species_fraction=min_known_species_fraction, min_species=min_species,
                   min_reads=min_reads, countries=countries)
    healthy, healthy_profiles, excluded, _ = reference.select_subjects(
        source_dir, antibiotics_policy=antibiotics_policy, **options)
    groups = [("healthy", healthy, healthy_profiles)]
    patient_summary = {}
    if patients:
        for group, (conditions, pattern, _label) in PATIENT_GROUPS.items():
            selected, profiles, _excluded, _ = reference.select_subjects(
                source_dir, conditions=conditions, antibiotics_policy="no_or_unrecorded", check_medication=False,
                **options)
            if pattern:
                regex = re.compile(pattern, re.I)
                selected = {key: row for key, row in selected.items()
                            if regex.search(reference._text(row.get("health_condition_detail")) + " "
                                            + reference._text(row.get("health_condition_name")))}
            patient_summary[group] = {"n": len(selected), "n_studies": len({key[0] for key in selected})}
            groups.append((group, selected, profiles))
    keys = {row["sample_key"] for _group, selected, _p in groups for row in selected.values()}
    genus = read_genus(source_dir / reference.GENUS_FILE, keys, floors["genus"]) if keys else {}
    labels, features = [], []
    for group, selected, profiles in groups:
        for (study, person), row in sorted(selected.items()):
            species = species_percent(profiles[row["sample_key"]], floors["species"])
            if not species or not math.isfinite(sum(species.values())):
                continue
            labels.append({"sample_id": f"{study}::{row['sample_key']}", "study_id": study, "subject_id": person,
                           "group": group, "country": reference.COUNTRY_ALPHA3.get(reference._text(row.get("country")).upper(), "")})
            features.append(disease_risk.gtdb_profile_features(species, genus.get(row["sample_key"], {})))
    summary = {"healthy_exclusions": dict(sorted(excluded.items())), "patients": patient_summary,
               "group_counts": {group: sum(1 for row in labels if row["group"] == group) for group, *_ in groups}}
    return FeatureCohort(labels), features, floors, summary
