"""MicrobiomeRepo (SingleM / GTDB R232) provider: target profile, comparison and workflows."""
import contextlib
import csv
import gzip
import json
import os
from pathlib import Path
import subprocess

import pytest

from wgs_agent.consumer_web.glossary import GlossaryService
from wgs_agent.consumer_web.graph import GraphBuilder, ReferenceIndex
from wgs_agent.consumer_web.names import NameRegistry, canonical
from wgs_agent.consumer_web.sections import beyond, composition
from wgs_agent.consumer_web.sections.context import Context
from wgs_agent.pipeline import cmd_workflow, singlem_workflow as workflow, upload_workflow
from wgs_agent.reporting import chapter_three, cmd, gtdb_names, mrepo, population_reference as population
from wgs_agent.reporting import reference, reference_labels
from wgs_agent.reporting.document import _zero_width_absent, build_document, render_markdown

ROOT = Path(__file__).parents[1]
CRITERIA = {"minimum_age": 18, "age_policy": "numeric", "health_condition": "healthy_control",
            "body_site_code": "gut_stool", "antibiotics_current_use": "no", "deduplicate_by": ["study_id", "subject_id"],
            "qc": {"min_health_condition_confidence": 0.7, "min_known_species_fraction": 0.5,
                   "min_species": 2, "min_reads": 1_000_000, "min_species_relabund": 0.001,
                   "min_species_coverage": 0.35}}


def condensed(*rows, sample="T"):
    return ("sample\tcoverage\ttaxonomy\n" + "".join(f"{sample}\t{c}\t{t}\n" for c, t in rows)).encode()


LINEAGE = "Root; d__Bacteria; p__Bacillota; c__Clostridia; o__Lachnospirales; f__Lachnospiraceae"
SPECIES_A = f"{LINEAGE}; g__Blautia_A; s__Blautia_A wexlerae"
SPECIES_B = "Root; d__Bacteria; p__Bacteroidota; c__Bacteroidia; o__Bacteroidales; f__Bacteroidaceae; g__Phocaeicola; s__Phocaeicola vulgatus"
SPECIES_C = f"{LINEAGE}; g__Roseburia; s__Roseburia rectalis"


def write_target(root, sid="T", a=30, b=50, other=20, pipeline=None, raw=None, extra=(), provenance=None):
    folder = root / sid
    folder.mkdir(parents=True, exist_ok=True)
    source = condensed((other, "Root; d__Bacteria"), (a, SPECIES_A), (b, SPECIES_B), *extra)
    raw = raw or mrepo.profile_from_condensed(source)
    genus = mrepo.genus_profile_from_condensed(source)
    (folder / "profile.tsv").write_bytes(raw)
    (folder / "genus_profile.tsv").write_bytes(genus)
    (folder / "provenance.json").write_text(json.dumps({
        "sample_id": sid, "pipeline": pipeline or mrepo.TARGET_PIPELINE, "normalization": mrepo.NORMALIZATION,
        "profile_sha256": mrepo.digest(raw), "genus_profile_sha256": mrepo.digest(genus),
        "number_reads": 20_000_000, **(provenance or {})}))
    return root


def write_bundle(base, n=35, criteria=None, countries=None, stratify_by=()):
    base.mkdir(parents=True)
    labels = [{"sample_id": f"PRJ1::SAMN{i}", "original_sample_id": f"SAMN{i}", "subject_id": f"P{i}",
               "study_id": "PRJ1", "phenotype": mrepo.PHENOTYPE, "source_runs": "",
               "source_samples": f"SAMN{i},ERS{9000 + i}", "age": "40.00",
               "sex": "female", "country": countries[i] if countries else "CHN",
               "number_reads": str(10_000_000 + i)} for i in range(n)]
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
                "unit": "%", "complete_species_profiles": True, "minimum_subjects": 30, "stratify_by": list(stratify_by),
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


