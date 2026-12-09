"""Audited MicrobiomeRepo healthy-control provider (Sandpiper / SingleM, GTDB R232).

MicrobiomeRepo ships, for every public human metagenome, the Sandpiper 2.0.1 community
profile that SingleM produced against GTDB R232.  The target sample is profiled
separately with a pinned SingleM release and the matching R232 metapackage
(``wgs_agent.pipeline.singlem_workflow``).

The MicrobiomeRepo export drops species rows below a relative-abundance / coverage floor
(recorded in the bundle's ``selection_criteria.qc``).  The target is truncated at the same
floor before both are reduced to the species level and renormalised to 100%, so richness,
evenness and the outlier baseline use one definition.  The unassigned share is kept only as
a quality-control measure (``known_species_fraction = species coverage / root coverage``,
taken before truncation, as ``1 - unassigned`` is for the reference).
"""
from __future__ import annotations

import csv
import dataclasses
import io
import json
import math
import os
from pathlib import Path

from wgs_fmt_platform.paths import runtime_path

from . import population_reference as population
from .inputs import finite
from .population_reference import PopulationReferenceError, digest, species_key, valid_sample_id  # noqa: F401

PROVIDER = "microbiomerepo"
VERSION = "mrepo-reference-v1"
NORMALIZATION = "gtdb_species_classified_sum_100_v1"
TAXONOMY = "GTDB_R232"
# Sandpiper renews every public run with SingleM against GTDB R232 but does not publish the
# per-run `singlem pipe` release, so only the Sandpiper data version is pinned for the source.
PIPELINE = {"profiler": "SingleM", "profiler_version": "sandpiper-2.0.1", "database_version": TAXONOMY}
TARGET_VERSION = "0.21.4"
METAPACKAGE = "S6.5.0.GTDB_r232.metapackage_20260319"
METAPACKAGE_DATA_VERSION = "6.5.0"
TARGET_PIPELINE = {"profiler": "SingleM", "profiler_version": TARGET_VERSION,
                   "database_version": TAXONOMY, "metapackage": METAPACKAGE}
PHENOTYPE = "healthy_control"
SOURCE_PACKAGE = "MicrobiomeRepo"
SOURCE_URL = "https://github.com/OlmLab/microbiome_repo-data"
PROFILE_SOURCE = "Sandpiper 2.0.1 GTDB R232 community profiles (doi:10.5281/zenodo.21287531)"
SHORT_LABEL = "MicrobiomeRepo"
POPULATION = "MicrobiomeRepo 健康对照成人粪便宏基因组"
SCOPE = "microbiomerepo_sandpiper_gtdb_r232_healthy_control_exploratory"
METHOD = (f"SingleM / GTDB R232；参考为Sandpiper 2.0.1谱（pipe小版本未公布），待测SingleM {TARGET_VERSION}"
          f"与{METAPACKAGE}；待测按参考的截断阈值截断后，分类到种的覆盖度内归一化")
LIMITATIONS = (
    "参考人群按MicrobiomeRepo整理的healthy_control标签、成年和明确当前不用抗生素筛选；这些字段部分由原文全文或摘要"
    "自动提取并附置信度，不等同于经完整临床筛查的正常人群或合格供体。",
    "参考谱为Sandpiper对公开原始数据的统一SingleM处理（未去宿主），待测为本地去宿主reads；两者按同一截断阈值去掉"
    "低丰度物种后在分类到种的覆盖度内归一化，未分类到种的部分只用于质控，不参与比较。",
    f"Sandpiper未公布每份谱的SingleM pipe小版本，保持未公布；待测软件固定为SingleM {TARGET_VERSION}与GTDB R232元包"
    f"（{METAPACKAGE}），比较为探索性。",
    "物种按GTDB R232命名，与主分析MetaPhlAn谱及cMD独立谱的命名和定量口径不同，不能相加或互相替代。",
    "研究间测序深度、提取方法及批次未统一校正；P5–P95和经验百分位不是疾病概率。",
)
REASONS = {**population.REASONS,
    "reference_missing": "MicrobiomeRepo健康参考文件尚未准备或不可读取",
    "invalid_reference": "MicrobiomeRepo参考格式、校验和或版本不符合约定",
    "target_missing": "尚未生成该样本独立的SingleM/GTDB R232对照谱",
    "incompatible_pipeline": f"独立对照谱须精确使用SingleM {TARGET_VERSION}与{METAPACKAGE}；MetaPhlAn谱不能直接比较",
    "target_low_species_resolution": "待测样本分类到种的覆盖度比例或检出物种数低于参考人群的质控门槛，暂不比较",
}

