"""GTDB R232 MR disease-risk / diet bundles on MicrobiomeRepo, and the cMD fallback (needs pyarrow)."""
import importlib.util
import json
from pathlib import Path
import sys

import pytest

from wgs_agent.consumer_web.format import text_violations
from wgs_agent.reporting import diet_nutrition, disease_risk, mrepo

ROOT = Path(__file__).parents[1]
pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

sys.path.insert(0, str(ROOT / "scripts"))
from test_mrepo_builder import builder, meta  # noqa: E402
from test_mrepo_reference import LINEAGE, SPECIES_A, SPECIES_B, SPECIES_C, write_target  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


disease_script = _load("prepare_mrepo_disease_risk")
diet_script = _load("prepare_mrepo_diet_nutrition")


def trait(kind, name, beta=0.5):
    return {"kind": kind, "name": name, "trait": name + ", GCA_000000001.1", "beta": beta, "p": 0.001, "neg_lg_p": 3.0}


TRAITS = [trait("species", "Agathobacter rectalis"), trait("species", "Blautia A wexlerae", -0.4),
          trait("genus", "Phocaeicola", 0.3), trait("alpha", "shannon", -0.2), trait("species", "Absent sp000001", 0.9)]


@pytest.fixture
def source(tmp_path):
    rows, species, genus = [], [], []
    subjects = [(f"H{i}", f"PRJH{i % 2}", "healthy_control") for i in range(60)]
    subjects += [(f"D{i}", f"PRJD{i % 2}", "type2_diabetes") for i in range(40)]
    subjects += [(f"X{i}", "PRJX", "obesity") for i in range(40)]  # one study only: no patient cohort
    for index, (key, study, condition) in enumerate(subjects):
        rows.append(meta(key, "P" + key, study_accession=study, health_condition=condition))
        shift = (index % 7) * 0.02 + (0.1 if condition == "type2_diabetes" else 0.0)
        shares = {"s__Blautia_A wexlerae": 0.20 + shift, "s__Phocaeicola vulgatus": 0.45 - shift,
                  "s__Roseburia rectalis": 0.15 + (index % 5) * 0.01, "s__Rare_B sp1": 0.001}
        for name, value in shares.items():
            species.append({"sample_key": key, "species": name, "relabund": value,
                            "coverage": 0.35 if name.startswith("s__Rare") else value * 400})
        species.append({"sample_key": key, "species": "unassigned_at_species", "relabund": 0.1, "coverage": 40})
        for name, value in {"g__Blautia_A": shares["s__Blautia_A wexlerae"] + 0.01,
                            "g__Phocaeicola": shares["s__Phocaeicola vulgatus"],
                            "g__Roseburia": shares["s__Roseburia rectalis"] + 0.02}.items():
            genus.append({"sample_key": key, "genus": name, "relabund": value, "coverage": value * 400})
        # Like the real export: the genus table has no relative-abundance floor.
        genus.append({"sample_key": key, "genus": "g__Rare_B", "relabund": 1e-6, "coverage": 0.35})
    for row in species + genus:
        row.update(taxonomy_db="GTDB", taxonomy_version="R232", sandpiper_version="2.0.1")
    directory = tmp_path / "source"
    directory.mkdir()
    pq.write_table(pa.Table.from_pylist(rows), directory / builder.METADATA_FILE)
    pq.write_table(pa.Table.from_pylist(species), directory / builder.SPECIES_FILE)
    pq.write_table(pa.Table.from_pylist(genus), directory / builder.GENUS_FILE)
    disease_weights = tmp_path / "disease.json"
    disease_weights.write_text(json.dumps({"schema_version": "test", "source": {"test": True}, "diseases": [
        {"id": endpoint, "outcome": endpoint, "name_cn": name, "name_en": endpoint, "system": "代谢", "traits": TRAITS}
        for endpoint, name in (("T2D", "2型糖尿病"), ("E4_OBESITY", "肥胖"), ("K11_IBD_STRICT", "炎症性肠病"))]}))
    diet_weights = tmp_path / "diet.json"
    diet_weights.write_text(json.dumps({"schema_version": "test", "source": {"test": True}, "groups": [], "nutrients": [
        {"id": f"N{i}", "outcome": f"N{i}", "name_cn": f"营养{i}", "name_en": f"N{i}", "group": "测试",
         "direction": "encourage" if i % 2 else "limit", "tested": 5, "traits": TRAITS} for i in range(6)]}))
    return directory, disease_weights, diet_weights