# ------------------------------------------------------------------ target profiles
def test_condensed_profile_records_full_species_coverage_and_genus():
    source = condensed((10, "Root"), (30, "Root; d__Bacteria; p__Bacillota"), (5, f"{LINEAGE}; g__Blautia_A"),
                       (35, SPECIES_A), (20, SPECIES_B))
    raw = mrepo.profile_from_condensed(source)
    profile, header = mrepo.read_target(raw)
    assert header == mrepo.TARGET_PIPELINE
    assert profile == {"blautia a wexlerae": 35, "phocaeicola vulgatus": 20}
    summary = mrepo.profile_summary(raw)
    assert summary["root_coverage"] == 100 and summary["known_species_fraction"] == pytest.approx(0.55)
    assert summary["n_species"] == summary["n_species_full"] == 2
    assert b"#n_species 2" in raw
    genus, genus_header = mrepo.read_genus(mrepo.genus_profile_from_condensed(source))
    assert genus == {"blautia a": 40, "phocaeicola": 20} and genus_header == header  # filled genus coverage
    with pytest.raises(ValueError):
        mrepo.profile_from_condensed(condensed((1, SPECIES_A)) + b"U\t1\t" + SPECIES_B.encode() + b"\n")
    with pytest.raises(ValueError):
        mrepo.profile_from_condensed(b"sample\tcoverage\n")
    with pytest.raises(ValueError):
        mrepo.profile_from_condensed(condensed((5, "Root; d__Bacteria")))


def test_target_is_truncated_like_the_reference():
    manifest = {"selection_criteria": {"qc": CRITERIA["qc"]}}
    # Root 1000: C at 0.2 % is kept; D at 0.05 % is below the relative-abundance floor.
    big = mrepo.profile_from_condensed(condensed((197.5, "Root"), (300, SPECIES_A), (500, SPECIES_B), (2, SPECIES_C),
                                                 (0.5, f"{LINEAGE}; g__X; s__X dropped")))
    profile, _ = mrepo.read_target(big, manifest)
    assert set(profile) == {"blautia a wexlerae", "phocaeicola vulgatus", "roseburia rectalis"}
    assert set(mrepo.read_target(big)[0]) == set(profile) | {"x dropped"}
    # Root 300: E at 0.1 % passes the abundance floor but its coverage 0.3 is below 0.35.
    small = mrepo.profile_from_condensed(condensed((99.7, "Root"), (100, SPECIES_A), (100, SPECIES_B),
                                                   (0.3, f"{LINEAGE}; g__E; s__E low")))
    assert "e low" not in mrepo.read_target(small, manifest)[0]
    summary = mrepo.profile_summary(big, manifest)
    assert summary["n_species_full"] == 4 and summary["n_species"] == 3
    tampered = big.replace(b"#known_species_fraction", b"#known_species_fraction 0.99\n#x")
    with pytest.raises(population.PopulationReferenceError):
        mrepo.profile_summary(tampered)


def test_truncation_aligns_richness_with_the_reference(configured):
    _, profiles = configured
    write_target(profiles, "TRUNC", extra=((0.05, f"{LINEAGE}; g__X; s__X dropped"),))
    result = mrepo.compare("TRUNC", {})
    assert result["audit"]["status"] == "available"
    richness = next(row for row in result["diversity"] if row["metric"] == "richness")
    assert richness["value"] == 2
    # Below the floor in the target and never listed in the reference: no row at all.
    assert "x dropped" not in {row["species"] for row in result["species"]}
    assert result["outlier_baseline"]["n_species"] == 3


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
    assert mrepo.compare("T", {"subject_id": "x"})["audit"]["n_subjects"] == 35


