"""Audited MicrobiomeRepo healthy-control provider (Sandpiper / SingleM, GTDB R232).

MicrobiomeRepo ships, for every public human metagenome, the Sandpiper 2.0.1 community
profile that SingleM produced against GTDB R232.  The target sample is profiled
separately with a pinned SingleM release and the matching R232 metapackage
(``wgs_agent.pipeline.singlem_workflow``).  Reference and target are both reduced to the
coverage assigned to the species level and renormalised to 100%; the unassigned share is
kept only as a quality-control measure.
"""
from __future__ import annotations

import csv
import io
import math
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
          f"与{METAPACKAGE}；分类到种的覆盖度内归一化")
LIMITATIONS = (
    "参考人群按MicrobiomeRepo整理的healthy_control标签、成年和明确当前不用抗生素筛选；这些字段部分由原文全文或摘要"
    "自动提取并附置信度，不等同于经完整临床筛查的正常人群或合格供体。",
    "参考谱为Sandpiper对公开原始数据的统一SingleM处理（未去宿主），待测为本地去宿主reads；仅用分类到种的覆盖度"
    "归一化，未分类到种的部分只用于质控，不参与比较。",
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


def reference_dir() -> Path:
    return runtime_path("WGS_MREPO_REFERENCE_DIR", "reference", "microbiomerepo", "v1")


def profiles_dir() -> Path:
    return runtime_path("WGS_MREPO_PROFILES_DIR", "reference-targets", "microbiomerepo")


def profile_from_condensed(raw: bytes, *, profiler_version: str = TARGET_VERSION,
                           metapackage: str = METAPACKAGE) -> bytes:
    """Convert one sample's unfilled SingleM condensed profile into the species target profile.

    Coverage in a condensed profile is not cumulative: each line carries only the coverage
    assigned at that rank.  The root coverage is therefore the sum of every line, and a
    species' relative abundance is its coverage over that sum (as in Sandpiper/MicrobiomeRepo).
    """
    rows = [row for row in csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter="\t") if row]
    if not rows or rows[0] != ["sample", "coverage", "taxonomy"]:
        raise ValueError("unexpected SingleM condensed profile header")
    if len({row[0] for row in rows[1:]}) > 1:
        raise ValueError("expected a single-sample condensed profile")
    total = 0.0
    species: dict[str, float] = {}
    for row in rows[1:]:
        if len(row) != 3:
            raise ValueError("malformed condensed profile row")
        coverage = finite(row[1])
        if coverage is None or coverage < 0:
            raise ValueError("invalid coverage")
        total += coverage
        ranks = [part.strip() for part in row[2].split(";") if part.strip()]
        if ranks and ranks[0] == "Root":
            ranks = ranks[1:]
        if ranks and ranks[-1].startswith("s__"):
            lineage = "|".join(ranks)
            if lineage in species:
                raise ValueError("duplicate species in condensed profile")
            species[lineage] = coverage
    known = math.fsum(species.values())
    if total <= 0 or known <= 0:
        raise ValueError("no species-level coverage")
    lines = [f"#SingleM {profiler_version}", f"#taxonomy_database {TAXONOMY}", f"#metapackage {metapackage}",
             f"#root_coverage {total:.10g}", f"#species_coverage {known:.10g}",
             f"#known_species_fraction {known / total:.10g}", "\t".join(PROFILE_COLUMNS)]
    for lineage, coverage in sorted(species.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"{lineage}\t{coverage:.10g}\t{100 * coverage / total:.10g}")
    return ("\n".join(lines) + "\n").encode()