@pytest.fixture
def bundles(source, tmp_path, monkeypatch):
    directory, disease_weights, diet_weights = source
    disease = disease_script.build(directory, tmp_path / "disease", source_version="test", weights_path=disease_weights,
                                   min_species=2)
    diet = diet_script.build(directory, tmp_path / "diet", source_version="test", weights_path=diet_weights, min_species=2)
    profiles = tmp_path / "targets"
    write_target(profiles, "T", extra=((12, SPECIES_C),))
    monkeypatch.setenv("WGS_MREPO_PROFILES_DIR", str(profiles))
    monkeypatch.setenv("WGS_MREPO_DISEASE_RISK_DIR", str(tmp_path / "disease"))
    monkeypatch.setenv("WGS_MREPO_DIET_NUTRITION_DIR", str(tmp_path / "diet"))
    monkeypatch.setenv("WGS_CMD_DISEASE_RISK_DIR", str(tmp_path / "no-cmd-disease"))
    monkeypatch.setenv("WGS_CMD_DIET_NUTRITION_DIR", str(tmp_path / "no-cmd-diet"))
    disease_risk._CACHE.clear()
    diet_nutrition._CACHE.clear()
    return disease, diet, profiles


def test_gtdb_disease_bundle_bridges_traits_and_needs_multi_study_patients(bundles, tmp_path):
    disease, _diet, _profiles = bundles
    assert disease["status"] == "built" and disease["n_healthy"] == 60
    manifest, model, _ = disease_risk.load_bundle(tmp_path / "disease", disease_risk.GTDB_VERSION)
    assert model["taxonomy"] == "GTDB_R232" and model["truncation"]["species"]["min_relabund"] == pytest.approx(0.001)
    features = {term["feature"] for term in model["diseases"][0]["terms"]}
    assert "species:roseburia rectalis" in features  # Agathobacter rectalis bridged to R232
    assert {"species:blautia wexlerae", "genus:phocaeicola", "alpha:shannon"} <= features
    by_id = {d["id"]: d for d in model["diseases"]}
    assert by_id["T2D"]["patients"]["n"] == 40 and by_id["T2D"]["patients"]["n_studies"] == 2
    # Shown to consumers as is, like the cMD labels: no source or tool name in it.
    assert by_id["T2D"]["patients"]["label"] == "2型糖尿病"
    assert text_violations(by_id["T2D"]["patients"]["label"]) == []
    assert by_id["E4_OBESITY"]["patients"] is None  # 40 subjects but a single study
    assert by_id["K11_IBD_STRICT"]["patients"] is None
    assert 0 < by_id["T2D"]["coverage"]["weight_share"] < 1
    assert manifest["patient_cohorts"]["obesity"] == {"n": 40, "n_studies": 1}
    rebuilt = disease_script.build(*_source_args(tmp_path), tmp_path / "disease", source_version="test", min_species=2,
                                   weights_path=tmp_path / "disease.json")
    assert rebuilt["status"] == "already_built"
    with pytest.raises(ValueError):
        disease_script.build(*_source_args(tmp_path), tmp_path / "disease", source_version="test", min_species=2,
                             weights_path=tmp_path / "disease.json", countries=["CHN"])


def _source_args(tmp_path):
    return (tmp_path / "source",)


def test_country_stratified_bundle(source, tmp_path):
    directory, disease_weights, _ = source
    with pytest.raises(ValueError):  # no healthy adult outside China in the synthetic source
        disease_script.build(directory, tmp_path / "usa", source_version="test", weights_path=disease_weights,
                             min_species=2, countries=["USA"])
    china = disease_script.build(directory, tmp_path / "chn", source_version="test", weights_path=disease_weights,
                                 min_species=2, countries=["chn"])
    assert china["n_healthy"] == 60
    assert json.loads((tmp_path / "chn/manifest.json").read_text())["country"] == ["CHN"]