# "no": only subjects explicitly recorded as not using antibiotics.  "no_or_unrecorded"
# also keeps subjects whose study did not record it; explicit users are always excluded.
ANTIBIOTICS_POLICIES = ("no", "no_or_unrecorded")
# "numeric": age_at_collection >= 18 years.  "numeric_or_life_stage" also accepts subjects
# without a numeric age whose study/sample describes them as adult or elderly.
AGE_POLICIES = ("numeric", "numeric_or_life_stage")
UNRECORDED_ANTIBIOTICS_LIMITATION = (
    "参考人群按MicrobiomeRepo整理的healthy_control标签和成年筛选；当前使用抗生素者已排除，部分原研究未记录"
    "抗生素使用情况的个体也被纳入。这些字段部分为自动提取，不等同于经完整临床筛查的正常人群或合格供体。")
LIFE_STAGE_LIMITATION = "部分参考个体没有数字年龄，按研究描述的成人/老年阶段纳入；这些个体不参与按年龄段分层。"
PROFILE_COLUMNS = ["clade_name", "coverage", "relative_abundance"]
_HEADER_FIELDS = {"SingleM": "profiler_version", "taxonomy_database": "database_version", "metapackage": "metapackage"}
_SUMMARY_FIELDS = ("root_coverage", "species_coverage", "known_species_fraction")
_QC_KEYS = ("min_known_species_fraction", "min_species", "min_reads", "min_health_condition_confidence",
            "min_species_relabund", "min_species_coverage")
_RELATIVE_TOLERANCE = 1e-6


class IncompatibleTarget(ValueError):
    """The target profile was produced by another profiler, database or metapackage."""


def reference_dir() -> Path:
    return runtime_path("WGS_MREPO_REFERENCE_DIR", "reference", "microbiomerepo", "v1")


def profiles_dir() -> Path:
    return runtime_path("WGS_MREPO_PROFILES_DIR", "reference-targets", "microbiomerepo")


def pooled_reference_dir() -> Path | None:
    """WGS_MREPO_POOLED_REFERENCE_DIR: unstratified bundle used when the stratified one cannot match.

    None when not configured: a stratified WGS_MREPO_REFERENCE_DIR then fails as before.
    """
    if not os.environ.get("WGS_MREPO_POOLED_REFERENCE_DIR", "").strip():
        return None
    return runtime_path("WGS_MREPO_POOLED_REFERENCE_DIR", "reference", "microbiomerepo", "v1")


# ------------------------------------------------------------ condensed -> target files
def _condensed_rows(raw: bytes):
    rows = [row for row in csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter="\t") if row]
    if not rows or rows[0] != ["sample", "coverage", "taxonomy"]:
        raise ValueError("unexpected SingleM condensed profile header")
    if len({row[0] for row in rows[1:]}) > 1:
        raise ValueError("expected a single-sample condensed profile")
    parsed = []
    for row in rows[1:]:
        if len(row) != 3:
            raise ValueError("malformed condensed profile row")
        coverage = finite(row[1])
        if coverage is None or coverage < 0:
            raise ValueError("invalid coverage")
        ranks = [part.strip() for part in row[2].split(";") if part.strip()]
        if ranks and ranks[0] == "Root":
            ranks = ranks[1:]
        parsed.append((coverage, ranks))
    return parsed


