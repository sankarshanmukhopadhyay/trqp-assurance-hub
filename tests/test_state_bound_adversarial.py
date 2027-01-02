"""Adversarial reduction and state-contract checks for the operational Hub path."""
import pytest
from tools.run_state_bound_assurance import producer_status, require_verified_state, require_state_pair


@pytest.mark.parametrize("summary", [
    {"PASS": 1, "ERROR": 1},
    {"PASS": 2, "SKIP": 1},
    {"PASS": 1, "NOT_TESTED": 1},
    {"PASS": 1, "INDETERMINATE": 1},
    {"PASS": 1, "NOT_IMPLEMENTED": 1},
    {"PASS": "invalid"},
    {"PASS": -1},
])
def test_incomplete_or_invalid_producer_evidence_never_passes(summary):
    assert producer_status({"summary": summary}) == "indeterminate"


def test_explicit_negative_result_is_preserved():
    assert producer_status({"summary": {"FAIL": 1, "PASS": 1, "ERROR": 2}}) == "fail"


def test_complete_positive_result_is_accepted():
    assert producer_status({"summary": {"PASS": 2, "FAIL": 0, "NOT_APPLICABLE": 1},
                            "results": [{"result": "PASS"}, {"result": "PASS"},
                                        {"result": "NOT_APPLICABLE"}]}, require_details=True) == "pass"


def test_empty_summary_is_not_success():
    assert producer_status({"summary": {}}) == "indeterminate"
    assert producer_status({}) == "indeterminate"


def _state(digest):
    return {"algorithm": "sha256", "digest": digest, "identity": "sha256:" + digest,
            "source": "snapshot.json", "status": "verified"}


@pytest.mark.parametrize("digest", ["z" * 64, "A" * 64, "a" * 63, ""])
def test_invalid_sha256_identity_rejected(digest):
    with pytest.raises(SystemExit, match="digest invalid"):
        require_verified_state({"target_state": _state(digest)}, "CTS")


def test_valid_state_pair_does_not_establish_live_deployment_authenticity():
    cts = {"target_state": _state("a" * 64)}
    tspp = {"target_state": _state("a" * 64)}
    assert require_state_pair(cts, tspp)["digest"] == "a" * 64
    # Live deployment provenance is an external assurance proposition, not asserted here.


