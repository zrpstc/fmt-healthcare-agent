"""Prepare a separate SingleM / GTDB R232 spectrum for the MicrobiomeRepo reference.

Runs only when ``WGS_HEALTHY_REFERENCE_PROVIDER=microbiomerepo``.  Report rendering stays
offline: it reads the published profile and never starts profiling.
"""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from wgs_fmt_platform.paths import (bioinformatics_database_root, bioinformatics_env_root, bioinformatics_root,
                                    project_path, tool_environment)
from wgs_agent.reporting import mrepo

from .cmd_workflow import _digest_file, _fastq_depth, _json_write, _metadata, _publish
from .sample_registry import require_active, sample_lock

VERSION = "mrepo-workflow-v1"
_FALSE = {"0", "false", "no", "off"}


def provider() -> str:
    return os.environ.get("WGS_HEALTHY_REFERENCE_PROVIDER", "").strip().lower()


def enabled() -> bool:
    return (provider() == mrepo.PROVIDER
            and os.environ.get("WGS_MREPO_AUTO_PROFILE", "true").strip().lower() not in _FALSE)


def _state_path(sample_id):
    if not mrepo.valid_sample_id(sample_id):
        raise ValueError("invalid sample ID")
    return mrepo.profiles_dir() / ".workflow" / f"{sample_id}.json"


def get_status(sample_id):
    base = {"provider": mrepo.PROVIDER}
    if not enabled():
        return {"state": "disabled", "ready": False, **base}
    try:
        value = json.loads(_state_path(sample_id).read_bytes())
        if value.get("sample_id") != sample_id or value.get("state") not in {"running", "available", "failed"}:
            raise ValueError("invalid state")
        if value["state"] == "running":
            try:
                os.kill(int(value["pid"]), 0)
            except (OSError, ValueError, TypeError, KeyError):
                return {"state": "failed", "ready": False, "reason": "worker_interrupted", **base}
        if value["state"] == "available" and not all((mrepo.profiles_dir() / sample_id / name).is_file()
                                                     for name in ("profile.tsv", "provenance.json")):
            return {"state": "pending", "ready": False, "reason": "target_missing", **base}
        return {k: value[k] for k in ("state", "ready", "reason", "n_subjects", "updated_at") if k in value} | base
    except FileNotFoundError:
        return {"state": "pending", "ready": False, **base}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"state": "failed", "ready": False, "reason": "workflow_state_unreadable", **base}


def metapackage_payload(path: Path) -> tuple[Path, dict]:
    """Resolve a SingleM metapackage (or its Zenodo backpack) and check it is the pinned R232 one."""
    path = Path(path).resolve(strict=True)
    contents = json.loads((path / "CONTENTS.json").read_bytes())
    if not isinstance(contents, dict):
        raise ValueError("invalid metapackage contents")
    if "singlem_metapackage_version" not in contents:
        payload = contents.get("payload_directory")
        if "zenodo_backpack_version" not in contents or not isinstance(payload, str) or not payload:
            raise ValueError("not a SingleM metapackage")
        data_version = contents.get("data_version")
        if data_version is not None and str(data_version) != mrepo.METAPACKAGE_DATA_VERSION:
            raise ValueError("unexpected metapackage data version")
        inner = (path / payload).resolve(strict=True)
        if inner.parent != path:
            raise ValueError("unexpected metapackage payload location")
        return metapackage_payload(inner)
    taxonomy = str(contents.get("taxonomy_database_version", ""))
    if not re.search(r"(?<!\d)232(?!\d)", taxonomy):
        raise ValueError("metapackage is not GTDB R232")
    if not (path.name.startswith(mrepo.METAPACKAGE) or path.parent.name.startswith(mrepo.METAPACKAGE)):
        raise ValueError("unexpected metapackage")
    return path, contents


def _configuration():
    singlem = project_path(os.environ.get("WGS_SINGLEM_BIN") or bioinformatics_env_root() / "singlem/bin/singlem")
    if not singlem.is_file():
        raise FileNotFoundError("SingleM executable missing")
    configured = (os.environ.get("WGS_SINGLEM_METAPACKAGE")
                  or bioinformatics_database_root() / "singlem" / f"{mrepo.METAPACKAGE}.smpkg.zb")
    payload, contents = metapackage_payload(project_path(configured))
    environment = tool_environment(singlem.parent, dict(os.environ))
    version = subprocess.run([str(singlem), "--version"], capture_output=True, text=True,
                             env=environment, check=True, timeout=300)
    match = re.search(r"(\d+\.\d+\.\d+)", version.stdout + version.stderr)
    if not match or match[1] != mrepo.TARGET_VERSION:
        raise ValueError("wrong target profiler")
    config = {"pipeline": dict(mrepo.TARGET_PIPELINE), "singlem": str(singlem), "metapackage": str(payload),
              "metapackage_contents": {key: contents.get(key) for key in (
                  "singlem_metapackage_version", "taxonomy_database_name", "taxonomy_database_version")},
              "metapackage_contents_sha256": _digest_file(payload / "CONTENTS.json")}
    return singlem, payload, environment, config


def ensure_mrepo_profile(sample_id, *, output_root=None, group_json=None, metadata=None, threads=None):
    if not mrepo.valid_sample_id(sample_id):
        raise ValueError("invalid sample ID")
    if not enabled():
        return {"state": "disabled", "ready": False}
    try:
        with sample_lock(sample_id):
            require_active(sample_id)
            return _ensure_locked(sample_id, output_root, group_json, metadata, threads)
    except (OSError, ValueError, RuntimeError):
        return {"state": "failed", "ready": False, "reason": "workflow_unavailable"}