def _header(profiler_version: str, metapackage: str, total: float) -> list[str]:
    return [f"#SingleM {profiler_version}", f"#taxonomy_database {TAXONOMY}", f"#metapackage {metapackage}",
            f"#root_coverage {total:.10g}"]


def profile_from_condensed(raw: bytes, *, profiler_version: str = TARGET_VERSION,
                           metapackage: str = METAPACKAGE) -> bytes:
    """Convert one sample's unfilled SingleM condensed profile into the species target profile.

    Coverage in a condensed profile is not cumulative: each line carries only the coverage
    assigned at that rank.  The root coverage is therefore the sum of every line, and a
    species' relative abundance is its coverage over that sum (as in Sandpiper/MicrobiomeRepo).
    Every species is kept (no truncation here); the header records the full species-level
    coverage, its share of the root and the full species count for QC.
    """
    total = 0.0
    species: dict[str, float] = {}
    for coverage, ranks in _condensed_rows(raw):
        total += coverage
        if ranks and ranks[-1].startswith("s__"):
            lineage = "|".join(ranks)
            if lineage in species:
                raise ValueError("duplicate species in condensed profile")
            species[lineage] = coverage
    known = math.fsum(species.values())
    if total <= 0 or known <= 0:
        raise ValueError("no species-level coverage")
    lines = _header(profiler_version, metapackage, total) + [
        f"#species_coverage {known:.10g}", f"#known_species_fraction {known / total:.10g}",
        f"#n_species {sum(v > 0 for v in species.values())}", "\t".join(PROFILE_COLUMNS)]
    for lineage, coverage in sorted(species.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"{lineage}\t{coverage:.10g}\t{100 * coverage / total:.10g}")
    return ("\n".join(lines) + "\n").encode()


def genus_profile_from_condensed(raw: bytes, *, profiler_version: str = TARGET_VERSION,
                                 metapackage: str = METAPACKAGE) -> bytes:
    """Filled genus coverage (genus-level lines plus their species), as MicrobiomeRepo's genus table."""
    total = 0.0
    genus: dict[str, float] = {}
    for coverage, ranks in _condensed_rows(raw):
        total += coverage
        for index, rank in enumerate(ranks):
            if rank.startswith("g__"):
                lineage = "|".join(ranks[:index + 1])
                genus[lineage] = genus.get(lineage, 0.0) + coverage
                break
    if total <= 0 or not genus:
        raise ValueError("no genus-level coverage")
    lines = _header(profiler_version, metapackage, total) + ["\t".join(PROFILE_COLUMNS)]
    for lineage, coverage in sorted(genus.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"{lineage}\t{coverage:.10g}\t{100 * coverage / total:.10g}")
    return ("\n".join(lines) + "\n").encode()


# --------------------------------------------------------------------- target parsing
def _parse_profile(raw: bytes, rank: str = "s__"):
    """(rows [(lineage, coverage, %)], pipeline header, numeric header); strict, never partial."""
    pipeline = {"profiler": "SingleM"}
    numbers: dict[str, float | None] = {}
    rows, columns, seen = [], None, set()
    for line in raw.decode("utf-8-sig").splitlines():
        if line.startswith("#"):
            key, _, value = line[1:].strip().partition(" ")
            if key in _HEADER_FIELDS:
                pipeline[_HEADER_FIELDS[key]] = value.strip()
            elif key in (*_SUMMARY_FIELDS, "n_species"):
                numbers[key] = finite(value)
            continue
        if not line.strip():
            continue
        fields = line.split("\t")
        if columns is None:
            columns = fields
            if columns != PROFILE_COLUMNS:
                raise PopulationReferenceError("invalid_target")
            continue
        if len(fields) != 3 or not fields[0].rsplit("|", 1)[-1].startswith(rank):
            raise PopulationReferenceError("invalid_target")
        coverage, value = finite(fields[1]), finite(fields[2])
        if (fields[0] in seen or coverage is None or coverage < 0 or value is None or not 0 <= value <= 100):
            raise PopulationReferenceError("invalid_target")
        seen.add(fields[0])
        rows.append((fields[0], coverage, value))
    if columns is None or not rows:
        raise PopulationReferenceError("invalid_target")
    return rows, pipeline, numbers