def test_state_bound_cli_does_not_publish_pass_for_mixed_operational_evidence(tmp_path, monkeypatch):
    """Exercise the consumer-facing composition entry point, not only the reducer."""
    import json
    import sys
    from tools import run_state_bound_assurance as state_bound

    import hashlib
    snapshot_file = tmp_path / "snapshot.json"
    snapshot_file.write_bytes(b"fixture state")
    snapshot = _state(hashlib.sha256(snapshot_file.read_bytes()).hexdigest())
    cts = {
        "run_id": "adversarial-1", "target_id": "service-1",
        "target_state": snapshot, "suite_version": "1.11.1",
        "summary": {"PASS": 2, "FAIL": 0, "ERROR": 1},
        "results": [{"result": "PASS"}, {"result": "PASS"}, {"result": "ERROR"}],
    }
    tspp = {
        "run_id": "adversarial-1", "target_id": "service-1",
        "target_state": snapshot, "tool_version": "0.18.1",
        "summary": {"PASS": 2, "FAIL": 0, "NOT_TESTED": 0},
        "results": [{"outcome": "PASS"}, {"outcome": "PASS"}],
    }
    cp, tp, dp = [tmp_path / name for name in ("cts.json", "tspp.json", "determinism.json")]
    cp.write_text(json.dumps(cts), encoding="utf-8")
    tp.write_text(json.dumps(tspp), encoding="utf-8")
    dp.write_text("{}", encoding="utf-8")
    source_file = tmp_path / "source-run.json"
    source_file.write_text(json.dumps({"test_run_id": "fixture-source",
                                       "target_id": "service-1", "target_state": snapshot}))
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({"policy_id": "cts-policy", "policy_version": "1.0.0"}))
    import hashlib
    monkeypatch.setattr(state_bound, "load_and_validate", lambda path: {
        "source": {"run_id": "fixture-source", "target_state": snapshot},
        "replay": {"run_id": "fixture-replay", "target_state": snapshot},
        "policy": {"id": "cts-policy", "version": "1.0.0",
                   "sha256": hashlib.sha256(policy_file.read_bytes()).hexdigest()}
    })
    monkeypatch.setattr(state_bound, "assurance_projection", lambda raw: {"verified": True})
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", [
        "run_state_bound_assurance.py", "--cts-report", str(cp),
        "--tspp-report", str(tp), "--cts-determinism-report", str(dp),
        "--cts-replay-source-run", str(source_file),
        "--cts-replay-policy-file", str(policy_file),
        "--target-state-file", str(snapshot_file),
        "--out", str(out),
    ])

    assert state_bound.main() == 0
    decision = json.loads((out / "assurance-decision.json").read_text(encoding="utf-8"))
    manifest = json.loads((out / "state-bound-assurance-manifest.json").read_text(encoding="utf-8"))
    assert decision["outcome"] == "indeterminate"
    assert manifest["producer_results"]["cts"] == "indeterminate"
    assert manifest["producer_results"]["tspp"] == "pass"

    # A fractional positive count formerly truncated to the observed detail
    # count and could reach the consumer decision as PASS.
    cts["summary"] = {"PASS": 2.9, "FAIL": 0}
    cts["results"] = [{"result": "PASS"}, {"result": "PASS"}]
    cp.write_text(json.dumps(cts), encoding="utf-8")
    assert state_bound.main() == 0
    refreshed = json.loads((out / "assurance-decision.json").read_text(encoding="utf-8"))
    assert refreshed["outcome"] == "indeterminate"
    refreshed_manifest = json.loads((out / "state-bound-assurance-manifest.json").read_text(encoding="utf-8"))
    assert refreshed_manifest["producer_results"]["cts"] == "indeterminate"


def test_nonzero_producer_exit_never_becomes_pass():
    assert producer_status({"summary": {"PASS": 1, "FAIL": 0, "exit_status": 2}}) == "indeterminate"


def test_report_backed_manifest_does_not_upgrade_operational_uncertainty():
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("manifest_generator", root / "tools/generate-manifest.py")
    generator = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(generator)

    assert generator._infer_status({"summary": {"PASS": 1, "ERROR": 1}}) == "partial"
    assert generator._infer_status({"summary": {"PASS": 1, "NOT_TESTED": 1}}) == "partial"
    assert generator._infer_status({"summary": {"PASS": 1, "exit_status": 2}}) == "partial"
    assert generator._infer_status({"summary": {"PASS": 1, "FAIL": 0}}) == "pass"
    with pytest.raises(SystemExit, match="cannot override"):
        generator._assert_no_positive_override("pass", "partial", "overall_status")
    with pytest.raises(SystemExit, match="cannot override"):
        generator._assert_no_positive_override("pass", "fail", "conformance_status")



def test_contradictory_summary_and_detail_never_passes():
    report = {"summary": {"PASS": 2, "FAIL": 0},
              "results": [{"result": "PASS"}, {"result": "FAIL"}]}
    assert producer_status(report, require_details=True) == "indeterminate"


def test_unknown_operational_category_fails_closed():
    report = {"summary": {"PASS": 1, "WARN": 1},
              "results": [{"result": "PASS"}, {"result": "WARN"}]}
    assert producer_status(report, require_details=True) == "indeterminate"


def test_missing_results_cannot_produce_state_bound_pass():
    assert producer_status({"summary": {"PASS": 2}}, require_details=True) == "indeterminate"


def test_missing_state_source_is_not_verified():
    state = _state("a" * 64)
    state.pop("source")
    with pytest.raises(SystemExit, match="source missing"):
        require_verified_state({"target_state": state}, "TSPP")



def test_snapshot_correlation_rejects_cooperating_false_digest(tmp_path):
    from tools.run_state_bound_assurance import verify_supplied_snapshot
    sample = tmp_path / "snapshot.json"
    sample.write_bytes(b"running deployment state")
    forged = _state("a" * 64)
    with pytest.raises(SystemExit, match="snapshot bytes do not match"):
        verify_supplied_snapshot(forged, forged, sample)


