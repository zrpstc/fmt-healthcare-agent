"""MicrobiomeRepo (SingleM / GTDB R232) provider: target profile, bundle, builder and workflow."""
import contextlib
import csv
import gzip
import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest

from wgs_agent.consumer_web.sections.context import Context
from wgs_agent.pipeline import cmd_workflow, singlem_workflow as workflow
from wgs_agent.reporting import mrepo, population_reference as population, reference, reference_labels
from wgs_agent.reporting.document import build_document, render_markdown

ROOT = Path(__file__).parents[1]
CRITERIA = {"minimum_age": 18, "age_policy": "numeric", "health_condition": "healthy_control",
            "body_site_code": "gut_stool", "antibiotics_current_use": "no", "deduplicate_by": ["study_id", "subject_id"],
            "qc": {"min_health_condition_confidence": 0.7, "min_known_species_fraction": 0.5,
                   "min_species": 2, "min_reads": 1_000_000}}


def condensed(*rows, sample="T"):
    return ("sample\tcoverage\ttaxonomy\n" + "".join(f"{sample}\t{c}\t{t}\n" for c, t in rows)).encode()


SPECIES_A = "Root; d__Bacteria; p__Bacillota; c__Clostridia; o__Lachnospirales; f__Lachnospiraceae; g__Blautia_A; s__Blautia_A wexlerae"
SPECIES_B = "Root; d__Bacteria; p__Bacteroidota; c__Bacteroidia; o__Bacteroidales; f__Bacteroidaceae; g__Phocaeicola; s__Phocaeicola vulgatus"


def write_target(root, sid="T", a=30, b=50, other=20, pipeline=None, raw=None):
    folder = root / sid
    folder.mkdir(parents=True, exist_ok=True)
    raw = raw or mrepo.profile_from_condensed(condensed((other, "Root; d__Bacteria"), (a, SPECIES_A), (b, SPECIES_B)))
    (folder / "profile.tsv").write_bytes(raw)
    (folder / "provenance.json").write_text(json.dumps({
        "sample_id": sid, "pipeline": pipeline or mrepo.TARGET_PIPELINE, "normalization": mrepo.NORMALIZATION,
        "profile_sha256": mrepo.digest(raw), "number_reads": 20_000_000}))
    return root


