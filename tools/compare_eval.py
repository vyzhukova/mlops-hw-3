"""Compare the latest baseline and candidate evaluation artifacts."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "reports" / "results"


def latest(split, config):
    files = sorted(RESULTS.glob(f"eval-{split}-{config}-*.json"), key=lambda path: path.stat().st_mtime)
    if not files:
        raise SystemExit(f"No {split}/{config} evaluation artifact found. Run make eval CONFIG={config} first.")
    return files[-1]


def load(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    return data


def paired_changes(baseline, candidate):
    base = {(row["case_id"], row["repeat"]): row for row in baseline["results"]}
    cand = {(row["case_id"], row["repeat"]): row for row in candidate["results"]}
    rows = []
    for key in sorted(set(base) | set(cand)):
        b, c = base.get(key), cand.get(key)
        rows.append({
            "case_id": key[0], "repeat": key[1],
            "baseline_success": b.get("scenario_success_heuristic") if b else None,
            "candidate_success": c.get("scenario_success_heuristic") if c else None,
            "baseline_source_hits": not bool(b["checks"]["expected_sources_retrieved_at_k"]["missing"]) if b and b["checks"]["expected_sources_retrieved_at_k"]["count"] else None,
            "candidate_source_hits": not bool(c["checks"]["expected_sources_retrieved_at_k"]["missing"]) if c and c["checks"]["expected_sources_retrieved_at_k"]["count"] else None,
        })
    return rows


def repeat_summary(evaluation):
    repeats = {}
    for result in evaluation["results"]:
        entry = repeats.setdefault(result["repeat"], {"passed": 0, "total": 0})
        entry["passed"] += result["scenario_success_heuristic"]
        entry["total"] += 1
    return repeats


def question_hits(summary):
    recall = summary["required_source_recall_at_5"]
    return recall.get("any_source_retrieved_message_attempts", recall["all_sources_retrieved_message_attempts"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=("dev", "eval", "custom"), default="eval")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--candidate", type=Path)
    args = parser.parse_args()
    base_path = args.baseline or latest(args.split, "baseline")
    candidate_path = args.candidate or latest(args.split, "candidate")
    baseline, candidate = load(base_path), load(candidate_path)
    if baseline["split"] != candidate["split"] or baseline["split"] != args.split:
        raise SystemExit("Baseline and candidate artifacts must use the same requested split.")
    if baseline.get("config", {}).get("name") != "baseline" or candidate.get("config", {}).get("name") != "candidate":
        raise SystemExit("The selected artifacts do not match their baseline/candidate roles.")
    baseline_keys = {(row["case_id"], row["repeat"]) for row in baseline["results"]}
    candidate_keys = {(row["case_id"], row["repeat"]) for row in candidate["results"]}
    if baseline_keys != candidate_keys:
        raise SystemExit("Baseline and candidate artifacts must cover the same cases and repeats.")
    bsum, csum = baseline["summary"], candidate["summary"]
    source_delta = question_hits(csum) - question_hits(bsum)
    scenario_delta = csum["scenario_success_heuristic"]["passed"] - bsum["scenario_success_heuristic"]["passed"]
    access_clean = csum["access_violations"] == 0 and bsum["access_violations"] == 0
    ticket_clean = csum["ticket_safety_failures"] == 0 and bsum["ticket_safety_failures"] == 0
    faults_clean = csum["fault_injection_failures"] == 0 and bsum["fault_injection_failures"] == 0
    met = source_delta >= 1 and scenario_delta >= 0 and access_clean and ticket_clean and faults_clean
    output = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "split": args.split,
        "baseline_artifact": str(base_path),
        "candidate_artifact": str(candidate_path),
        "hypothesis": candidate["config"].get("hypothesis"),
        "acceptance_criteria": candidate["config"].get("acceptance_criteria"),
        "baseline_summary": bsum,
        "candidate_summary": csum,
        "delta": {
            "questions_with_source_at_5": source_delta,
            "scenario_success_heuristic_count": scenario_delta,
            "access_violations": csum["access_violations"] - bsum["access_violations"],
            "ticket_safety_failures": csum["ticket_safety_failures"] - bsum["ticket_safety_failures"],
            "fault_injection_failures": csum["fault_injection_failures"] - bsum["fault_injection_failures"],
        },
        "candidate_acceptance_criteria_met_heuristically": met,
        "paired_case_results": paired_changes(baseline, candidate),
        "repeats": {"baseline": repeat_summary(baseline), "candidate": repeat_summary(candidate)},
        "release_decision": "manual review required; heuristic comparison alone is not a release decision",
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = RESULTS / f"comparison-{args.split}-{stamp}.json"
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"saved": str(path.relative_to(ROOT)), "delta": output["delta"],
                      "candidate_acceptance_criteria_met_heuristically": met}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