def _close(a, b) -> bool:
    return a is not None and b is not None and math.isclose(a, b, rel_tol=_RELATIVE_TOLERANCE, abs_tol=1e-9)


def _truncation(manifest: dict | None, prefix: str = "species") -> tuple[float, float]:
    qc = ((manifest or {}).get("selection_criteria") or {}).get("qc") or {}
    return (finite(qc.get(f"min_{prefix}_relabund")) or 0.0, finite(qc.get(f"min_{prefix}_coverage")) or 0.0)


def _kept(rows, min_relabund: float, min_coverage: float):
    # Relative abundances are written with 10 significant digits: compare with a relative margin.
    return [(lineage, coverage, value) for lineage, coverage, value in rows
            if value > 0 and value / 100 >= min_relabund * (1 - 1e-9) and coverage >= min_coverage * (1 - 1e-9)]


def profile_summary(raw: bytes, manifest: dict | None = None) -> dict:
    """Species-resolution QC figures, after checking the header against the table.

    ``known_species_fraction`` is the full (pre-truncation) species share of the root coverage;
    ``n_species`` counts species left after the reference's truncation floor.
    """
    rows, _, numbers = _parse_profile(raw)
    if any(numbers.get(key) is None for key in _SUMMARY_FIELDS) or numbers["root_coverage"] <= 0:
        raise PopulationReferenceError("invalid_target")
    covered = math.fsum(coverage for _, coverage, _ in rows)
    if (not _close(covered, numbers["species_coverage"])
            or not _close(numbers["known_species_fraction"], numbers["species_coverage"] / numbers["root_coverage"])
            or not _close(math.fsum(value for _, _, value in rows), 100 * covered / numbers["root_coverage"])):
        raise PopulationReferenceError("invalid_target")
    kept = _kept(rows, *_truncation(manifest))
    return {"root_coverage": numbers["root_coverage"], "species_coverage": numbers["species_coverage"],
            "known_species_fraction": numbers["known_species_fraction"],
            "n_species_full": sum(value > 0 for _, _, value in rows), "n_species": len(kept)}


def read_target(raw: bytes, manifest: dict | None = None) -> tuple[dict[str, float], dict]:
    """Species -> % of root coverage after the reference's truncation floor, plus the pipeline header."""
    rows, pipeline, _ = _parse_profile(raw)
    profile: dict[str, float] = {}
    for lineage, _, value in _kept(rows, *_truncation(manifest)):
        key = species_key(lineage)
        if not key or key in profile:
            raise PopulationReferenceError("invalid_target")
        profile[key] = value
    population.normalize(profile)
    return profile, pipeline


def read_genus(raw: bytes, min_relabund: float = 0.0, min_coverage: float = 0.0) -> tuple[dict[str, float], dict]:
    rows, pipeline, _ = _parse_profile(raw, "g__")
    genus: dict[str, float] = {}
    for lineage, _, value in _kept(rows, min_relabund, min_coverage):
        key = lineage.rsplit("|", 1)[-1][3:].replace("_", " ").casefold().strip()
        if not key or key in genus:
            raise PopulationReferenceError("invalid_target")
        genus[key] = value
    return genus, pipeline


def target_check(raw: bytes, manifest: dict):
    """Reference QC thresholds also gate the target; runs after provenance and pipeline checks."""
    qc = manifest["selection_criteria"]["qc"]
    summary = profile_summary(raw, manifest)
    if (summary["known_species_fraction"] < qc["min_known_species_fraction"]
            or summary["n_species"] < qc["min_species"]):
        return {"reason": "target_low_species_resolution", "target_species_resolution": summary,
                "reference_qc": dict(qc)}
    return None


