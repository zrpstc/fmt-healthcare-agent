"""Build the GTDB R232 MR disease-risk bundle on MicrobiomeRepo adults (SingleM / Sandpiper).

For every FinnGen endpoint in ``knowledge_base/disease_mr/disease_mr_weights.json`` the MR
traits are matched in GTDB R232 terms (older GTDB names bridged, e.g. Agathobacter -> Roseburia),
standardised on MicrobiomeRepo healthy adults (all, or ``--country`` such as CHN) and stored
with the healthy score distribution.  A patient distribution is stored only for endpoints with
a MicrobiomeRepo cohort of >=30 subjects from >=2 studies; the others stay empty (at report
time the cMD patient comparison may be shown separately).  Writes an immutable bundle:

    <output>/manifest.json   provenance, weights hash, truncation, counts, coverage
    <output>/models.json     feature means/sds, per-disease terms and distributions

Point ``WGS_MREPO_DISEASE_RISK_DIR`` at the output.  Requires pyarrow.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import mrepo_mr_common as common  # noqa: E402
import prepare_mrepo_reference as reference  # noqa: E402
from wgs_agent.reporting import disease_risk, mrepo  # noqa: E402


def build(source_dir: Path, output: Path, *, source_version: str, countries=None, antibiotics_policy="no_or_unrecorded",
          age_policy="numeric", weights_path: Path = disease_risk.WEIGHTS_PATH, min_species=10):
    countries = sorted({c.upper() for c in countries}) if countries else None
    weights_bytes = Path(weights_path).read_bytes()
    weights_sha = hashlib.sha256(weights_bytes).hexdigest()
    files = common.source_files(source_dir, (reference.METADATA_FILE, reference.SPECIES_FILE, reference.GENUS_FILE))
    settings = {"country": countries, "antibiotics_policy": antibiotics_policy, "age_policy": age_policy,
                "min_species": min_species, "source_package_version": source_version, "weights_sha256": weights_sha,
                "source_files": files}
    if output.exists():
        manifest = disease_risk.load_bundle(output, disease_risk.GTDB_VERSION)[0]
        if any(manifest.get(key) != value for key, value in settings.items()):
            raise ValueError("output already holds a bundle built with different inputs; choose a new directory")
        return {"status": "already_built", "output": str(output), "n_healthy": manifest["n_healthy"]}
    weights = json.loads(weights_bytes)
    cohort, features, floors, summary = common.load_feature_cohort(
        source_dir, countries=countries, antibiotics_policy=antibiotics_policy, age_policy=age_policy,
        min_species=min_species)
    model = disease_risk.train(cohort, weights, feature_fn=disease_risk.gtdb_feature_id, profiles=features,
                               patient_groups=common.ENDPOINT_GROUPS, patient_labels=common.PATIENT_LABELS,
                               min_patient_studies=2)
    model.update(version=disease_risk.GTDB_VERSION, taxonomy=disease_risk.GTDB_TAXONOMY, truncation=floors,
                 feature_basis="percent_of_root_coverage_after_truncation")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mrepo-disease-risk-", dir=output.parent) as directory:
        stage = Path(directory) / "bundle"
        stage.mkdir(mode=0o750)
        payload = json.dumps(model, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        (stage / "models.json").write_bytes(payload)
        manifest = {
            "schema_version": disease_risk.GTDB_VERSION, **settings,
            "cohort_id": "microbiomerepo-adult-stool" + ("-" + "-".join(countries) if countries else ""),
            "cohort_version": f"{source_version}-{files[reference.METADATA_FILE]['sha256'][:12]}",
            "source_package": mrepo.SOURCE_PACKAGE, "source_url": mrepo.SOURCE_URL, "profile_source": mrepo.PROFILE_SOURCE,
            "pipeline": mrepo.PIPELINE, "target_pipeline": mrepo.TARGET_PIPELINE, "taxonomy": disease_risk.GTDB_TAXONOMY,
            "truncation": floors, "unit": "% of root coverage",
            "weights_file": str(Path(weights_path).relative_to(ROOT)) if Path(weights_path).is_relative_to(ROOT) else str(weights_path),
            "weights_source": weights.get("source"),
            "n_healthy": summary["group_counts"].get("healthy", 0), "group_counts": summary["group_counts"],
            "patient_cohorts": summary["patients"], "healthy_exclusions": summary["healthy_exclusions"],
            "n_diseases": len(model["diseases"]), "skipped": model["skipped"],
            "coverage": {d["id"]: d["coverage"] for d in model["diseases"]},
            "patients": {d["id"]: {k: d["patients"][k] for k in ("cohort", "n", "n_studies", "auc")}
                         for d in model["diseases"] if d["patients"]},
            "files": {"models.json": hashlib.sha256(payload).hexdigest()},
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        disease_risk.load_bundle(stage, disease_risk.GTDB_VERSION)
        for f in stage.iterdir():
            f.chmod(0o640)
        stage.rename(output)
    return {"status": "built", "output": str(output), "n_healthy": manifest["n_healthy"],
            "n_diseases": manifest["n_diseases"], "skipped": len(manifest["skipped"]), "patients": manifest["patients"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-dir", type=Path, required=True,
                        help="directory with the MicrobiomeRepo metadata, species and genus parquet files")
    parser.add_argument("--source-version", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--country", nargs="+", help="ISO 3166-1 alpha-3 codes (e.g. CHN); default: all countries")
    parser.add_argument("--antibiotics-policy", choices=mrepo.ANTIBIOTICS_POLICIES, default="no_or_unrecorded")
    parser.add_argument("--age-policy", choices=mrepo.AGE_POLICIES, default="numeric")
    parser.add_argument("--min-species", type=int, default=10)
    parser.add_argument("--weights", type=Path, default=disease_risk.WEIGHTS_PATH)
    args = parser.parse_args()
    result = build(args.source_dir, args.output, source_version=args.source_version, countries=args.country,
                   antibiotics_policy=args.antibiotics_policy, age_policy=args.age_policy, weights_path=args.weights,
                   min_species=args.min_species)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