def _ensure_locked(sample_id, output_root, group_json, metadata, threads):
    state = {"sample_id": sample_id, "provider": mrepo.PROVIDER, "workflow_version": VERSION,
             "state": "running", "pid": os.getpid(), "ready": False}

    def save(**updates):
        state.update(updates, updated_at=datetime.now(UTC).isoformat())
        _json_write(_state_path(sample_id), state)
        return dict(state)

    save()
    try:
        values = _metadata(sample_id, group_json, metadata)
        if str(values.get("qc_status", "")).lower() in {"failed", "fail", "不通过", "未通过"}:
            return save(state="failed", reason="target_qc_failed")
        mrepo.load_bundle(mrepo.reference_dir())
        root = Path(output_root) if output_root is not None else bioinformatics_root()
        reads = (root / "clean_merged" / f"{sample_id}.dehosted.fastq.gz").resolve(strict=True)
        before = reads.stat()
        input_sha = _digest_file(reads)
        checked = reads.stat()
        if (before.st_size, before.st_mtime_ns) != (checked.st_size, checked.st_mtime_ns):
            return save(state="failed", reason="input_changed")
        singlem, payload, env, config = _configuration()
        folder = mrepo.profiles_dir() / sample_id
        reused = False
        old = {}
        try:
            old = json.loads((folder / "provenance.json").read_bytes())
            reused = (old.get("sample_id") == sample_id and old.get("workflow_version") == VERSION
                      and old.get("input_sha256") == input_sha
                      and old.get("analysis_configuration") == config
                      and old.get("normalization") == mrepo.NORMALIZATION
                      and old.get("profile_sha256") == _digest_file(folder / "profile.tsv"))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        depth_keys = ("number_reads", "number_bases", "depth_source")
        depth = ({key: old[key] for key in depth_keys} if reused and all(key in old for key in depth_keys)
                 else _fastq_depth(reads))
        depth_checked = reads.stat()
        if (before.st_size, before.st_mtime_ns) != (depth_checked.st_size, depth_checked.st_mtime_ns):
            return save(state="failed", reason="input_changed")
        updates = {**depth, "workflow_version": VERSION, "sample_id": sample_id, "pipeline": config["pipeline"],
                   "normalization": mrepo.NORMALIZATION, "input_sha256": input_sha,
                   "reads": str(reads), "reads_bytes": before.st_size,
                   "reads_mtime_ns": before.st_mtime_ns, "comparison_metadata": values,
                   "source_runs": str(values.get("source_runs", "")), "analysis_configuration": config}
        if not reused:
            folder.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
            with tempfile.TemporaryDirectory(prefix=".mrepo-profile-", dir=folder.parent) as temp:
                candidate = Path(temp) / sample_id
                candidate.mkdir(mode=0o750)
                work = Path(temp) / "tmp"
                work.mkdir(mode=0o750)
                condensed = candidate / "singlem.condensed.tsv"
                args = [str(singlem), "pipe", "--forward", str(reads), "--metapackage", str(payload),
                        "--taxonomic-profile", str(condensed),
                        "--threads", str(max(1, int(threads or os.environ.get("WGS_SINGLEM_THREADS", "4"))))]
                with (candidate / "run.log").open("wb") as log:
                    subprocess.run(args, env={**env, "TMPDIR": str(work)}, stdout=log, stderr=log, check=True)
                after = reads.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    return save(state="failed", reason="input_changed")
                raw = mrepo.profile_from_condensed(condensed.read_bytes())
                _, header = mrepo.read_target(raw)
                if header != dict(mrepo.TARGET_PIPELINE):
                    raise ValueError("incompatible target pipeline")
                (candidate / "profile.tsv").write_bytes(raw)
                _json_write(candidate / "provenance.json", {
                    **updates, "profile_sha256": mrepo.digest(raw),
                    "species_resolution": mrepo.profile_summary(raw),
                    "condensed_sha256": _digest_file(condensed)})
                _publish(candidate, folder)
        else:
            _json_write(folder / "provenance.json", {**old, **updates})
        comparison = mrepo.compare(sample_id, values)
        _json_write(folder / "comparison.json", comparison)
        audit = comparison["audit"]
        ready = audit.get("status") == "available"
        return save(state="available" if ready else "failed", ready=ready,
                    reason=audit.get("reason"), n_subjects=audit.get("n_subjects"), reused=reused,
                    reference_version=audit.get("version"))
    except PermissionError:
        return save(state="failed", reason="preparation_permission_denied")
    except FileNotFoundError:
        return save(state="failed", reason="preparation_input_missing")
    except subprocess.SubprocessError:
        return save(state="failed", reason="profiling_failed")
    except (OSError, ValueError, TypeError, KeyError):
        return save(state="failed", reason="preparation_validation_failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample-id", required=True)
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--group-json", type=Path)
    parser.add_argument("--threads", type=int)
    args = parser.parse_args()
    result = ensure_mrepo_profile(args.sample_id, output_root=args.output_root,
                                  group_json=args.group_json, threads=args.threads)
    print(json.dumps(result))
    raise SystemExit(0 if result["state"] in {"available", "disabled"} else 1)


if __name__ == "__main__":
    main()