def write_bundle(base, n=35, criteria=None):
    base.mkdir(parents=True)
    labels = [{"sample_id": f"PRJ1::SAMN{i}", "original_sample_id": f"SAMN{i}", "subject_id": f"P{i}",
               "study_id": "PRJ1", "phenotype": mrepo.PHENOTYPE, "source_runs": "", "age": "40.00",
               "sex": "female", "country": "CHN", "number_reads": str(10_000_000 + i)} for i in range(n)]
    with (base / "metadata.tsv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(labels[0]), delimiter="\t")
        writer.writeheader()
        writer.writerows(labels)
    with (base / "species_abundance.tsv").open("w", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t")
        writer.writerow(["sample_id", "s__Blautia_A wexlerae", "s__Phocaeicola vulgatus", "s__Rare_B sp000001"])
        writer.writerows([row["sample_id"], 20 + i, 80 - i, 0] for i, row in enumerate(labels))
    manifest = {"schema_version": mrepo.VERSION, "cohort_id": "mrepo-test", "cohort_version": "test-v1",
                "source_package": mrepo.SOURCE_PACKAGE, "source_package_version": "1.35.1",
                "source_url": mrepo.SOURCE_URL, "phenotype": mrepo.PHENOTYPE, "body_site": "stool",
                "feature_level": "species", "pipeline": mrepo.PIPELINE, "normalization": mrepo.NORMALIZATION,
                "unit": "%", "complete_species_profiles": True, "minimum_subjects": 30, "stratify_by": [],
                "selection_criteria": criteria or CRITERIA,
                "files": {name: mrepo.digest((base / name).read_bytes()) for name in ("metadata.tsv", "species_abundance.tsv")}}
    (base / "manifest.json").write_text(json.dumps(manifest))
    return base


@pytest.fixture
def configured(tmp_path, monkeypatch):
    population.clear_bundle_cache()
    base = write_bundle(tmp_path / "reference")
    profiles = write_target(tmp_path / "targets")
    monkeypatch.setenv("WGS_MREPO_REFERENCE_DIR", str(base))
    monkeypatch.setenv("WGS_MREPO_PROFILES_DIR", str(profiles))
    monkeypatch.setenv("WGS_HEALTHY_REFERENCE_PROVIDER", "microbiomerepo")
    return base, profiles


def test_condensed_profile_uses_non_cumulative_root_coverage():
    raw = mrepo.profile_from_condensed(condensed((10, "Root"), (30, "Root; d__Bacteria; p__Bacillota"),
                                                 (40, SPECIES_A), (20, SPECIES_B)))
    profile, header = mrepo.read_target(raw)
    assert header == mrepo.TARGET_PIPELINE
    assert profile == {"blautia a wexlerae": 40, "phocaeicola vulgatus": 20}
    summary = mrepo.profile_summary(raw)
    assert summary["root_coverage"] == 100 and summary["known_species_fraction"] == pytest.approx(0.6)
    assert summary["n_species"] == 2
    with pytest.raises(ValueError):
        mrepo.profile_from_condensed(condensed((1, SPECIES_A)) + b"U\t1\t" + SPECIES_B.encode() + b"\n")
    with pytest.raises(ValueError):
        mrepo.profile_from_condensed(b"sample\tcoverage\n")
    with pytest.raises(ValueError):
        mrepo.profile_from_condensed(condensed((5, "Root; d__Bacteria")))


def test_mrepo_comparison_is_available_and_labelled(configured):
    result = mrepo.compare("T", {"study_id": "PRJ1", "subject_id": "P0"})
    audit = result["audit"]
    assert audit["status"] == "available" and audit["provider"] == "microbiomerepo"
    assert audit["short_label"] == "MicrobiomeRepo" and audit["n_subjects"] == 34
    assert audit["exclusions"]["self"] == 1
    assert result["species"][0]["generated_by"] == mrepo.VERSION
    keys = {row["species"] for row in result["species"]}
    assert {"blautia a wexlerae", "phocaeicola vulgatus", "rare b sp000001"} <= keys
    assert any("使用MicrobiomeRepo总体" in text for text in audit["limitations"])
    assert audit["reference_qc"]["min_species"] == 2 and audit["age_policy"] == "numeric"
    # The target's own BioSample also counts as the same subject.
    assert mrepo.compare("T", {"subject_id": "x"})["audit"]["n_subjects"] == 35


def test_mrepo_rejects_metaphlan_and_other_singlem_versions(configured, tmp_path):
    _, profiles = configured
    metaphlan = b"#mpa_v30_CHOCOPhlAn_201901\n#MetaPhlAn version 3.0.14\nk__Bacteria|s__A\t1\t100\n"
    write_target(profiles, "MPA", raw=metaphlan)
    assert mrepo.compare("MPA", {})["audit"]["reason"] == "invalid_target"
    other = mrepo.profile_from_condensed(condensed((50, SPECIES_A), (50, SPECIES_B)), profiler_version="0.20.3")
    write_target(profiles, "OLD", raw=other)
    assert mrepo.compare("OLD", {})["audit"]["reason"] == "incompatible_pipeline"
    write_target(profiles, "LOW", a=10, b=10, other=80)
    low = mrepo.compare("LOW", {})["audit"]
    assert low["reason"] == "target_low_species_resolution"
    assert low["target_species_resolution"]["known_species_fraction"] == pytest.approx(0.2)


def test_bundle_with_unknown_policy_is_invalid(tmp_path, monkeypatch):
    population.clear_bundle_cache()
    base = write_bundle(tmp_path / "bad", criteria={**CRITERIA, "antibiotics_current_use": "any"})
    with pytest.raises(population.PopulationReferenceError):
        mrepo.load_bundle(base)


def test_report_refresh_dispatches_to_configured_provider(configured, monkeypatch):
    data = {"sample_id": "T", "metadata": {}}
    result = reference.refresh_reference_comparisons(data, {})
    audit = result["healthy_comparison"]["audit"]
    assert audit["provider"] == "microbiomerepo" and audit["status"] == "available"
    assert reference_labels.short(result) == "MicrobiomeRepo"
    assert "SingleM" in reference_labels.method(result)
    text = render_markdown(build_document("T", {}, {}, {}, {}, {}, {}, {}, {},
                                          context={**result["metadata"], "health_inputs": result}))
    assert "MicrobiomeRepo健康人群对照" in text and "MicrobiomeRepo P5–P95" in text
    monkeypatch.setenv("WGS_HEALTHY_REFERENCE_PROVIDER", "removed-provider")
    assert reference.refresh_reference_comparisons(data, {})["healthy_comparison"]["audit"]["reason"] == "unsupported_provider"


def test_consumer_context_finds_gtdb_rows_by_metaphlan_name():
    rows = [{"species": "phocaeicola vulgatus", "status": "normal"}, {"species": "blautia a wexlerae", "status": "high"}]
    ctx = Context.__new__(Context)
    ctx.document = {"template_inputs": {"healthy_comparison": {"audit": {"provider": "microbiomerepo"}, "species": rows}}}
    found = ctx.healthy_by_key()
    from wgs_agent.consumer_web.names import canonical
    assert found[canonical("Bacteroides vulgatus")]["status"] == "normal"
    assert found[canonical("Blautia wexlerae")]["status"] == "high"


# ------------------------------------------------------------------ workflow
@pytest.fixture
def automatic(configured, tmp_path, monkeypatch):
    _, profiles = configured
    monkeypatch.setenv("WGS_RESULTS_DIR", str(tmp_path / "results"))
    monkeypatch.setattr(workflow, "sample_lock", lambda _: contextlib.nullcontext())
    monkeypatch.setattr(workflow, "require_active", lambda _: None)
    output = tmp_path / "output"
    reads = output / "clean_merged/NEW.dehosted.fastq.gz"
    reads.parent.mkdir(parents=True)
    with gzip.open(reads, "wb") as handle:
        handle.write(b"@read1\nACGT\n+\nIIII\n@read2\nAC\n+\nII\n")
    config = {"pipeline": dict(mrepo.TARGET_PIPELINE), "metapackage": "/mp"}
    monkeypatch.setattr(workflow, "_configuration", lambda: (Path("/singlem"), Path("/mp"), {}, config))
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        Path(args[args.index("--taxonomic-profile") + 1]).write_bytes(
            condensed((10, "Root; d__Bacteria"), (30, SPECIES_A), (60, SPECIES_B), sample="NEW"))
    monkeypatch.setattr(workflow.subprocess, "run", run)
    return output, profiles, calls


def test_singlem_workflow_profiles_compares_and_reuses(automatic):
    output, profiles, calls = automatic
    first = workflow.ensure_mrepo_profile("NEW", output_root=output)
    assert first["ready"] and first["state"] == "available" and first["n_subjects"] == 35
    assert calls[0][1] == "pipe" and "--forward" in calls[0]
    provenance = json.loads((profiles / "NEW/provenance.json").read_text())
    assert provenance["number_reads"] == 2 and provenance["species_resolution"]["n_species"] == 2
    assert provenance["pipeline"] == mrepo.TARGET_PIPELINE
    assert json.loads((profiles / "NEW/comparison.json").read_text())["audit"]["status"] == "available"
    assert workflow.get_status("NEW")["ready"]
    assert workflow.ensure_mrepo_profile("NEW", output_root=output)["reused"] and len(calls) == 1


def test_workflow_gates(monkeypatch):
    monkeypatch.setenv("WGS_HEALTHY_REFERENCE_PROVIDER", "cmd")
    assert not workflow.enabled() and workflow.ensure_mrepo_profile("SAFE")["state"] == "disabled"
    monkeypatch.setenv("WGS_HEALTHY_REFERENCE_PROVIDER", "microbiomerepo")
    monkeypatch.setenv("WGS_CMD_AUTO_PROFILE", "true")
    # cMD profiles still feed cohort models and MR scores under the MicrobiomeRepo provider.
    assert workflow.enabled() and cmd_workflow.enabled()
    monkeypatch.setenv("WGS_MREPO_AUTO_PROFILE", "false")
    assert not workflow.enabled()


def test_metapackage_payload_requires_pinned_r232(tmp_path):
    zb = tmp_path / f"{mrepo.METAPACKAGE}.smpkg.zb"
    payload = zb / "payload_directory"
    payload.mkdir(parents=True)
    (zb / "CONTENTS.json").write_text(json.dumps({"zenodo_backpack_version": 1, "data_version": "6.5.0",
                                                 "payload_directory": "payload_directory"}))
    (payload / "CONTENTS.json").write_text(json.dumps({"singlem_metapackage_version": 6,
                                                      "taxonomy_database_version": "R232"}))
    assert workflow.metapackage_payload(zb)[0] == payload.resolve()
    (payload / "CONTENTS.json").write_text(json.dumps({"singlem_metapackage_version": 6,
                                                      "taxonomy_database_version": "R226"}))
    with pytest.raises(ValueError):
        workflow.metapackage_payload(zb)
    (zb / "CONTENTS.json").write_text(json.dumps({"zenodo_backpack_version": 1, "data_version": "5.4.0",
                                                 "payload_directory": "payload_directory"}))
    with pytest.raises(ValueError):
        workflow.metapackage_payload(zb)


def test_postfmt_shell_runs_cmd_then_singlem_for_microbiomerepo(tmp_path):
    source = (ROOT / "runtime/scripts/postfmt_pipeline/process_postfmt_sample.sh").read_text()
    start = source.index("prepare_healthy_comparison() {")
    function = source[start:source.index("\n}\n", start) + 3]
    python = tmp_path / "env/bin/python"
    python.parent.mkdir(parents=True)
    log = tmp_path / "invocation.txt"
    python.write_text('#!/bin/sh\nprintf "%s\\n" "$2" >> "$INVOCATION_LOG"\n')
    python.chmod(0o755)
    env = dict(os.environ, WGS_ENV_ROOT=str(python.parent.parent), APP_ROOT=str(tmp_path),
               OUTPUT_ROOT=str(tmp_path / "output"), SAMPLE_ID="TARGET", GROUP_JSON=str(tmp_path / "group.json"),
               METAPHLAN_THREADS="2", ENV_ROOT=str(tmp_path / "tools"), DB_ROOT=str(tmp_path / "db"),
               INVOCATION_LOG=str(log), WGS_HEALTHY_REFERENCE_PROVIDER="microbiomerepo")
    subprocess.run(["bash", "-c", function + "\nprepare_healthy_comparison"], env=env, check=True)
    assert log.read_text().splitlines() == ["wgs_agent.pipeline.cmd_workflow", "wgs_agent.pipeline.singlem_workflow"]
