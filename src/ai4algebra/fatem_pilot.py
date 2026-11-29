"""Evaluate the fixed five-problem FATE-M pilot with the full proof-search pipeline."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

from ai4algebra.candidates import (
    BudgetLedger,
    CandidateGenerator,
    OpenAIProposer,
    PremiseIndex,
)
from ai4algebra.candidates._proposal import ProposalRequest, ProposalResult
from ai4algebra.config import Limits, RunConfig, load_config
from ai4algebra.contracts import Problem, SourceRef, digest_json
from ai4algebra.lean_bridge import LeanBridge
from ai4algebra.lean_bridge.protocol import ProjectRuntimeEnvironment, ProjectWorker
from ai4algebra.learning import CandidateDDQN, DDQNConfig
from ai4algebra.memory import ReturnMemory
from ai4algebra.representation import FeatureEncoder
from ai4algebra.search import DeterministicPolicy, SearchReport, solve
from ai4algebra.selected_benchmark import _runtime_files, _sha256, _statement
from ai4algebra.selected_full import (
    LIMITS,
    OPTIONS,
    PREMISES,
    TracedPolicy,
    extract_index,
    fit_bootstrap_policy,
    problems_and_policies,
)
from ai4algebra.training._artifacts import RunDirectory
from ai4algebra.verification import EligibilityPolicy, Verifier

TARGET_LIMITS = Limits(
    max_depth=3,
    max_nodes=3,
    max_steps=12,
    max_candidates=8,
    step_timeout_seconds=150,
    task_timeout_seconds=540,
    max_input_tokens=4096,
    max_output_tokens=1536,
)
TARGET_OPTIONS = OPTIONS.model_copy(update={"probes_per_node": 4})
MANIFEST = "configs/fatem-pilot.json"


class FirstProposal:
    """Allow one provider opportunity per problem, including a failed request."""

    def __init__(self, provider: OpenAIProposer) -> None:
        self.provider = provider
        self.used = False

    def propose(
        self,
        request: ProposalRequest,
        limits: Limits,
        *,
        timeout_seconds: float | None = None,
        cancelled: Event | None = None,
    ) -> ProposalResult:
        if self.used:
            return ProposalResult("not_requested")
        self.used = True
        return self.provider.propose(
            request, limits, timeout_seconds=timeout_seconds, cancelled=cancelled
        )


def catalog(root: Path) -> tuple[tuple[Problem, ...], tuple[EligibilityPolicy, ...]]:
    raw = (root / MANIFEST).read_bytes()
    manifest = json.loads(raw)
    (warmup, _), (warm_policy, _) = problems_and_policies(root)
    problems = [warmup]
    policies = [
        warm_policy.model_dump(
            exclude={"policy_digest", "eligibility_digest", "bundle_digest"}
        )
    ]
    for case in manifest["cases"]:
        name = f"fatem-{case['id']}"
        # Confirm the parsed binders and goal reproduce the complete upstream theorem header.
        raw_header = case["original"].split("-/")[-1].strip()
        generated = f"theorem {case['name']} {' '.join(case['binders'])} : {case['conclusion']} := by sorry"
        if re.sub(r"\s+", "", raw_header) != re.sub(r"\s+", "", generated):
            raise ValueError("FATE-M declaration differs from the pinned source")
        problem = Problem(
            task_id=name,
            source=SourceRef(
                kind="external-benchmark",
                source_id=name,
                revision=manifest["revision"],
                location=MANIFEST,
                content_digest=_sha256(raw),
                attribution="FrenzyMath, FATE-M",
                license_ref="MIT, Copyright 2025 FrenzyMath",
            ),
            informal_statement=case["informal"],
            family_id="fatem",
            split="test",
            imports=("Mathlib",),
            lean_name=f"AI4Algebra.FATE.p{case['id']}",
            binders=tuple(case["binders"]),
            lean_statement=case["conclusion"],
            mapping_evidence_id=name,
        )
        problems.append(problem)
        policy = EligibilityPolicy(
            task_id=name,
            statement_digest=problem.statement_digest,
            allowed_imports=problem.imports,
            allowed_declarations=PREMISES,
            forbidden_declarations=(case["name"],),
            forbidden_imports=("AI4Algebra.Benchmarks.Gold", "FATEM"),
        )
        policies.append(
            policy.model_dump(
                exclude={"policy_digest", "eligibility_digest", "bundle_digest"}
            )
        )
    bundle = digest_json(
        [EligibilityPolicy.model_validate(p).eligibility_digest for p in policies]
    )
    return tuple(problems), tuple(
        EligibilityPolicy.model_validate(p | {"bundle_digest": bundle})
        for p in policies
    )


def run(root: Path, run_id: str, *, offline: bool, budget_run: str | None) -> None:
    if not re.fullmatch(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*", run_id):
        raise ValueError("invalid run ID")
    if budget_run and (
        offline or not re.fullmatch(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*", budget_run)
    ):
        raise ValueError("invalid existing ledger ID")
    output = root / "runs" / run_id
    output.mkdir(exist_ok=False)
    directory = RunDirectory(output)
    config = RunConfig() if offline else load_config(environ={})
    if not offline and not config.paid_enabled:
        raise ValueError("API-assisted condition requires configured provider")
    config = config.model_copy(update={"limits": TARGET_LIMITS})
    logical_run = budget_run or run_id
    ledger = (
        None
        if offline
        else BudgetLedger(
            root / "runs" / logical_run / "provider-budget.sqlite",
            logical_run,
            config.api_budget_usd,
            create=budget_run is None,
        )
    )
    provider = OpenAIProposer(config, ledger) if ledger else None
    tasks, policies = catalog(root)
    by_id = {p.task_id: p for p in tasks}
    encoder = FeatureEncoder()
    learner = CandidateDDQN(
        encoder, policies[0].policy_digest, DDQNConfig(seed=7, huber_delta=1.0)
    )
    memory = ReturnMemory(
        128,
        gamma=learner.config.gamma,
        feature_version=encoder.encoder_digest,
        state_size=encoder.state_size,
        policy_digest=learner.policy_digest,
        task_sources=by_id,
        run_id=run_id,
    )
    runtime = ProjectRuntimeEnvironment(root)
    plan = dict(
        run_id=run_id,
        utc=datetime.now(timezone.utc).isoformat(),
        sample=[p.task_id for p in tasks[1:]],
        config=config.model_dump(mode="json"),
        options=TARGET_OPTIONS.model_dump(mode="json"),
        logical_budget_run=logical_run,
        provider_opportunities_per_problem=1,
        runtime_files=_runtime_files(root),
        problems=[p.model_dump(mode="json") for p in tasks],
        policies=[p.model_dump(mode="json") for p in policies],
    )
    directory.put("run.json", json.dumps(plan, indent=2))
    report_dir = RunDirectory(root / "records" / "reports" / run_id)
    report_dir.put("run.json", directory.path("run.json").read_text(encoding="utf-8"))
    outcomes: list[dict[str, object]] = []
    summary: dict[str, object] = {
        "status": "started",
        "outcomes": outcomes,
        "sample_size": len(tasks) - 1,
    }

    def persist() -> None:
        api = ledger.summary() if ledger else None
        summary["api"] = {
            "settled_usd": str(api.spent_usd) if api else "0",
            "outstanding_usd": str(api.outstanding_usd) if api else "0",
            "reserved_requests": api.requests if api else 0,
        }
        data = json.dumps(summary, indent=2)
        directory.put("summary.json", data)
        report_dir.put("summary.json", data)

    def search(
        problem: Problem,
        eligibility: EligibilityPolicy,
        index: PremiseIndex,
        policy: DeterministicPolicy | TracedPolicy,
        *,
        training: bool,
    ) -> SearchReport:
        bridge = LeanBridge(
            root, worker=ProjectWorker(root, "observer", runtime=runtime)
        )
        limits = LIMITS if training else TARGET_LIMITS
        generator = CandidateGenerator(
            problem,
            eligibility,
            bridge,
            premise_index=index,
            proposer=FirstProposal(provider) if provider and not training else None,
            computational=True,
        )
        return solve(
            problem,
            eligibility,
            bridge,
            generator,
            Verifier(
                root,
                timeout_seconds=limits.step_timeout_seconds,
                transport=ProjectWorker(root, "verifier", runtime=runtime),
            ),
            limits,
            mode="rollout" if training else "best_first",
            options=OPTIONS.model_copy(update={"stop_on_closure": True})
            if training
            else TARGET_OPTIONS,
            policy=policy,
            encoder=encoder,
            episode_id=f"{run_id}-{problem.task_id}",
        )

    def attempt(
        problem: Problem,
        eligibility: EligibilityPolicy,
        index: PremiseIndex,
        policy: DeterministicPolicy | TracedPolicy,
        *,
        training: bool,
    ) -> SearchReport | None:
        print(f"Searching {problem.task_id}", flush=True)
        report = None
        error = ""
        try:
            report = search(problem, eligibility, index, policy, training=training)
        except (RuntimeError, ValueError, OSError) as exc:
            error = (
                f"{type(exc).__name__}: {exc}" if not provider else type(exc).__name__
            )
        status = report.status if report else "infrastructure_error"
        reason = report.reason if report else error
        archive = RunDirectory(
            root
            / "records"
            / ("succeeded" if status == "verified" else "failed")
            / run_id
            / problem.task_id
            / "attempt-001"
        )
        archive.put("problem.json", problem)
        archive.put("eligibility.json", eligibility)
        archive.put(
            "problem.md",
            f"{problem.informal_statement}\n\nSource: {problem.source.attribution}, {problem.source.source_id}, {problem.source.revision}.\n",
        )
        archive.put("statement.lean", _statement(problem))
        evidence = "No Lean proof was generated."
        if report:
            archive.archive_search("evidence", report)
            if report.certificate is not None:
                evidence = "Generated proof in evidence/proof.lean."
            directory.archive_search(
                "bootstrap" if training else problem.task_id, report
            )
        archive.put(
            "outcome.md",
            f"{datetime.now(timezone.utc).isoformat()} — {status}: {reason}. {evidence}\n\nReproduce: python -m ai4algebra.fatem_pilot --run-id NEW-RUN"
            + (" --offline" if offline else "")
            + "\n",
        )
        if isinstance(policy, TracedPolicy):
            archive.put("decisions.json", json.dumps(policy.events, indent=2))
            outcomes.append(
                {
                    "task_id": problem.task_id,
                    "status": status,
                    "reason": reason,
                    "q_decisions": len(policy.events),
                    "return_matches": sum(
                        bool(e["return_matches"]) for e in policy.events
                    ),
                    "provider_statuses": [g.provider_status for g in report.generations]
                    if report
                    else [],
                    "work": report.work.model_dump(mode="json") if report else None,
                }
            )
            policy.events.clear()
        persist()
        print(f"{problem.task_id}: {status}, {reason}", flush=True)
        return report

    try:
        warmup = tasks[0]
        print("Preparing bootstrap index", flush=True)
        warm_index = extract_index(root, RunDirectory(output / "warmup-index"), warmup)
        boot = attempt(
            warmup, policies[0], warm_index, DeterministicPolicy(), training=True
        )
        if not boot or boot.status != "verified":
            summary["status"] = "bootstrap_failed"
            return
        policy = fit_bootstrap_policy(
            boot, tasks, by_id, directory, learner, memory, encoder, summary
        )
        for name in ("checkpoint.json", "updates.json", "return-memory.json"):
            report_dir.put(name, directory.path(name).read_text(encoding="utf-8"))
        print("Preparing benchmark premise index", flush=True)
        index = extract_index(root, RunDirectory(output / "target-index"), tasks[1])
        for problem, eligibility in zip(tasks[1:], policies[1:], strict=True):
            attempt(problem, eligibility, index, policy, training=False)
        summary["status"] = "completed"
        summary["verified"] = sum(row["status"] == "verified" for row in outcomes)
    finally:
        persist()
        print(
            json.dumps({k: v for k, v in summary.items() if k != "outcomes"}),
            flush=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument(
        "--budget-run", help="reuse an existing paid ledger for retries"
    )
    args = parser.parse_args()
    run(Path.cwd(), args.run_id, offline=args.offline, budget_run=args.budget_run)


if __name__ == "__main__":
    main()