def test_gtdb_scoring_uses_singlem_target_and_records_audit(bundles, monkeypatch):
    calls = []
    monkeypatch.setattr(disease_risk, "_analyze_cmd", lambda sid, meta: calls.append(sid) or {"audit": {
        "status": "available", "cohort_version": "cmd-test"}, "diseases": [
        {"id": "K11_IBD_STRICT", "score": 1.5, "percentile_healthy": 80.0,
         "patients": {"cohort": "IBD", "label": "炎症性肠病", "n": 300, "percentile": 40.0, "auc": 0.7}}]})
    result = disease_risk.analyze("T", {})
    audit = result["audit"]
    assert audit["status"] == "available" and audit["provider"] == "microbiomerepo" and audit["taxonomy"] == "GTDB_R232"
    assert audit["generated_by"] == disease_risk.GTDB_VERSION and 0 < audit["coverage_weight_share"]["mean"] < 1
    by_id = {d["id"]: d for d in result["diseases"]}
    assert by_id["T2D"]["patients"]["n"] == 40 and "patients_cmd" not in by_id["T2D"]
    fallback = by_id["K11_IBD_STRICT"]["patients_cmd"]
    assert fallback["provider"] == "cmd" and fallback["taxonomy"] == "MetaPhlAn3_v30" and fallback["score"] == 1.5
    assert by_id["K11_IBD_STRICT"]["patients"] is None  # never drawn on the GTDB scale
    assert audit["cmd_patient_fallback"]["diseases"] == ["K11_IBD_STRICT"] and calls == ["T"]
    diet = diet_nutrition.analyze("T", {})
    assert diet["audit"]["provider"] == "microbiomerepo" and diet["audit"]["status"] == "available"
    assert len(diet["nutrients"]) == 6 and diet["overall"] is not None


def test_truncation_applies_to_the_target_features(bundles, tmp_path):
    _disease, _diet, profiles = bundles
    model = disease_risk.load_bundle(tmp_path / "disease", disease_risk.GTDB_VERSION)[1]
    write_target(profiles, "TAIL", extra=((0.05, f"{LINEAGE}; g__Tail; s__Tail sp1"),))
    species, genus, _merged, _sha = mrepo.load_target("TAIL", {}, model["truncation"])
    assert "tail sp1" not in species and species
    assert set(genus) >= {"blautia a", "phocaeicola", "tail"}  # genus table: no floor in the source
    assert model["truncation"]["genus"]["min_relabund"] == 0


def test_missing_singlem_target_falls_back_to_cmd(bundles, monkeypatch):
    monkeypatch.setattr(disease_risk, "_analyze_cmd", lambda sid, meta: {"audit": {"status": "unavailable",
                                                                                   "reason": "bundle_missing"}})
    result = disease_risk.analyze("NOTARGET", {})
    assert result["audit"]["provider"] == "cmd" and result["audit"]["mrepo_fallback_reason"] == "target_missing"
    diet = diet_nutrition.analyze("NOTARGET", {})
    assert diet["audit"]["provider"] == "cmd" and diet["audit"]["mrepo_fallback_reason"] == "target_missing"
    assert diet["audit"]["reason"] == "bundle_missing"


def test_unconfigured_gtdb_bundle_keeps_the_cmd_path(monkeypatch, tmp_path):
    monkeypatch.delenv("WGS_MREPO_DISEASE_RISK_DIR", raising=False)
    monkeypatch.delenv("WGS_MREPO_DIET_NUTRITION_DIR", raising=False)
    monkeypatch.setenv("WGS_CMD_DISEASE_RISK_DIR", str(tmp_path / "missing"))
    result = disease_risk.analyze("T", {})
    assert result["audit"]["provider"] == "cmd" and "mrepo_fallback_reason" not in result["audit"]
    assert result["audit"]["reason"] == "bundle_missing"
    assert disease_risk.mrepo_bundle_dir() is None and diet_nutrition.mrepo_bundle_dir() is None