def test_biosample_accessions_exclude_the_same_sample(configured):
    assert mrepo.compare("T", {"sample_accession": "SAMN5"})["audit"]["exclusions"]["self"] == 1
    assert mrepo.compare("T", {"source_samples": "ERS9007"})["audit"]["exclusions"]["self"] == 1
    _, profiles = configured
    write_target(profiles, "SAMN3")
    assert mrepo.compare("SAMN3", {})["audit"]["exclusions"]["self"] == 1
    write_target(profiles, "PROV", provenance={"source_samples": "SAMN4"})
    assert mrepo.compare("PROV", {})["audit"]["exclusions"]["self"] == 1


def test_mrepo_rejects_metaphlan_and_other_singlem_versions(configured):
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


def test_low_resolution_is_checked_after_provenance_pipeline_and_qc(configured):
    _, profiles = configured
    write_target(profiles, "LOWPIPE", a=10, b=10, other=80, pipeline={**mrepo.TARGET_PIPELINE, "profiler_version": "0.1.0"})
    assert mrepo.compare("LOWPIPE", {})["audit"]["reason"] == "incompatible_pipeline"
    write_target(profiles, "LOWQC", a=10, b=10, other=80)
    assert mrepo.compare("LOWQC", {"qc_status": "failed"})["audit"]["reason"] == "target_qc_failed"
    write_target(profiles, "LOWSHA", a=10, b=10, other=80)
    provenance = json.loads((profiles / "LOWSHA/provenance.json").read_text())
    (profiles / "LOWSHA/provenance.json").write_text(json.dumps({**provenance, "profile_sha256": "0" * 64}))
    assert mrepo.compare("LOWSHA", {})["audit"]["reason"] == "invalid_target"


def test_bundle_with_unknown_policy_or_missing_truncation_is_invalid(tmp_path):
    population.clear_bundle_cache()
    with pytest.raises(population.PopulationReferenceError):
        mrepo.load_bundle(write_bundle(tmp_path / "bad", criteria={**CRITERIA, "antibiotics_current_use": "any"}))
    qc = {k: v for k, v in CRITERIA["qc"].items() if k != "min_species_relabund"}
    with pytest.raises(population.PopulationReferenceError):
        mrepo.load_bundle(write_bundle(tmp_path / "old", criteria={**CRITERIA, "qc": qc}))


def test_report_refresh_dispatches_and_keeps_report_evidence_small(configured, monkeypatch):
    data = {"sample_id": "T", "metadata": {}}
    result = reference.refresh_reference_comparisons(data, {})
    audit = result["healthy_comparison"]["audit"]
    assert audit["provider"] == "microbiomerepo" and audit["status"] == "available"
    assert reference_labels.short(result) == "MicrobiomeRepo"
    assert "SingleM" in reference_labels.method(result)
    document = build_document("T", {}, {}, {}, {}, {}, {}, {}, {}, context={**result["metadata"], "health_inputs": result})
    text = render_markdown(document)
    assert "MicrobiomeRepo健康人群对照" in text and "MicrobiomeRepo P5–P95" in text
    rare = next(row for row in result["healthy_comparison"]["species"] if row["species"] == "rare b sp000001")
    assert _zero_width_absent(rare) and not _zero_width_absent({**rare, "generated_by": cmd.VERSION})
    hs = [item for item in document["evidence"].values() if item.get("group") == "healthy_species"] if isinstance(
        document.get("evidence"), dict) else []
    assert all("rare b sp000001" not in json.dumps(item) for item in hs)
    assert len(result["healthy_comparison"]["species"]) == 3  # raw statistics keep every species
    monkeypatch.setenv("WGS_HEALTHY_REFERENCE_PROVIDER", "removed-provider")
    assert reference.refresh_reference_comparisons(data, {})["healthy_comparison"]["audit"]["reason"] == "unsupported_provider"


