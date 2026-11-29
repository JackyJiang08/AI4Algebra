"""The external pilot fixes both its denominator and its per-task proposal allowance."""

import random
from pathlib import Path
from unittest.mock import Mock

from ai4algebra.candidates import OpenAIProposer, ProposalRequest
from ai4algebra.candidates._proposal import ProposalResult
from ai4algebra.config import Limits
from ai4algebra.fatem_pilot import FirstProposal, catalog


def test_sample_matches_the_declared_draw_and_is_separate_from_training() -> None:
    root = Path(__file__).resolve().parents[2]
    problems, policies = catalog(root)
    assert problems[0].split == "train"
    expected = sorted(random.Random(42).sample(range(1, 151), 5))
    assert [p.task_id for p in problems[1:]] == [f"fatem-{i}" for i in expected]
    assert all(p.split == "test" for p in problems[1:])
    assert len({p.policy_digest for p in policies}) == 1
    for p, rule in zip(problems, policies, strict=True):
        rule.validate_for(p, ())
        assert not set(rule.forbidden_declarations) & set(rule.allowed_declarations)


def test_provider_failure_consumes_the_single_opportunity() -> None:
    mock = Mock(spec=OpenAIProposer)
    mock.propose.return_value = ProposalResult("unavailable")
    proposer = FirstProposal(mock)
    request = ProposalRequest(statement="True", goals=(), premises=())
    assert proposer.propose(request, Limits()).status == "unavailable"
    assert proposer.propose(request, Limits()).status == "not_requested"
    mock.propose.assert_called_once()
