"""DFY-89: a `finding` issue edited in the browser has CRLF line ends."""

from __future__ import annotations

import dataclasses
import json

from findings import sources

LF_BODY = (
    "### Kind\n\nopportunity\n\n"
    "### Scope\n\ndarkfactory\n\n"
    "### Repository\n\nDarkFactory-polygon/steward\n\n"
    "### What was observed\n\nthe steward skips a wave\nafter a restart\n\n"
    "### References\n\nhttps://example.invalid/log"
)


def _issue(body: str) -> dict:
    return {
        "number": 41,
        "title": "[finding] steward skips a wave",
        "labels": [{"name": "finding"}],
        "body": body,
        "created_at": "2026-12-20T11:00:00Z",
        "html_url": "https://github.com/o/dev-tools/issues/41",
    }


def _observe(body: str) -> sources.Observation:
    def api(args: list[str]) -> str:
        return json.dumps([_issue(body)])

    (obs,) = sources.finding_issues("o/dev-tools", api)
    return obs


def _crlf(body: str) -> str:
    return body.replace("\n", "\r\n")


def _has_cr(obs: sources.Observation) -> bool:
    return any("\r" in str(v) for v in dataclasses.astuple(obs))


def test_crlf_body_gives_the_same_observation_as_lf() -> None:
    lf, crlf = _observe(LF_BODY), _observe(_crlf(LF_BODY))
    assert crlf == lf
    assert crlf.fingerprint == lf.fingerprint
    assert not _has_cr(crlf)


def test_crlf_body_fields_come_from_the_form() -> None:
    obs = _observe(_crlf(LF_BODY))
    assert obs.component == "steward"
    assert obs.kind == "opportunity"
    assert obs.scope == "darkfactory"
    assert obs.symptom == "the steward skips a wave\nafter a restart"
    assert not _has_cr(obs)


def test_crlf_body_scope_comes_from_the_form() -> None:
    # `product` differs from the `darkfactory` fallback, and there is no
    # `scope:product` label, so only the form can give this scope.
    body = (
        "### Kind\n\nproblem\n\n"
        "### Scope\n\nproduct\n\n"
        "### Repository\n\nDarkFactory-polygon/Shop-Front\n\n"
        "### What was observed\n\nthe cart is empty after login"
    )
    lf, crlf = _observe(body), _observe(_crlf(body))
    assert crlf == lf
    assert crlf.scope == "product"
    assert crlf.product == "shop-front"
    assert crlf.component == "product"
    assert crlf.stage == "runtime"
    assert crlf.symptom == "the cart is empty after login"
    assert not _has_cr(crlf)


def test_crlf_body_with_no_response_leaves_the_field_absent() -> None:
    body = (
        "### Kind\n\n_No response_\n\n"
        "### Scope\n\n_No response_\n\n"
        "### Repository\n\n_No response_\n\n"
        "### What was observed\n\n_No response_\n\n"
        "### References\n\n_No response_"
    )
    lf, crlf = _observe(body), _observe(_crlf(body))
    assert crlf == lf
    assert (crlf.kind, crlf.scope, crlf.component) == (
        "problem",
        "darkfactory",
        "devtools",
    )
    assert crlf.symptom == "[finding] steward skips a wave"  # the title, no form text
    assert not _has_cr(crlf)