# ------------------------------------------------------------------ GTDB R232 mapping
def test_shared_gtdb_mapping():
    assert gtdb_names.mpa_name("s__Roseburia rectalis") == "eubacterium rectale"
    assert gtdb_names.mpa_name("Agathobacter rectalis") == "eubacterium rectale"
    assert gtdb_names.mpa_name("faecalibacterium longum") == "faecalibacterium prausnitzii"
    assert gtdb_names.mpa_name("Methanocatella smithii") == "methanobrevibacter smithii"
    assert gtdb_names.mpa_name("Lactiplantibacillus plantarum") == "lactobacillus plantarum"
    assert gtdb_names.mpa_name("Phocaeicola vulgatus") == gtdb_names.mpa_name("Bacteroides vulgatus")
    assert gtdb_names.strip_suffix("s__Blautia_A wexlerae") == "blautia wexlerae"
    assert gtdb_names.split_branches(["faecalibacterium duncaniae", "faecalibacterium longum", "blautia a wexlerae"]) == {
        "faecalibacterium prausnitzii": ["faecalibacterium duncaniae", "faecalibacterium longum"]}
    assert gtdb_names.mr_species_r232("Agathobacter rectalis, GCA_000020605.1") == "roseburia rectalis"
    assert gtdb_names.mr_genus_r232("Agathobacter") == "roseburia"


def _context(species_rows, healthy_rows, provider="microbiomerepo"):
    document = {"template_inputs": {"taxonomy": {"ranks": {"species": species_rows}},
                                    "healthy_comparison": {"audit": {"provider": provider, "status": "available",
                                                                     "n_subjects": 100},
                                                           "species": healthy_rows}}}
    index = ReferenceIndex(document)
    return Context(document, {}, GlossaryService(), NameRegistry(document), index, GraphBuilder(document, index)), document


GTDB_ROWS = [
    {"species": "faecalibacterium duncaniae", "abundance": 6.0, "percentile": 70.0, "status": "normal", "n_reference": 100},
    {"species": "roseburia rectalis", "abundance": 4.0, "percentile": 96.0, "status": "high", "n_reference": 100},
    {"species": "faecalibacterium longum", "abundance": 1.0, "percentile": 40.0, "status": "normal", "n_reference": 100},
    {"species": "faecalibacterium prausnitzii", "abundance": 0.0, "percentile": 3.0, "status": "not_detected", "n_reference": 100},
    {"species": "methanocatella smithii", "abundance": 0.5, "percentile": 85.0, "status": "normal",
     "detection_rate": 0.3, "n_reference": 100},
]
MAIN_ROWS = [{"name": "Faecalibacterium prausnitzii", "abundance": 9.0}, {"name": "Eubacterium rectale", "abundance": 5.0},
             {"name": "Methanobrevibacter smithii", "abundance": 0.4}]


def test_consumer_lookup_prefers_detected_branch_over_zero_exact_row():
    ctx, _ = _context(MAIN_ROWS, GTDB_ROWS)
    found = ctx.healthy_by_key()
    assert found[canonical("Faecalibacterium prausnitzii")]["species"] == "faecalibacterium duncaniae"
    assert found[canonical("Eubacterium rectale")]["species"] == "roseburia rectalis"
    assert beyond._detection_rate(ctx, "Methanobrevibacter smithii") == pytest.approx(30.0)
    assert beyond._reference_tier(ctx, "Eubacterium rectale")["percentile"] == 96.0
    cmd_ctx, _ = _context(MAIN_ROWS, GTDB_ROWS, provider="cmd")
    assert canonical("Eubacterium rectale") not in cmd_ctx.healthy_by_key()


def test_composition_matches_gtdb_rows_to_the_main_profile():
    ctx, _ = _context(MAIN_ROWS, GTDB_ROWS)
    rows = composition._comparison_rows(ctx)
    assert sorted(row["percentile"] for row in rows) == [70.0, 85.0, 96.0]  # one branch per main species
    cmd_ctx, _ = _context(MAIN_ROWS, GTDB_ROWS, provider="cmd")
    assert composition._comparison_rows(cmd_ctx) == []


