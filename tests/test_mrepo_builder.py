"""MicrobiomeRepo bundle builder on synthetic parquet inputs (needs pyarrow)."""
import importlib.util
from pathlib import Path

import pytest

from wgs_agent.reporting import mrepo, population_reference as population

ROOT = Path(__file__).parents[1]


# ------------------------------------------------------------------ builder
pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

spec = importlib.util.spec_from_file_location("prepare_mrepo_reference", ROOT / "scripts/prepare_mrepo_reference.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


def _meta(key, person, **changes):
    row = {column: None for column in builder.METADATA_COLUMNS}
    row.update(sample_key=key, study_accession="PRJ1", biosample_accession=key, body_site_code="gut_stool",
               sample_type="specimen", has_dna=True, health_condition="healthy_control",
               health_condition__confidence=0.85, health_condition__route="R1", age_at_collection_days=40 * 365.25,
               age_category="adult", sex="female", country="CN", antibiotic_exposure="no", person_key=person,
               days_since_first_sample=0.0, seq_reads=2e7, seq_gbp=3.0, package_added="1.34.0")
    row.update(changes)
    return row


@pytest.fixture
def source(tmp_path):
    rows = [_meta(f"S{i}", f"P{i}") for i in range(40)]
    rows[0]["country"] = "NA"
    rows += [
        _meta("S0late", "P0", days_since_first_sample=30.0),       # later sample of P0
        _meta("Schild", "C1", age_at_collection_days=10 * 365.25),
        _meta("Sabx", "C2", antibiotic_exposure="yes"),
        _meta("Sunrec", "C3", antibiotic_exposure=None),            # only with no_or_unrecorded
        _meta("Spreg", "C4", health_condition_detail="healthy pregnant women"),
        _meta("Snonpreg", "C5", health_condition_detail="non-pregnant control woman"),
        _meta("Sconf", "C6", health_condition__confidence=0.5),
        _meta("Sret", "C7", release_retired="R2026.30"),
        _meta("Sstage", "C8", age_at_collection_days=None),         # only with numeric_or_life_stage
        _meta("Slow", "C9"),                                       # mostly unassigned
        _meta("Sna", "NA"),                                        # unusable identity
        _meta("Snoprof", "C10"),
        _meta("Soral", "C11", body_site_code="oral"),
    ]
    metadata = pa.Table.from_pylist(rows)
    species = []
    for row in rows:
        key = row["sample_key"]
        if key == "Snoprof":
            continue
        unassigned = 0.7 if key == "Slow" else 0.1
        known = 1 - unassigned
        for name, share in (("s__Blautia_A wexlerae", 0.3), ("s__Phocaeicola vulgatus", 0.7)):
            species.append({"sample_key": key, "species": name, "relabund": known * share})
        species.append({"sample_key": key, "species": "unassigned_at_species", "relabund": unassigned})
    for row in species:
        row.update(taxonomy_db="GTDB", taxonomy_version="R232", sandpiper_version="2.0.1")
    directory = tmp_path / "source"
    directory.mkdir()
    pq.write_table(metadata, directory / builder.METADATA_FILE)
    pq.write_table(pa.Table.from_pylist(species), directory / builder.SPECIES_FILE)
    return directory


def test_builder_applies_contract_and_is_immutable(source, tmp_path):
    population.clear_bundle_cache()
    options = dict(source_version="1.35.1", min_species=2)
    output = tmp_path / "bundle"
    result = builder.build(source, output, **options)
    assert result["status"] == "built" and result["n_subjects"] == 41
    manifest, labels, features, matrix, _ = mrepo.load_bundle(output)
    exclusions = manifest["exclusions"]
    for reason in ("under_18", "pregnancy_or_lactation", "low_health_label_confidence", "retired",
                   "age_unknown", "low_known_species_fraction", "missing_identity", "missing_profile",
                   "repeat_sample_same_subject"):
        assert exclusions.get(reason) == 1, reason
    assert exclusions["antibiotics"] == 2  # explicit "yes" and, under the strict policy, unrecorded
    by_subject = {row["subject_id"]: row for row in labels}
    assert by_subject["P0"]["original_sample_id"] == "S0" and by_subject["P0"]["country"] == "NAM"
    assert "C5" in by_subject and by_subject["P1"]["country"] == "CHN"
    assert sorted(features) == ["blautia a wexlerae", "phocaeicola vulgatus"]
    assert matrix.values_array.sum(axis=1) == pytest.approx(100)
    assert builder.build(source, output, **options)["status"] == "already_built"
    with pytest.raises(ValueError):
        builder.build(source, output, **options, antibiotics_policy="no_or_unrecorded")
    wide = builder.build(source, tmp_path / "wide", **options, antibiotics_policy="no_or_unrecorded",
                         age_policy="numeric_or_life_stage")
    assert wide["n_subjects"] == 43
    stage = {row["subject_id"]: row for row in mrepo.load_bundle(tmp_path / "wide")[1]}["C8"]
    assert stage["age"] == "" and stage["age_category"] == "adult"


def test_builder_refuses_other_profile_sources(source, tmp_path):
    path = source / builder.SPECIES_FILE
    table = pq.read_table(path).to_pylist()
    for row in table:
        row["taxonomy_version"] = "R226"
    pq.write_table(pa.Table.from_pylist(table), path)
    with pytest.raises(ValueError, match="unexpected profile source"):
        builder.build(source, tmp_path / "bundle", source_version="1.35.1", min_species=2)