SPEC = population.ProviderSpec(provider=PROVIDER, version=VERSION, pipeline=PIPELINE,
    target_pipeline=TARGET_PIPELINE, normalization=NORMALIZATION, phenotype=PHENOTYPE,
    population=POPULATION, scope=SCOPE, method=METHOD, reference_dir=reference_dir,
    profiles_dir=profiles_dir, limitations=LIMITATIONS, short_label=SHORT_LABEL,
    target_reader=read_target, target_check=target_check)


def pipeline_matches(pipeline: dict) -> bool:
    return isinstance(pipeline, dict) and pipeline == dict(SPEC.target_pipeline)


def _valid_qc(qc) -> bool:
    return isinstance(qc, dict) and all(finite(qc.get(key)) is not None for key in _QC_KEYS)


def load_bundle(base: Path):
    result = population.load_bundle(base, SPEC)
    manifest = result[0]
    criteria = manifest.get("selection_criteria", {})
    if (not isinstance(criteria, dict) or manifest.get("source_package") != SOURCE_PACKAGE
            or not population.present(manifest.get("source_package_version"))
            or criteria.get("minimum_age") != 18 or criteria.get("health_condition") != PHENOTYPE
            or criteria.get("body_site_code") != "gut_stool"
            or criteria.get("antibiotics_current_use") not in ANTIBIOTICS_POLICIES
            or criteria.get("age_policy") not in AGE_POLICIES
            or criteria.get("deduplicate_by") != ["study_id", "subject_id"]
            or not _valid_qc(criteria.get("qc"))):
        raise PopulationReferenceError("invalid_reference")
    return result


# A stratified bundle falls back to the pooled one only when the target cannot be matched;
# every other failure (missing profile, QC, pipeline) is reported as is.
POOLED_FALLBACK_REASONS = ("missing_matching_metadata", "insufficient_subjects")
STRATUM_TITLES = {"country": "国家/地区", "sex": "性别", "age_band": "年龄段"}
# Display names of the upload form's countries (apps/workspace-web/app/samples/page.tsx).
COUNTRY_NAMES = {"CHN": "中国大陆", "HKG": "中国香港", "JPN": "日本", "USA": "美国", "GBR": "英国"}


def _stratum(audit: dict) -> dict[str, str]:
    """{field: value} of the stratum the comparison selected (country upper-cased, e.g. CHN)."""
    fields = audit.get("stratify_by") or []
    values = audit.get("selected_stratum") or []
    return {f: str(v).upper() if f == "country" else str(v) for f, v in zip(fields, values)}


def stratum_text(stratum: dict) -> str:
    return "、".join(f"{STRATUM_TITLES.get(k, k)}{v}" for k, v in stratum.items())


def _fallback_limitation(reason: str, stratified: dict) -> str:
    if reason == "missing_matching_metadata":
        why = "待测样本未提供" + "、".join(STRATUM_TITLES.get(f, f) for f in stratified.get("stratify_by", []))
    else:
        why = (f"{stratum_text(_stratum(stratified)) or '所需分层'}健康参考排除同一个体后为"
               f"{stratified.get('n_subjects', 0)}人，低于{stratified.get('minimum_subjects', 30)}人门槛")
    return why + f"，未能分层比较；健康对照改用{SHORT_LABEL}全体健康成人。"