def test_chapter_three_reference_labels_gtdb_branches():
    _, document = _context(MAIN_ROWS, GTDB_ROWS)
    ref = chapter_three.reference_for(document, {"species": "Faecalibacterium prausnitzii", "abundance": 9.0})
    assert ref["percentile"] == 70.0 and ref["gtdb_taxon"] == "faecalibacterium duncaniae"
    assert ref["gtdb_branches"] == ["faecalibacterium duncaniae", "faecalibacterium longum", "faecalibacterium prausnitzii"]
    assert chapter_three._gtdb_note(ref).startswith("（GTDB分支")
    renamed = chapter_three.reference_for(document, {"species": "Eubacterium rectale", "abundance": 5.0})
    assert renamed["percentile"] == 96.0 and chapter_three._gtdb_note(renamed) == "（GTDB：Roseburia rectalis）"
    _, cmd_document = _context(MAIN_ROWS, GTDB_ROWS, provider="cmd")
    assert chapter_three.reference_for(cmd_document, {"species": "Eubacterium rectale", "abundance": 5.0}) is None


# ------------------------------------------------------------------ workflows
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


def _group(tmp_path, runs):
    path = tmp_path / "NEW.json"
    path.write_text(json.dumps({"sample_id": "NEW", "project": "USER_UPLOAD", "runs": runs}))
    return path


def _mates(output, run, records=2, gz=False):
    folder = output / "work/NEW/knead" / run
    folder.mkdir(parents=True, exist_ok=True)
    for mate in (1, 2):
        body = b"".join(b"@r%d/%d\nACGT\n+\nIIII\n" % (i, mate) for i in range(records))
        path = folder / f"{run}_paired_{mate}.fastq{'.gz' if gz else ''}"
        path.write_bytes(gzip.compress(body) if gz else body)


def test_singlem_workflow_single_end_profiles_compares_and_reuses(automatic):
    output, profiles, calls = automatic
    first = workflow.ensure_mrepo_profile("NEW", output_root=output)
    assert first["ready"] and first["state"] == "available" and first["n_subjects"] == 35
    assert calls[0][1] == "pipe" and "--forward" in calls[0] and "--reverse" not in calls[0]
    provenance = json.loads((profiles / "NEW/provenance.json").read_text())
    assert provenance["number_reads"] == 2 and provenance["input_layout"] == "single"
    assert provenance["depth_source"] == "dehosted_fastq_record_count"
    assert provenance["species_resolution"]["n_species"] == 2
    assert provenance["genus_profile_sha256"] == mrepo.digest((profiles / "NEW/genus_profile.tsv").read_bytes())
    assert workflow.get_status("NEW")["ready"]
    assert workflow.ensure_mrepo_profile("NEW", output_root=output)["reused"] and len(calls) == 1


def test_singlem_workflow_uses_paired_mates_and_counts_read_pairs(automatic, tmp_path):
    output, profiles, calls = automatic
    _mates(output, "SRR1", records=3)
    group = _group(tmp_path, [{"run_accession": "SRR1", "layout": "paired", "r1": "x", "r2": "y"}])
    result = workflow.ensure_mrepo_profile("NEW", output_root=output, group_json=group)
    assert result["ready"] and result["input_layout"] == "paired"
    args = calls[-1]
    assert args[args.index("--forward") + 1].endswith("SRR1_paired_1.fastq")
    assert args[args.index("--reverse") + 1].endswith("SRR1_paired_2.fastq")
    provenance = json.loads((profiles / "NEW/provenance.json").read_text())
    assert provenance["number_reads"] == 3 and provenance["number_bases"] == 24
    assert provenance["depth_source"] == "dehosted_paired_fastq_read_pairs"


