"""Independent synthetic strict-share canaries, never derived from user logs.

A known_gap is a strict xfail: remove it when implementing the relevant fix.
XPASS is intentionally a failure so a repaired case cannot silently stay xfailed.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from xsgent.app.audit.redact import RedactionSession, RedactReport, RedactRulesConfig, redact_text

_CORPUS = json.loads(
    (Path(__file__).parent / "fixtures/privacy/strict-sharing-canaries.json").read_text(
        encoding="utf-8"
    )
)


def _parameters():
    for case in _CORPUS["cases"]:
        marks = []
        if case.get("known_gap"):
            marks.append(
                pytest.mark.xfail(
                    reason=case["known_gap"] + ": strict sharing boundary pending",
                    strict=True,
                    raises=AssertionError,
                )
            )
        yield pytest.param(case, id=case["id"], marks=marks)


@pytest.mark.parametrize("case", list(_parameters()))
def test_strict_sharing_canary(case):
    report = RedactReport(profile="strict")
    session = RedactionSession(
        profile="strict",
        config=RedactRulesConfig(),
        adhoc_keywords=case.get("keywords", ()),
        project_titles=case.get("project_titles", ()),
        workspaces=case.get("workspaces", ()),
        home="/home/fixture-control",
    )
    cleaned = redact_text(case["text"], profile="strict", report=report, session=session)
    assert all(value not in cleaned for value in case["hide"]), "synthetic canary remained"
    assert all(value in cleaned for value in case["preserve"]), "non-sensitive evidence changed"
    if case["irreversible"]:
        assert "<REDACTED:" in cleaned, "credential must be irreversibly masked"


def test_corpus_has_unique_nonempty_canaries():
    rows = _CORPUS["cases"]
    assert len(rows) == len({case["id"] for case in rows})
    assert all(case["text"] and all(case["hide"]) and all(case["preserve"]) for case in rows)
    assert all(case["hide"] or case["preserve"] for case in rows)
