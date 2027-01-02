#!/usr/bin/env python3
"""
Generate a TRQP Combined Assurance Manifest that conforms to:
  schemas/combined-assurance-manifest.schema.json

Design goals:
- Zero-magic: explicit args map directly to schema fields
- Portable: stdlib-only by default (jsonschema validation optional)
- CI-friendly: stable output, deterministic timestamp option
- Operational-stack aware: can ingest CTS/TSPP report metadata directly
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional


def _utc_now_rfc3339() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_artifact(spec: str) -> Dict[str, Any]:
    parts = spec.split(":")
    if len(parts) < 2:
        raise ValueError(f"Invalid --artifact '{spec}'. Expected 'kind:path[:produced_by...]'.")
    kind, path = parts[0].strip(), parts[1].strip()
    if not kind or not path:
        raise ValueError(f"Invalid --artifact '{spec}'. kind and path are required.")

    a: Dict[str, Any] = {"kind": kind, "path": path}
    if len(parts) >= 3 and parts[2].strip():
        a["produced_by"] = parts[2].strip()
    if len(parts) >= 4 and parts[3].strip():
        a["media_type"] = parts[3].strip()
    if len(parts) >= 5 and parts[4].strip():
        a["format"] = parts[4].strip()
    if len(parts) >= 6 and parts[5].strip():
        a["notes"] = parts[5].strip()
    return a


def _parse_tis_artifact_ref(spec: Optional[str]) -> Optional[Dict[str, Any]]:
    if not spec:
        return None
    parts = spec.split(":", 3)
    if len(parts) < 2:
        raise ValueError(f"Invalid TIS artifact reference '{spec}'. Expected 'schema:path[:sha256][:notes]'.")
    schema, path = parts[0].strip(), parts[1].strip()
    if not schema or not path:
        raise ValueError(f"Invalid TIS artifact reference '{spec}'. schema and path are required.")
    ref: Dict[str, Any] = {"schema": schema, "path": path}
    if len(parts) >= 3 and parts[2].strip():
        ref["sha256"] = parts[2].strip()
    if len(parts) >= 4 and parts[3].strip():
        ref["notes"] = parts[3].strip()
    return ref


def _maybe_add_sha256(artifact: Dict[str, Any], base_dir: Path) -> None:
    p = base_dir / artifact["path"]
    if p.exists() and p.is_file():
        artifact["sha256"] = _sha256_file(p)


def _load_json(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _validate(schema_path: Path, doc: Dict[str, Any]) -> None:
    try:
        from jsonschema import Draft202012Validator  # type: ignore
    except Exception as e:  # pragma: no cover
        raise RuntimeError("jsonschema is not installed. Install with: python -m pip install jsonschema") from e

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(doc)


def _infer_status(report: Dict[str, Any], fail_key: str = "FAIL", pass_key: str = "PASS") -> Optional[str]:
    """Classify producer evidence; unresolved test outcomes cannot yield PASS."""
    summary = report.get("summary") if isinstance(report, dict) else None
    if not isinstance(summary, dict) or not summary:
        return None
    unresolved = ("ERROR", "SKIP", "XFAIL", "NOT_TESTED", "INDETERMINATE",
                  "NOT_IMPLEMENTED", "UNKNOWN", "UNAVAILABLE", "REASSESS_REQUIRED",
                  "INVALID", "TIMEOUT", "WARN")
    # Do not coerce fractional, textual or boolean evidence into a verdict.
    counts = {key: summary.get(key, 0) for key in (fail_key, pass_key, *unresolved)}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        return "partial"
    exit_status = summary.get("exit_status", 0)
    if type(exit_status) is not int:
        return "partial"
    metadata = {"exit_status", "coverage_index", "evidence_completeness",
                "posture_score", "control_satisfaction"}
    if set(summary) - {fail_key, pass_key, *unresolved} - metadata:
        return "partial"
    if counts[fail_key] > 0:
        return "fail"
    if any(counts[key] > 0 for key in unresolved):
        return "partial"
    if counts[pass_key] > 0 and exit_status == 0:
        return "pass"
    return "partial"


def _assert_no_positive_override(reported: Optional[str], inferred: Optional[str], label: str) -> None:
    """A manually supplied status may narrow, but not upgrade, report-backed evidence."""
    rank = {"fail": 0, "partial": 1, "pass": 2}
    if reported and (inferred is None or rank[reported] > rank[inferred]):
        raise SystemExit(f"{label} cannot override incomplete or negative producer evidence")


def _summary_number(report: Dict[str, Any], key: str) -> Optional[float]:
    summary = report.get("summary", {}) if isinstance(report, dict) else {}
    value = summary.get(key)
    if value is None:
        return None
    try:
        return float(value)
    except Exception:
        return None


def _require_equal(label: str, left: Any, right: Any) -> None:
    if left is not None and right is not None and left != right:
        raise SystemExit(f"{label} mismatch: {left!r} != {right!r}")


def _require_verified_target_state(report: Dict[str, Any], producer: str) -> Dict[str, Any]:
    state = report.get("target_state")
    if not isinstance(state, dict):
        raise SystemExit(f"{producer} target_state missing")
    if state.get("status") != "verified":
        raise SystemExit(f"{producer} target_state is not verified")
    if (state.get("algorithm") != "sha256" or not isinstance(state.get("digest"), str)
            or re.fullmatch(r"[a-f0-9]{64}", state["digest"]) is None
            or state.get("identity") != f"sha256:{state['digest']}"):
        raise SystemExit(f"{producer} target_state digest is invalid")
    return state


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Generate a Combined Assurance Manifest (JSON).")
    p.add_argument("--manifest-version", default="0.2.0")
    p.add_argument("--generated-at", default=None)
    p.add_argument("--run-id", default=None, help="Shared operational stack run identifier.")
    p.add_argument("--target-id", default=None, help="Stable evaluated service identifier.")

    p.add_argument("--build-id", required=True)
    p.add_argument("--target", required=True)
    p.add_argument("--hub-commit", default=None)
    p.add_argument("--ci-run-url", default=None)

    p.add_argument("--cs-version", default=None)
    p.add_argument("--cs-profile-id", default=None)
    p.add_argument("--cs-run-id", default=None)
    p.add_argument("--tspp-version", default=None)
    p.add_argument("--tspp-assurance-level", default=None, choices=["AL1", "AL2", "AL3", "AL4"])
    p.add_argument("--tspp-run-id", default=None)

    p.add_argument("--cts-report", default=None, help="Optional CTS report JSON to ingest.")
    p.add_argument("--tspp-report", default=None, help="Optional TSPP report JSON to ingest.")

    p.add_argument("--artifact", action="append", default=[])
    p.add_argument("--base-dir", default=".")

    p.add_argument("--lifecycle-state", default=None, choices=["draft", "active", "suspended", "deprecated", "revoked", "retired", "unknown"])
    p.add_argument("--lifecycle-status-feed-uri", default=None)
    p.add_argument("--lifecycle-last-checked-at", default=None)
    p.add_argument("--revocation-supported", default=None, choices=["true", "false"])
    p.add_argument("--revocation-sla-seconds", default=None, type=int)

    p.add_argument("--tsmm-model-version", default=None)
    p.add_argument("--tsmm-governance-context", default=None)
    p.add_argument("--tsmm-authority-id", default=None)
    p.add_argument("--tsmm-authority-type", default=None)
    p.add_argument("--tsmm-delegation-scope", default=None)
    p.add_argument("--tsmm-scope-limitation", action="append", default=[])
    p.add_argument("--tsmm-decision-type", default=None)
    p.add_argument("--tsmm-decision-effect", default=None)
    p.add_argument("--tsmm-policy-basis", default=None)

    p.add_argument("--tis-version", default=None)
    p.add_argument("--tis-evidence-bundle-manifest", default=None, help="schema:path[:sha256][:notes]")
    p.add_argument("--tis-conformance-declaration", default=None, help="schema:path[:sha256][:notes]")
    p.add_argument("--tis-decision-receipt", default=None, help="schema:path[:sha256][:notes]")
    p.add_argument("--tis-registry-publication", default=None, help="schema:path[:sha256][:notes]")
    p.add_argument("--tis-status-or-revocation-evidence", default=None, help="schema:path[:sha256][:notes]")

    p.add_argument("--overall-status", default=None, choices=["pass", "fail", "partial"])
    p.add_argument("--conformance-status", default=None, choices=["pass", "fail", "partial"])
    p.add_argument("--tspp-status", default=None, choices=["pass", "fail", "partial"])
    p.add_argument("--notes", default=None)

    p.add_argument("--generator-name", default="trqp-assurance-hub:generate-manifest")
    p.add_argument("--generator-version", default=None)
    p.add_argument("--generator-uri", default="https://github.com/sankarshanmukhopadhyay/trqp-assurance-hub")

    p.add_argument("--out", required=True)
    p.add_argument("--schema", default=None)
    p.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Validate all inputs and preview the manifest without writing any output files. "
            "Exits 0 if all inputs are valid, non-zero on any validation failure."
        ),
    )
    args = p.parse_args(argv)

    generated_at = args.generated_at or _utc_now_rfc3339()
    cts_report = _load_json(args.cts_report)
    tspp_report = _load_json(args.tspp_report)

    run_id = args.run_id or cts_report.get("run_id") or tspp_report.get("run_id") or args.build_id
    target_id = args.target_id or cts_report.get("target_id") or tspp_report.get("target_id") or args.target

    _require_equal("CTS vs TSPP run_id", cts_report.get("run_id"), tspp_report.get("run_id"))
    _require_equal("CTS vs TSPP target_id", cts_report.get("target_id"), tspp_report.get("target_id"))
    report_backed = bool(args.cts_report or args.tspp_report)
    cts_target_state: Dict[str, Any] = {}
    tspp_target_state: Dict[str, Any] = {}
    if report_backed:
        if not args.cts_report or not args.tspp_report:
            raise SystemExit("CTS and TSPP reports must both be supplied for report-backed manifest generation")
        cts_target_state = _require_verified_target_state(cts_report, "CTS")
        tspp_target_state = _require_verified_target_state(tspp_report, "TSPP")
        _require_equal("CTS vs TSPP target_state.digest", cts_target_state.get("digest"), tspp_target_state.get("digest"))
    _require_equal("manifest build.run_id vs CTS report", run_id, cts_report.get("run_id"))
    _require_equal("manifest build.run_id vs TSPP report", run_id, tspp_report.get("run_id"))
    _require_equal("manifest build.target_id vs CTS report", target_id, cts_report.get("target_id"))
    _require_equal("manifest build.target_id vs TSPP report", target_id, tspp_report.get("target_id"))

    build: Dict[str, Any] = {
        "build_id": args.build_id,
        "target": args.target,
        "run_id": run_id,
        "target_id": target_id,
    }
    if cts_target_state:
        build["target_state"] = dict(cts_target_state)
    if args.hub_commit:
        build["commit"] = args.hub_commit
    if args.ci_run_url:
        build["ci_run_url"] = args.ci_run_url

    cs_version = args.cs_version or cts_report.get("tool", {}).get("version") or cts_report.get("suite_version")
    cs_profile_id = args.cs_profile_id or cts_report.get("profile_id") or cts_report.get("profile")
    cs_run_id = args.cs_run_id or cts_report.get("run_id")
    tspp_version = args.tspp_version or tspp_report.get("tool", {}).get("version") or tspp_report.get("tool_version")
    tspp_assurance_level = (
        args.tspp_assurance_level
        or tspp_report.get("assurance_level")
        or tspp_report.get("target", {}).get("expected_assurance_level")
    )
    tspp_run_id = args.tspp_run_id or tspp_report.get("run_id")

    if not all([cs_version, cs_profile_id, cs_run_id, tspp_version, tspp_assurance_level, tspp_run_id]):
        missing = [
            name
            for name, value in [
                ("cs-version", cs_version),
                ("cs-profile-id", cs_profile_id),
                ("cs-run-id", cs_run_id),
                ("tspp-version", tspp_version),
                ("tspp-assurance-level", tspp_assurance_level),
                ("tspp-run-id", tspp_run_id),
            ]
            if not value
        ]
        raise SystemExit(f"Missing tool metadata for manifest generation: {', '.join(missing)}")

    doc: Dict[str, Any] = {
        "manifest_version": args.manifest_version,
        "generated_at": generated_at,
        "build": build,
        "tools": {
            "trqp_conformance_suite": {
                "version": cs_version,
                "profile_id": cs_profile_id,
                "run_id": cs_run_id,
            },
            "trqp_tspp": {
                "version": tspp_version,
                "assurance_level": tspp_assurance_level,
                "run_id": tspp_run_id,
            },
        },
        "artifacts": [],
        "generator": {
            "name": args.generator_name,
            **({"version": args.generator_version} if args.generator_version else {}),
            **({"uri": args.generator_uri} if args.generator_uri else {}),
        },
    }

    lifecycle_publication = tspp_report.get("lifecycle_publication") or tspp_report.get("metadata", {}).get("lifecycle_publication") or {}
    lifecycle_state = args.lifecycle_state
    lifecycle_status_feed_uri = args.lifecycle_status_feed_uri or lifecycle_publication.get("status_feed_uri")
    revocation_supported = (
        (args.revocation_supported == "true")
        if args.revocation_supported is not None
        else lifecycle_publication.get("revocation_supported")
    )
    revocation_sla_seconds = args.revocation_sla_seconds
    if revocation_sla_seconds is None:
        revocation_sla_seconds = lifecycle_publication.get("sla_seconds")

    if lifecycle_state or lifecycle_status_feed_uri or revocation_supported is not None or revocation_sla_seconds is not None:
        doc["lifecycle"] = {
            "state": lifecycle_state or "unknown",
            **({"status_feed_uri": lifecycle_status_feed_uri} if lifecycle_status_feed_uri else {}),
            **({"revocation_supported": revocation_supported} if revocation_supported is not None else {}),
            **({"sla_seconds": revocation_sla_seconds} if revocation_sla_seconds is not None else {}),
            **({"last_checked_at": args.lifecycle_last_checked_at or generated_at} if (args.lifecycle_last_checked_at or lifecycle_status_feed_uri) else {}),
        }

    if any(
        [
            args.tsmm_model_version,
            args.tsmm_governance_context,
            args.tsmm_authority_id,
            args.tsmm_authority_type,
            args.tsmm_delegation_scope,
            args.tsmm_scope_limitation,
            args.tsmm_decision_type,
            args.tsmm_decision_effect,
            args.tsmm_policy_basis,
        ]
    ):
        tsmm_mapping: Dict[str, Any] = {}
        if args.tsmm_model_version:
            tsmm_mapping["model_version"] = args.tsmm_model_version
        if args.tsmm_governance_context:
            tsmm_mapping["governance_context"] = args.tsmm_governance_context
        authority: Dict[str, Any] = {}
        if args.tsmm_authority_id:
            authority["authority_id"] = args.tsmm_authority_id
        if args.tsmm_authority_type:
            authority["authority_type"] = args.tsmm_authority_type
        if args.tsmm_delegation_scope:
            authority["delegation_scope"] = args.tsmm_delegation_scope
        if args.tsmm_scope_limitation:
            authority["scope_limitations"] = args.tsmm_scope_limitation
        if authority:
            tsmm_mapping["authority"] = authority
        decision: Dict[str, Any] = {}
        if args.tsmm_decision_type:
            decision["decision_type"] = args.tsmm_decision_type
        if args.tsmm_decision_effect:
            decision["effect"] = args.tsmm_decision_effect
        if args.tsmm_policy_basis:
            decision["policy_basis"] = args.tsmm_policy_basis
        if decision:
            tsmm_mapping["decision"] = decision
        doc["tsmm_mapping"] = tsmm_mapping

    tis_refs = {
        "evidence_bundle_manifest": _parse_tis_artifact_ref(args.tis_evidence_bundle_manifest),
        "conformance_declaration": _parse_tis_artifact_ref(args.tis_conformance_declaration),
        "decision_receipt": _parse_tis_artifact_ref(args.tis_decision_receipt),
        "registry_publication": _parse_tis_artifact_ref(args.tis_registry_publication),
        "status_or_revocation_evidence": _parse_tis_artifact_ref(args.tis_status_or_revocation_evidence),
    }
    if args.tis_version or any(tis_refs.values()):
        tis_artifacts: Dict[str, Any] = {}
        if args.tis_version:
            tis_artifacts["tis_version"] = args.tis_version
        for key, value in tis_refs.items():
            if value:
                tis_artifacts[key] = value
        doc["tis_artifacts"] = tis_artifacts

    base_dir = Path(args.base_dir).resolve()
    artifacts: List[Dict[str, Any]] = []
    for spec in args.artifact:
        a = _parse_artifact(spec)
        _maybe_add_sha256(a, base_dir)
        artifacts.append(a)
    doc["artifacts"] = artifacts

    inferred_cts = _infer_status(cts_report)
    inferred_tspp = _infer_status(tspp_report)
    if report_backed:
        _assert_no_positive_override(args.conformance_status, inferred_cts, "conformance_status")
        _assert_no_positive_override(args.tspp_status, inferred_tspp, "tspp_status")
    conformance_status = args.conformance_status or inferred_cts
    tspp_status = args.tspp_status or inferred_tspp
    statuses = [s for s in [conformance_status, tspp_status] if s]
    if "fail" in statuses:
        inferred_overall = "fail"
    elif statuses and all(s == "pass" for s in statuses):
        inferred_overall = "pass"
    elif statuses:
        inferred_overall = "partial"
    else:
        inferred_overall = None
    if report_backed:
        _assert_no_positive_override(args.overall_status, inferred_overall, "overall_status")
    overall_status = args.overall_status or inferred_overall

    posture_score = _summary_number(tspp_report, "posture_score")
    coverage_index = _summary_number(cts_report, "coverage_index")
    evidence_completeness = _summary_number(cts_report, "evidence_completeness")
    assurance_tier = tspp_assurance_level if tspp_assurance_level in {"AL1", "AL2", "AL3", "AL4"} else None

    if any(
        [
            overall_status,
            conformance_status,
            tspp_status,
            args.notes,
            posture_score is not None,
            coverage_index is not None,
            evidence_completeness is not None,
            assurance_tier,
        ]
    ):
        summary: Dict[str, Any] = {}
        if overall_status:
            summary["overall_status"] = overall_status
        if conformance_status:
            summary["conformance_status"] = conformance_status
        if tspp_status:
            summary["tspp_status"] = tspp_status
        if posture_score is not None:
            summary["posture_score"] = posture_score
        if coverage_index is not None:
            summary["coverage_index"] = coverage_index
        if evidence_completeness is not None:
            summary["evidence_completeness"] = evidence_completeness
        if assurance_tier:
            summary["assurance_tier"] = assurance_tier
        if args.notes:
            summary["notes"] = args.notes
        doc["summary"] = summary

    if args.schema:
        _validate(Path(args.schema), doc)

    if args.dry_run:
        print(json.dumps(doc, indent=2, ensure_ascii=False))
        return 0

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