def test_singlem_workflow_joins_runs_mate_by_mate_and_falls_back_to_single(automatic, tmp_path):
    output, _profiles, calls = automatic
    _mates(output, "SRR1")
    _mates(output, "SRR2", gz=True)
    runs = [{"run_accession": run, "layout": "paired", "r1": "x", "r2": "y"} for run in ("SRR1", "SRR2")]
    workflow.ensure_mrepo_profile("NEW", output_root=output, group_json=_group(tmp_path, runs))
    args = calls[-1]
    assert args[args.index("--forward") + 1].endswith("R1.fastq") and args[args.index("--reverse") + 1].endswith("R2.fastq")
    mixed = runs[:1] + [{"run_accession": "SRR3", "layout": "single", "single": "z"}]
    workflow.ensure_mrepo_profile("NEW", output_root=output, group_json=_group(tmp_path, mixed))
    assert "--reverse" not in calls[-1] and calls[-1][calls[-1].index("--forward") + 1].endswith(".dehosted.fastq.gz")


def test_workflow_gates_and_status_follow_the_provider(monkeypatch, tmp_path):
    monkeypatch.setenv("WGS_HEALTHY_REFERENCE_PROVIDER", "cmd")
    assert not workflow.enabled() and workflow.ensure_mrepo_profile("SAFE")["state"] == "disabled"
    monkeypatch.setenv("WGS_HEALTHY_REFERENCE_PROVIDER", "microbiomerepo")
    monkeypatch.setenv("WGS_CMD_AUTO_PROFILE", "true")
    # cMD profiles still feed cohort models and the cMD MR fallback under the MicrobiomeRepo provider.
    assert workflow.enabled() and cmd_workflow.enabled() and not cmd_workflow.compares_healthy_reference()
    monkeypatch.setenv("WGS_MREPO_AUTO_PROFILE", "false")
    assert not workflow.enabled()
    settings = upload_workflow.UploadWorkflowSettings(workspace=tmp_path, upload_root=tmp_path / "up",
                                                      job_root=tmp_path / "jobs", output_root=tmp_path / "out",
                                                      worker=tmp_path / "worker.sh")
    status = upload_workflow.get_workflow_status("SAFE", settings=settings, include_log=False)
    assert status["healthy_reference"] == {"state": "disabled", "ready": False, "provider": "microbiomerepo"}


def test_cmd_workflow_profiles_without_cmd_healthy_bundle(tmp_path, monkeypatch):
    monkeypatch.setenv("WGS_HEALTHY_REFERENCE_PROVIDER", "microbiomerepo")
    monkeypatch.setenv("WGS_CMD_AUTO_PROFILE", "true")
    monkeypatch.setenv("WGS_CMD_REFERENCE_DIR", str(tmp_path / "no-cmd-bundle"))
    monkeypatch.setenv("WGS_CMD_PROFILES_DIR", str(tmp_path / "cmd-targets"))
    monkeypatch.setenv("WGS_RESULTS_DIR", str(tmp_path / "results"))
    monkeypatch.setattr(cmd_workflow, "sample_lock", lambda _: contextlib.nullcontext())
    monkeypatch.setattr(cmd_workflow, "require_active", lambda _: None)
    output = tmp_path / "output"
    reads = output / "clean_merged/NEW.dehosted.fastq.gz"
    reads.parent.mkdir(parents=True)
    with gzip.open(reads, "wb") as handle:
        handle.write(b"@read1\nACGT\n+\nIIII\n")
    config = {"pipeline": {**cmd.PIPELINE, "profiler_version": cmd.TARGET_VERSION}, "script_sha256": "synthetic"}
    monkeypatch.setattr(cmd_workflow, "_configuration", lambda: (Path("/python"), Path("/script"), Path("/db"), {}, config))
    monkeypatch.setattr(cmd_workflow.subprocess, "run", lambda args, **kw: Path(args[-1]).write_text(
        f"#{cmd.PIPELINE['database_version']}\n#MetaPhlAn version 3.0.14\nk__Bacteria|s__A\t1\t30\nk__Bacteria|s__B\t2\t70\n"))
    result = cmd_workflow.ensure_cmd_profile("NEW", output_root=output)
    assert result["state"] == "available" and result["ready"]
    assert result["healthy_comparison"] == "skipped_provider_not_cmd"
    folder = tmp_path / "cmd-targets/NEW"
    assert (folder / "profile.tsv").is_file() and (folder / "provenance.json").is_file()
    assert not (folder / "comparison.json").exists()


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


