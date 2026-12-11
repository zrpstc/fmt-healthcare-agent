"""MicrobiomeRepo bundle builder on synthetic parquet inputs (needs pyarrow)."""
import importlib.util
import math
from pathlib import Path

import pytest

from wgs_agent.reporting import mrepo, population_reference as population

ROOT = Path(__file__).parents[1]

pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

spec = importlib.util.spec_from_file_location("prepare_mrepo_reference", ROOT / "scripts/prepare_mrepo_reference.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

# Listed species sum to 0.85 of the root; 0.10 is unassigned, so 0.05 is the truncated tail.
SPECIES_SHARES = (("s__Blautia_A wexlerae", 0.30), ("s__Phocaeicola vulgatus", 0.549), ("s__Rare_B sp1", 0.001))
GENUS_SHARES = (("g__Blautia_A", 0.33), ("g__Phocaeicola", 0.56), ("g__Rare_B", 0.002), ("g__Roseburia", 0.01))


def meta(key, person, **changes):
    row = {column: None for column in builder.METADATA_COLUMNS}
    row.update(sample_key=key, study_accession="PRJ1", biosample_accession=key, body_site_code="gut_stool",
               sample_type="specimen", has_dna=True, health_condition="healthy_control",
               health_condition__confidence=0.85, health_condition__route="R1", age_at_collection_days=40 * 365.25,
               age_at_collection_days__confidence=0.85, age_category="adult", sex="female", country="CN",
               antibiotic_exposure="no", antibiotic_exposure__confidence=0.85, person_key=person,
               days_since_first_sample=0.0, seq_reads=2e7, seq_gbp=3.0, package_added="1.34.0",
               in_infant_catalog=False)
    row.update(changes)
    return row


def species_rows(key, unassigned=0.10, scale=1.0, rare_relabund=0.001):
    rows = []
    for name, share in SPECIES_SHARES:
        value = rare_relabund if name == "s__Rare_B sp1" else share * scale
        rows.append({"sample_key": key, "species": name, "relabund": value,
                     "coverage": 0.35 if name == "s__Rare_B sp1" else value * 400})
    rows.append({"sample_key": key, "species": "unassigned_at_species", "relabund": unassigned, "coverage": unassigned * 400})
    return rows


def genus_rows(key):
    rows = [{"sample_key": key, "genus": name, "relabund": value, "coverage": max(0.35, value * 400)}
            for name, value in GENUS_SHARES]
    rows.append({"sample_key": key, "genus": "unassigned_at_genus", "relabund": 0.098, "coverage": 39.2})
    return rows


def write_source(directory, rows, *, rare_relabund=0.001, skip=()):
    directory.mkdir(parents=True, exist_ok=True)
    species, genus = [], []
    for row in rows:
        key = row["sample_key"]
        if key in skip:
            continue
        low = key.startswith("Slow")
        species += species_rows(key, unassigned=0.70 if low else 0.10, scale=0.3 if low else 1.0, rare_relabund=rare_relabund)
        genus += genus_rows(key)
    for row in species + genus:
        row.update(taxonomy_db="GTDB", taxonomy_version="R232", sandpiper_version="2.0.1")
    pq.write_table(pa.Table.from_pylist(rows), directory / builder.METADATA_FILE)
    pq.write_table(pa.Table.from_pylist(species), directory / builder.SPECIES_FILE)
    pq.write_table(pa.Table.from_pylist(genus), directory / builder.GENUS_FILE)
    return directory


@pytest.fixture
def source(tmp_path):
    rows = [meta(f"S{i}", f"P{i}") for i in range(40)]
    rows[0]["country"] = "NA"
    rows[1].update(days_since_first_sample=None, collection_date="2018")
    rows += [
        meta("S0late", "P0", days_since_first_sample=30.0),       # later sample of P0
        meta("S1early", "P1", days_since_first_sample=None, collection_date="2016/2017"),
        meta("Snonpreg", "C5", health_condition_detail="non-pregnant control woman"),
        meta("Snoint", "C12", intervention="no_intervention"),
        # excluded under every policy
        meta("Schild", "C1", age_at_collection_days=10 * 365.25),
        meta("Sabx", "C2", antibiotic_exposure="yes"),
        meta("Spreg", "C4", health_condition_detail="healthy pregnant women"),
        meta("Sconf", "C6", health_condition__confidence=0.5),
        meta("Sret", "C7", release_retired="R2026.30"),
        meta("Slow", "C9"),                                       # mostly unassigned
        meta("Sna", "NA"),                                        # unusable identity
        meta("Snoprof", "C10"),
        meta("Soral", "C11", body_site_code="oral"),
        meta("Sint", "C13", intervention="probiotic"),
        meta("Sintdet", "C14", intervention_detail="after antibiotics, before probiotic dosing"),
        meta("Smed", "C15", medication="nsaid_or_aspirin;ppi"),
        meta("Smom", "C16", family_role="mother", in_infant_catalog=True),
        meta("Steen", "C17", sample_life_stage="adolescent"),
        meta("Sold", "C18", age_at_collection_days=95 * 365.25),
        # excluded only by the strict (default) policies
        meta("Sunrec", "C3", antibiotic_exposure=None, antibiotic_exposure__confidence=None),
        meta("Sstage", "C8", age_at_collection_days=None, age_at_collection_days__confidence=None),
        meta("Sageconf", "C19", age_at_collection_days__confidence=0.6),
        meta("Sabxconf", "C20", antibiotic_exposure__confidence=0.6),
    ]
    return write_source(tmp_path / "source", rows, skip={"Snoprof"})


def test_collection_dates_in_mixed_formats_are_ordered_by_start():
    assert builder.collection_start("2016/2017") == (2016, 1, 1)
    assert builder.collection_start("2013-01/2014-05") == (2013, 1, 1)
    assert builder.collection_start("2018-03-15") == (2018, 3, 15)
    assert builder.collection_start("2018") < builder.collection_start("2018-02")
    assert builder.collection_start("unknown") == (math.inf,)


def test_builder_applies_contract_and_is_immutable(source, tmp_path):
    population.clear_bundle_cache()
    options = dict(source_version="1.35.1", min_species=2)
    output = tmp_path / "bundle"
    result = builder.build(source, output, **options)
    assert result["status"] == "built" and result["n_subjects"] == 42
    manifest, labels, features, matrix, _ = mrepo.load_bundle(output)
    exclusions = manifest["exclusions"]
    for reason in ("under_18", "pregnancy_or_lactation", "low_health_label_confidence", "retired", "age_unknown",
                   "low_known_species_fraction", "missing_identity", "missing_profile", "intervention",
                   "intervention_detail", "disease_medication", "perinatal_mother", "non_adult_life_stage",
                   "over_90", "low_age_confidence", "low_antibiotics_confidence"):
        assert exclusions.get(reason) == 1, reason
    assert exclusions["antibiotics"] == 2  # explicit "yes" and, under the strict policy, unrecorded
    assert exclusions["repeat_sample_same_subject"] == 2
    by_subject = {row["subject_id"]: row for row in labels}
    assert by_subject["P0"]["original_sample_id"] == "S0" and by_subject["P0"]["country"] == "NAM"
    assert by_subject["P1"]["original_sample_id"] == "S1early"  # "2016/2017" starts before "2018"
    assert {"C5", "C12"} <= set(by_subject) and by_subject["P2"]["country"] == "CHN"
    assert "S2" in by_subject["P2"]["source_samples"]
    # True species share is 1 - unassigned, not the listed (truncated) sum.
    assert float(by_subject["P2"]["known_species_fraction"]) == pytest.approx(0.9)
    qc = manifest["selection_criteria"]["qc"]
    assert qc["min_species_relabund"] == pytest.approx(0.001) and qc["min_species_coverage"] == pytest.approx(0.35)
    assert manifest["truncation"]["truncated_tail_fraction"]["median"] == pytest.approx(0.05)
    assert sorted(features) == ["blautia a wexlerae", "phocaeicola vulgatus", "rare b sp1"]
    assert matrix.values_array.sum(axis=1) == pytest.approx(100)
    assert builder.build(source, output, **options)["status"] == "already_built"
    with pytest.raises(ValueError):
        builder.build(source, output, **options, antibiotics_policy="no_or_unrecorded")
    wide = builder.build(source, tmp_path / "wide", **options, antibiotics_policy="no_or_unrecorded",
                         age_policy="numeric_or_life_stage")
    assert wide["n_subjects"] == 46
    stage = {row["subject_id"]: row for row in mrepo.load_bundle(tmp_path / "wide")[1]}["C8"]
    assert stage["age"] == "" and stage["age_category"] == "adult"


def test_untruncated_source_records_zero_floor(tmp_path):
    rows = [meta(f"S{i}", f"P{i}") for i in range(35)]
    source = write_source(tmp_path / "raw", rows, rare_relabund=1e-6)
    population.clear_bundle_cache()
    builder.build(source, tmp_path / "bundle", source_version="raw", min_species=2)
    qc = mrepo.load_bundle(tmp_path / "bundle")[0]["selection_criteria"]["qc"]
    assert qc["min_species_relabund"] == 0 and qc["min_species_coverage"] == 0


def test_builder_refuses_other_profile_sources(source, tmp_path):
    path = source / builder.SPECIES_FILE
    table = pq.read_table(path).to_pylist()
    for row in table:
        row["taxonomy_version"] = "R226"
    pq.write_table(pa.Table.from_pylist(table), path)
    with pytest.raises(ValueError, match="unexpected profile source"):
        builder.build(source, tmp_path / "bundle", source_version="1.35.1", min_species=2)