def test_snapshot_source_label_is_not_mistaken_for_file_path(tmp_path):
    import hashlib
    from tools.run_state_bound_assurance import verify_supplied_snapshot
    sample = tmp_path / "snapshot.json"
    sample.write_bytes(b"fixed snapshot")
    state = _state(hashlib.sha256(sample.read_bytes()).hexdigest())
    state["source"] = "operator-deployment-snapshot-reference"
    assert verify_supplied_snapshot(state, state, sample) == state["digest"]



def test_foreign_replay_source_execution_is_rejected(tmp_path):
    import hashlib
    import json
    from tools.run_state_bound_assurance import verify_replay_source_and_policy
    snapshot = _state("a" * 64)
    source = tmp_path / "source.json"
    source.write_text(json.dumps({"test_run_id": "expected-run", "target_id": "service-1",
                                  "target_state": snapshot}))
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"policy_id": "cts-p", "policy_version": "1.0"}))
    doc = {"source": {"run_id": "foreign-run"}, "policy": {
        "id": "cts-p", "version": "1.0", "sha256": hashlib.sha256(policy.read_bytes()).hexdigest()}}
    with pytest.raises(SystemExit, match="source run"):
        verify_replay_source_and_policy({"target_id": "service-1"}, snapshot, doc, source, policy)


def test_policy_digest_tampering_is_rejected(tmp_path):
    import json
    from tools.run_state_bound_assurance import verify_replay_source_and_policy
    snapshot = _state("a" * 64)
    source, policy = tmp_path / "run.json", tmp_path / "policy.json"
    source.write_text(json.dumps({"test_run_id": "fixture", "target_id": "service-1",
                                  "target_state": snapshot}))
    policy.write_text(json.dumps({"policy_id": "cts-p", "policy_version": "1.0"}))
    doc = {"source": {"run_id": "fixture"}, "policy": {
        "id": "cts-p", "version": "1.0", "sha256": "b"*64}}
    with pytest.raises(SystemExit, match="policy digest mismatch"):
        verify_replay_source_and_policy({"target_id": "service-1"}, snapshot, doc, source, policy)

@pytest.mark.parametrize("field,value", [
    ("PASS", 1.9), ("PASS", True), ("PASS", "1"), ("PASS", None),
    ("FAIL", 0.9), ("ERROR", 0.9), ("NOT_TESTED", 0.9),
    ("exit_status", 0.9), ("exit_status", "0"), ("exit_status", False),
])
def test_noninteger_summary_or_exit_cannot_become_state_bound_pass(field, value):
    summary = {"PASS": 1, "FAIL": 0, field: value}
    report = {"summary": summary, "results": [{"result": "PASS"}]}
    assert producer_status(report, require_details=True) == "indeterminate"


def test_manifest_inference_rejects_fractional_and_coercible_evidence():
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("manifest_generator_noninteger", root / "tools/generate-manifest.py")
    generator = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(generator)
    for field, value in [("PASS", 1.9), ("FAIL", 0.9), ("ERROR", 0.9),
                         ("exit_status", 0.9), ("PASS", "1"), ("PASS", True)]:
        summary = {"PASS": 1, "FAIL": 0, field: value}
        assert generator._infer_status({"summary": summary}) == "partial"
        with pytest.raises(SystemExit, match="cannot override"):
            generator._assert_no_positive_override("pass", "partial", "overall_status")


def test_manifest_inference_cannot_ignore_unknown_or_warning_outcome_categories():
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("manifest_generator_categories", root / "tools/generate-manifest.py")
    generator = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(generator)
    for category in ("WARN", "TIMEOUT", "UNSUPPORTED_STATUS"):
        summary = {"PASS": 1, category: 1}
        assert generator._infer_status({"summary": summary}) == "partial"
        with pytest.raises(SystemExit, match="cannot override"):
            generator._assert_no_positive_override("pass", "partial", "overall_status")