def test_postfmt_shell_runs_cmd_then_singlem_with_knead_dir(tmp_path):
    source = (ROOT / "runtime/scripts/postfmt_pipeline/process_postfmt_sample.sh").read_text()
    start = source.index("prepare_healthy_comparison() {")
    function = source[start:source.index("\n}\n", start) + 3]
    python = tmp_path / "env/bin/python"
    python.parent.mkdir(parents=True)
    log = tmp_path / "invocation.txt"
    python.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$INVOCATION_LOG"\n')
    python.chmod(0o755)
    env = dict(os.environ, WGS_ENV_ROOT=str(python.parent.parent), APP_ROOT=str(tmp_path),
               OUTPUT_ROOT=str(tmp_path / "output"), SAMPLE_ID="TARGET", GROUP_JSON=str(tmp_path / "group.json"),
               METAPHLAN_THREADS="2", ENV_ROOT=str(tmp_path / "tools"), DB_ROOT=str(tmp_path / "db"),
               KNEAD_DIR=str(tmp_path / "knead"), INVOCATION_LOG=str(log), WGS_HEALTHY_REFERENCE_PROVIDER="microbiomerepo")
    subprocess.run(["bash", "-c", function + "\nprepare_healthy_comparison"], env=env, check=True)
    first, second = log.read_text().splitlines()
    assert "wgs_agent.pipeline.cmd_workflow" in first and "wgs_agent.pipeline.singlem_workflow" in second
    assert f"--knead-dir {tmp_path / 'knead'}" in second


# ------------------------------------------------------------------ country stratification
@pytest.fixture
def stratified(tmp_path, monkeypatch):
    population.clear_bundle_cache()
    countries = ["CHN"] * 35 + ["MEX"] * 5
    base = write_bundle(tmp_path / "by-country", n=40, countries=countries, stratify_by=["country"])
    pooled = write_bundle(tmp_path / "pooled", n=40, countries=countries)
    profiles = tmp_path / "targets"
    for sid, country in (("CN", "CHN"), ("MX", "MEX"), ("NONE", None)):
        write_target(profiles, sid, provenance={"comparison_metadata": {"country": country}} if country else None)
    monkeypatch.setenv("WGS_MREPO_REFERENCE_DIR", str(base))
    monkeypatch.setenv("WGS_MREPO_POOLED_REFERENCE_DIR", str(pooled))
    monkeypatch.setenv("WGS_MREPO_PROFILES_DIR", str(profiles))
    monkeypatch.setenv("WGS_HEALTHY_REFERENCE_PROVIDER", "microbiomerepo")
    return base, pooled, profiles


def test_country_stratum_matches_the_upload_country(stratified):
    base, _, _ = stratified
    audit = mrepo.compare("CN", {})["audit"]
    assert audit["status"] == "available" and audit["n_subjects"] == 35 and audit["file"] == str(base)
    assert audit["matched_stratum"] == {"country": "CHN"} and "stratum_fallback" not in audit
    assert reference_labels.matching_text(audit) == "国家/地区=CHN"
    # Report-time metadata overrides the profiling-time country, case-insensitively.
    assert mrepo.compare("NONE", {"country": "chn"})["audit"]["matched_stratum"] == {"country": "CHN"}


