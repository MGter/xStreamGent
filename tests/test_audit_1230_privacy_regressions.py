"""Synthetic full-text redaction regressions found by the 1230 audit.

All hostnames, fingerprints and key material below are freshly fabricated
fixtures. They are not excerpts, transformations or hashes of the uploaded log.
Strict xfails document verified gaps; XPASS must force updating the expectations.
"""

from __future__ import annotations

import base64
import hashlib
import struct

import pytest

from xsgent.app.audit.redact import (
    KeywordRule,
    RedactionSession,
    RedactReport,
    RedactRulesConfig,
    redact_text,
)


def _strict(text: str, *, keywords: list[KeywordRule] | None = None) -> tuple[str, RedactReport]:
    report = RedactReport(profile="strict")
    session = RedactionSession(
        profile="strict",
        config=RedactRulesConfig(keywords=keywords or []),
    )
    result = redact_text(text, profile="strict", report=report, session=session)
    return result, report


def _fixture_ssh_fingerprint(seed: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(seed).digest()).decode().rstrip("=")


def _fixture_ssh_public_key() -> str:
    # OpenSSH wire framing, but the 32-byte data are a synthetic hash, not
    # an actual key from a deployment or account.
    alg = b"ssh-ed25519"
    data = hashlib.sha256(b"synthetic public SSH identity fixture").digest()
    blob = struct.pack(">I", len(alg)) + alg + struct.pack(">I", len(data)) + data
    return base64.b64encode(blob).decode()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Strict export masks custom prefix but leaves private FQDN suffix",
)
def test_strict_redaction_masks_full_fqdn_after_keyword_match() -> None:
    hostname = "CanaryRelay.private-zone.example.net"
    text = "HostName " + hostname
    cleaned, _ = _strict(
        text,
        keywords=[KeywordRule(id="synthetic-host-prefix", term="CanaryRelay")],
    )

    # A partial alias must not expose the rest of a host identifier.
    assert "CanaryRelay" not in cleaned
    assert "private-zone.example.net" not in cleaned


@pytest.mark.parametrize(
    ("line", "seed"),
    [
        ("Server host key: ssh-rsa ", b"synthetic RSA host identity fixture"),
        (
            "Offering public key: /home/fixture/.ssh/id_ed25519 ED25519 ",
            b"synthetic ED25519 client identity fixture",
        ),
    ],
    ids=["host-rsa", "user-ed25519"],
)
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Strict export leaves stable SSH public/host-key fingerprints in debug text",
)
def test_strict_redaction_masks_ssh_key_fingerprint(line: str, seed: bytes) -> None:
    fingerprint = _fixture_ssh_fingerprint(seed)
    cleaned, _ = _strict("debug1: " + line + fingerprint)

    # Public-key fingerprints are not bearer credentials, but allow reliable
    # cross-log identity correlation even after user/host aliases are applied.
    assert fingerprint not in cleaned


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Strict export leaves complete OpenSSH public-key blob",
)
def test_strict_redaction_masks_complete_ssh_public_key_blob() -> None:
    blob = _fixture_ssh_public_key()
    cleaned, _ = _strict("ssh-ed25519 " + blob + " ephemeral-fixture@fixture.invalid")

    # Retaining only algorithm and/or an export-local alias is acceptable.
    assert blob not in cleaned


def test_control_strict_redaction_already_masks_pem_private_key_and_api_key() -> None:
    fake_body = "U1lOVEhFVElDX1BSSVZBVEVfS0VZX0ZJWFRVUkVfTk9UX1JFQUw="
    fake_token = "sk-SYNTHETIC_FIXTURE_ONLY_0123456789abcdef"
    text = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        + fake_body
        + "\n-----END OPENSSH PRIVATE KEY-----\n"
        + fake_token
    )
    cleaned, report = _strict(text)

    assert fake_body not in cleaned
    assert fake_token not in cleaned
    assert report.hits >= 2
    assert "<REDACTED:" in cleaned


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Synthetic-only coverage candidate: compressed IPv6 remains unmasked",
)
def test_strict_redaction_masks_non_documentation_compressed_ipv6() -> None:
    # Made-up, syntax-valid address outside the explicitly preserved RFC3849
    # documentation range. This pattern gap was demonstrated synthetically,
    # not as a confirmed residual in the uploaded ZIP.
    address = "2001:db9:1234::5"
    cleaned, _ = _strict("remote IPv6=" + address)
    assert address not in cleaned


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Synthetic-only coverage candidate: MAC address remains unmasked",
)
def test_strict_redaction_masks_locally_administered_mac() -> None:
    # A fabricated locally administered MAC, not observed in the ZIP.
    address = "02:11:22:33:44:55"
    cleaned, _ = _strict("interface link/ether " + address)
    assert address not in cleaned