def compare(sample_id: str, metadata: dict) -> dict:
    """Healthy comparison against WGS_MREPO_REFERENCE_DIR, else the pooled bundle with the reason kept."""
    result = _compare(SPEC, sample_id, metadata)
    audit = result["audit"]
    if audit.get("status") == "available":
        if audit.get("stratify_by"):
            audit["matched_stratum"] = _stratum(audit)
        return result
    reason, pooled = audit.get("reason"), pooled_reference_dir()
    if reason not in POOLED_FALLBACK_REASONS or not audit.get("stratify_by") or pooled is None:
        return result
    if pooled.resolve() == reference_dir().resolve():
        return result
    fallback = _compare(dataclasses.replace(SPEC, reference_dir=lambda: pooled), sample_id, metadata)
    pooled_audit = fallback["audit"]
    if pooled_audit.get("stratify_by"):
        audit["pooled_fallback"] = "pooled_reference_stratified"
        return result
    if pooled_audit.get("status") != "available":
        audit["pooled_fallback"] = pooled_audit.get("reason")
        return result
    pooled_audit["stratum_fallback"] = {
        "reason": reason, "reason_cn": REASONS[reason], "stratify_by": list(audit["stratify_by"]),
        "requested_stratum": _stratum(audit) or None, "stratified_reference": audit.get("file"),
        "stratified_n_subjects": audit.get("n_subjects")}
    pooled_audit.setdefault("limitations", []).append(_fallback_limitation(reason, audit))
    return fallback


def _compare(spec, sample_id: str, metadata: dict) -> dict:
    from .cmd import community_ordination
    result = population.compare(sample_id, metadata, spec=spec, loader=load_bundle,
                                ordination=community_ordination, reasons=REASONS)
    try:
        criteria = load_bundle(spec.reference_dir())[0]["selection_criteria"]
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, csv.Error):
        return result
    audit = result.get("audit", {})
    audit.update(antibiotics_policy=criteria["antibiotics_current_use"], age_policy=criteria["age_policy"],
                 reference_qc=dict(criteria["qc"]))
    limitations = audit.get("limitations")
    if isinstance(limitations, list) and limitations:
        if criteria["antibiotics_current_use"] == "no_or_unrecorded":
            limitations[0] = UNRECORDED_ANTIBIOTICS_LIMITATION
        if criteria["age_policy"] == "numeric_or_life_stage":
            limitations.append(LIFE_STAGE_LIMITATION)
    return result


# ------------------------------------------------------------- target for GTDB MR scores
def load_target(sample_id: str, metadata: dict, truncation: dict):
    """Validated SingleM species and genus profiles (% of root coverage) for the GTDB MR scores.

    ``truncation`` holds ``species`` / ``genus`` floors ({"min_relabund", "min_coverage"}) of the
    MR reference bundle.  Raises FileNotFoundError / PermissionError, IncompatibleTarget or
    ValueError like the cMD target loader.
    """
    if not valid_sample_id(sample_id):
        raise ValueError("invalid_target")
    folder = profiles_dir() / sample_id
    raw = (folder / "profile.tsv").read_bytes()
    genus_raw = (folder / "genus_profile.tsv").read_bytes()
    provenance = json.loads((folder / "provenance.json").read_bytes())
    if (not isinstance(provenance, dict) or provenance.get("sample_id") != sample_id
            or provenance.get("profile_sha256") != digest(raw)
            or provenance.get("genus_profile_sha256") != digest(genus_raw)
            or provenance.get("normalization") != NORMALIZATION):
        raise ValueError("invalid_target")
    species_floor = truncation.get("species", {})
    genus_floor = truncation.get("genus", {})
    rows, header, _ = _parse_profile(raw)
    _, genus_header = read_genus(genus_raw)
    if provenance.get("pipeline") != dict(TARGET_PIPELINE) or header != dict(TARGET_PIPELINE) or genus_header != header:
        raise IncompatibleTarget("incompatible_pipeline")
    species: dict[str, float] = {}
    for lineage, _, value in _kept(rows, finite(species_floor.get("min_relabund")) or 0.0,
                                   finite(species_floor.get("min_coverage")) or 0.0):
        species[species_key(lineage)] = value
    genus, _ = read_genus(genus_raw, finite(genus_floor.get("min_relabund")) or 0.0,
                          finite(genus_floor.get("min_coverage")) or 0.0)
    prepared = provenance.get("comparison_metadata", {})
    merged = {**(prepared if isinstance(prepared, dict) else {}), **(metadata or {})}
    return species, genus, merged, digest(raw)