def read_target(raw: bytes) -> tuple[dict[str, float], dict]:
    """Species -> % of root coverage, plus the pipeline header; strict, never partial."""
    profile: dict[str, float] = {}
    pipeline = {"profiler": "SingleM"}
    columns = None
    for line in raw.decode("utf-8-sig").splitlines():
        if line.startswith("#"):
            key, _, value = line[1:].strip().partition(" ")
            if key in _HEADER_FIELDS:
                pipeline[_HEADER_FIELDS[key]] = value.strip()
            continue
        if not line.strip():
            continue
        fields = line.split("\t")
        if columns is None:
            columns = fields
            if columns != PROFILE_COLUMNS:
                raise PopulationReferenceError("invalid_target")
            continue
        if len(fields) != 3 or not fields[0].rsplit("|", 1)[-1].startswith("s__"):
            raise PopulationReferenceError("invalid_target")
        key = species_key(fields[0])
        coverage, value = finite(fields[1]), finite(fields[2])
        if (not key or key in profile or coverage is None or coverage < 0
                or value is None or not 0 <= value <= 100):
            raise PopulationReferenceError("invalid_target")
        profile[key] = value
    if columns is None:
        raise PopulationReferenceError("invalid_target")
    population.normalize(profile)
    return profile, pipeline


def profile_summary(raw: bytes) -> dict:
    """Species-resolution QC figures recorded in the target profile header."""
    summary: dict = {}
    for line in raw.decode("utf-8-sig").splitlines():
        if line.startswith("#"):
            key, _, value = line[1:].strip().partition(" ")
            if key in _SUMMARY_FIELDS:
                summary[key] = finite(value)
    profile, _ = read_target(raw)
    summary["n_species"] = sum(value > 0 for value in profile.values())
    if any(summary.get(key) is None for key in _SUMMARY_FIELDS):
        raise PopulationReferenceError("invalid_target")
    return summary


SPEC = population.ProviderSpec(provider=PROVIDER, version=VERSION, pipeline=PIPELINE,
    target_pipeline=TARGET_PIPELINE, normalization=NORMALIZATION, phenotype=PHENOTYPE,
    population=POPULATION, scope=SCOPE, method=METHOD, reference_dir=reference_dir,
    profiles_dir=profiles_dir, limitations=LIMITATIONS, short_label=SHORT_LABEL, target_reader=read_target)


def pipeline_matches(pipeline: dict) -> bool:
    return isinstance(pipeline, dict) and pipeline == dict(SPEC.target_pipeline)


def _valid_qc(qc) -> bool:
    return (isinstance(qc, dict) and all(finite(qc.get(key)) is not None for key in
            ("min_known_species_fraction", "min_species", "min_reads", "min_health_condition_confidence")))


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


def _low_resolution(sample_id: str, qc: dict):
    """The reference QC thresholds also gate the target; unreadable targets are left to compare()."""
    if not valid_sample_id(sample_id):
        return None
    try:
        summary = profile_summary((profiles_dir() / sample_id / "profile.tsv").read_bytes())
    except (OSError, ValueError, TypeError, UnicodeError):
        return None
    if (summary["known_species_fraction"] < qc["min_known_species_fraction"]
            or summary["n_species"] < qc["min_species"]):
        return summary
    return None


def compare(sample_id: str, metadata: dict) -> dict:
    try:
        criteria = load_bundle(reference_dir())[0]["selection_criteria"]
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, csv.Error):
        criteria = None
    if criteria is not None:
        summary = _low_resolution(sample_id, criteria["qc"])
        if summary is not None:
            reason = "target_low_species_resolution"
            return {"species": [], "diversity": [], "audit": {
                "provider": PROVIDER, "status": "unavailable", "configured": True, "generated_by": VERSION,
                "file": str(reference_dir()), "reference_population": POPULATION, "normalization": NORMALIZATION,
                "scope": SCOPE, "pipeline": dict(PIPELINE), "short_label": SHORT_LABEL, "method": METHOD,
                "reason": reason, "reason_cn": REASONS[reason], "display_status": "未建立健康对照",
                "target_species_resolution": summary, "reference_qc": dict(criteria["qc"])}}
    from .cmd import community_ordination
    result = population.compare(sample_id, metadata, spec=SPEC, loader=load_bundle,
                                ordination=community_ordination, reasons=REASONS)
    if criteria is None:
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