def test_missing_or_small_country_falls_back_to_the_pooled_bundle(stratified):
    _, pooled, _ = stratified
    audit = mrepo.compare("NONE", {})["audit"]
    assert audit["status"] == "available" and audit["n_subjects"] == 40 and audit["file"] == str(pooled)
    assert audit["stratify_by"] == [] and "matched_stratum" not in audit
    assert audit["stratum_fallback"]["reason"] == "missing_matching_metadata"
    assert audit["stratum_fallback"]["requested_stratum"] is None
    assert audit["limitations"][-1].startswith("待测样本未提供国家/地区，未能分层比较")
    assert reference_labels.matching_text(audit) == "总体（未提供国家/地区，未分层）"
    small = mrepo.compare("MX", {})["audit"]
    assert small["n_subjects"] == 40 and small["stratum_fallback"]["reason"] == "insufficient_subjects"
    assert small["stratum_fallback"]["requested_stratum"] == {"country": "MEX"}
    assert small["stratum_fallback"]["stratified_n_subjects"] == 5
    assert "国家/地区MEX健康参考排除同一个体后为5人，低于30人门槛" in small["limitations"][-1]
    assert reference_labels.matching_text(small) == "总体（国家/地区MEX参考人数不足，未分层）"
    # cMD audits keep the previous wording.
    assert reference_labels.matching_text({"stratify_by": []}) == "总体（未匹配人口学）"


def test_pooled_fallback_needs_a_configured_unstratified_bundle(stratified, monkeypatch, tmp_path):
    base, _, _ = stratified
    assert mrepo.compare("ABSENT", {})["audit"]["reason"] == "target_missing"  # never hidden by the pooled bundle
    monkeypatch.setenv("WGS_MREPO_POOLED_REFERENCE_DIR", str(base))
    assert mrepo.compare("NONE", {})["audit"]["reason"] == "missing_matching_metadata"
    other = write_bundle(tmp_path / "other-stratified", n=40, countries=["CHN"] * 40, stratify_by=["country"])
    monkeypatch.setenv("WGS_MREPO_POOLED_REFERENCE_DIR", str(other))
    audit = mrepo.compare("NONE", {})["audit"]
    assert audit["reason"] == "missing_matching_metadata" and audit["pooled_fallback"] == "pooled_reference_stratified"
    monkeypatch.delenv("WGS_MREPO_POOLED_REFERENCE_DIR")
    audit = mrepo.compare("NONE", {})["audit"]
    assert audit["reason"] == "missing_matching_metadata" and "pooled_fallback" not in audit


def test_consumer_text_names_the_matched_country_or_the_fallback():
    def matching(audit):
        document = {"template_inputs": {"taxonomy": {"ranks": {"species": []}},
                                        "healthy_comparison": {"audit": audit, "species": []}}}
        index = ReferenceIndex(document)
        return Context(document, {}, GlossaryService(), NameRegistry(document), index,
                       GraphBuilder(document, index)).reference_matching
    assert matching({"provider": "microbiomerepo", "matched_stratum": {"country": "CHN"}}) == "（限中国大陆人群，未按年龄、性别匹配）"
    assert "使用全体健康成人" in matching({"provider": "microbiomerepo", "stratum_fallback": {"reason": "insufficient_subjects"}})
    assert matching({"provider": "cmd", "stratify_by": []}) == "（未按年龄、性别、地区匹配）"


def test_singlem_workflow_records_the_upload_country_and_matched_stratum(automatic, tmp_path, monkeypatch):
    output, profiles, _ = automatic
    population.clear_bundle_cache()
    base = write_bundle(tmp_path / "by-country", n=35, countries=["CHN"] * 35, stratify_by=["country"])
    monkeypatch.setenv("WGS_MREPO_REFERENCE_DIR", str(base))
    group = tmp_path / "NEW.json"
    group.write_text(json.dumps({"sample_id": "NEW", "project": "USER_UPLOAD", "country": "CHN",
                                 "runs": [{"run_accession": "NEW", "layout": "single"}]}))
    state = workflow.ensure_mrepo_profile("NEW", output_root=output, group_json=group)
    assert state["ready"] and state["matched_stratum"] == {"country": "CHN"} and state["stratum_fallback"] is None
    assert json.loads((profiles / "NEW/provenance.json").read_text())["comparison_metadata"]["country"] == "CHN"
