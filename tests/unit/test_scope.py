"""Unit tests for :mod:`jinzo.core.scope`.

The scope check is the first gate against out-of-scope action; the
sandbox + egress proxy + iptables rules at Layer A are the second.
This module's tests focus on the first gate's correctness:

* CIDR membership for IP literals;
* host-glob matching for hostnames;
* URL → host extraction for ``http(s)://`` arguments;
* heuristic argv-token scanning surfaces real targets and skips
  flag-shaped tokens;
* refusal to construct an empty scope;
* the explicit permit-all wildcard.

Hypothesis fuzz on ``permits`` proves "for any string input, scope
returns a bool — never any other outcome".
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from jinzo.core.scope import Scope
from jinzo.sandbox.base import ScopeViolation

# ─── Construction ──────────────────────────────────────────────


def test_empty_scope_is_rejected() -> None:
    """An operator who configures neither cidrs nor hosts must hit
    a hard error rather than getting silently permissive."""
    with pytest.raises(ValueError, match="Scope is empty"):
        Scope(cidrs=(), hosts=())


def test_parse_constructs_from_strings() -> None:
    s = Scope.parse(
        cidrs=["10.0.0.0/8", "192.168.1.0/24"],
        hosts=["scope.example.com", "*.scope.example.com"],
    )
    assert len(s.cidrs) == 2
    assert s.hosts == ("scope.example.com", "*.scope.example.com")


# ─── permits() — IP / CIDR ─────────────────────────────────────


def test_permits_ip_in_cidr() -> None:
    s = Scope.parse(cidrs=["10.10.10.0/24"], hosts=[])
    assert s.permits("10.10.10.5") is True
    assert s.permits("10.10.11.5") is False


def test_permits_cidr_subset() -> None:
    s = Scope.parse(cidrs=["10.0.0.0/8"], hosts=[])
    assert s.permits("10.10.0.0/16") is True
    # Partial overlap (not a subset) is *not* permitted: it would
    # let a scan touch addresses outside the engagement.
    assert s.permits("10.0.0.0/4") is False


def test_permits_ip_does_not_match_host_glob() -> None:
    """Defence in depth — an IP literal must match a CIDR, never a
    hostname glob. Otherwise ``hosts=['*']`` would silently allow
    every IP the operator never explicitly cleared."""
    s = Scope.parse(cidrs=[], hosts=["*.scope.example.com"])
    assert s.permits("10.10.10.5") is False


# ─── permits() — hostnames ─────────────────────────────────────


def test_permits_exact_host() -> None:
    s = Scope.parse(cidrs=[], hosts=["scope.example.com"])
    assert s.permits("scope.example.com") is True
    assert s.permits("other.example.com") is False


def test_permits_glob() -> None:
    s = Scope.parse(cidrs=[], hosts=["*.scope.example.com"])
    assert s.permits("api.scope.example.com") is True
    assert s.permits("scope.example.com") is False  # bare apex not matched
    assert s.permits("api.scope.example.org") is False


def test_permit_all_wildcard() -> None:
    """``hosts=['*']`` is the explicit permit-all mode."""
    s = Scope(cidrs=(), hosts=("*",))
    assert s.permits("anything.example.com") is True
    assert s.permits("10.10.10.5") is True


def test_permits_empty_string_is_false() -> None:
    s = Scope.parse(cidrs=["10.0.0.0/8"], hosts=["*.example.com"])
    assert s.permits("") is False
    assert s.permits("   ") is False


# ─── extract_targets ───────────────────────────────────────────


def test_extract_targets_pulls_hostnames() -> None:
    targets = Scope.extract_targets(["nmap", "-sV", "scope.example.com"])
    assert "scope.example.com" in targets


def test_extract_targets_pulls_ips() -> None:
    targets = Scope.extract_targets(["nmap", "-Pn", "10.10.10.5"])
    assert "10.10.10.5" in targets


def test_extract_targets_pulls_cidrs() -> None:
    targets = Scope.extract_targets(["masscan", "10.10.10.0/24"])
    assert "10.10.10.0/24" in targets


def test_extract_targets_pulls_url_hosts() -> None:
    targets = Scope.extract_targets(
        ["curl", "-X", "POST", "https://api.scope.example.com/v1/x"]
    )
    assert "api.scope.example.com" in targets


def test_extract_targets_skips_flag_tokens() -> None:
    """``-T4``, ``--rate=1000``, ``-p1-1000`` are flags; nothing in
    them looks like a hostname or IP."""
    targets = Scope.extract_targets(["nmap", "-T4", "-p1-1000", "--rate", "1000"])
    assert targets == []


def test_extract_targets_deduplicates() -> None:
    targets = Scope.extract_targets(
        ["nmap", "scope.example.com", "scope.example.com"]
    )
    assert targets.count("scope.example.com") == 1


# ─── assert_argv_in_scope ──────────────────────────────────────


def test_assert_argv_in_scope_passes_when_target_in_scope() -> None:
    s = Scope.parse(cidrs=[], hosts=["*.scope.example.com"])
    s.assert_argv_in_scope(["nmap", "-sV", "api.scope.example.com"])  # no raise


def test_assert_argv_in_scope_passes_when_no_target_detected() -> None:
    """``ls /tmp`` has no network targets; scope is irrelevant."""
    s = Scope.parse(cidrs=[], hosts=["*.scope.example.com"])
    s.assert_argv_in_scope(["ls", "/tmp"])  # no raise


def test_assert_argv_in_scope_raises_for_out_of_scope_host() -> None:
    s = Scope.parse(cidrs=[], hosts=["scope.example.com"])
    with pytest.raises(ScopeViolation, match=r"evil\.example\.com"):
        s.assert_argv_in_scope(["curl", "https://evil.example.com/x"])


def test_assert_argv_in_scope_raises_for_out_of_scope_ip() -> None:
    s = Scope.parse(cidrs=["10.10.10.0/24"], hosts=[])
    with pytest.raises(ScopeViolation, match=r"8\.8\.8\.8"):
        s.assert_argv_in_scope(["nmap", "8.8.8.8"])


def test_assert_argv_in_scope_raises_on_first_violation() -> None:
    s = Scope.parse(cidrs=[], hosts=["scope.example.com"])
    with pytest.raises(ScopeViolation):
        s.assert_argv_in_scope(
            ["nmap", "scope.example.com", "evil.example.com"]
        )


# ─── Hypothesis fuzz ───────────────────────────────────────────


@given(target=st.text(min_size=0, max_size=300))
def test_permits_returns_bool_for_any_string(target: str) -> None:
    """``permits`` must never raise — the agent loop relies on it
    returning a clean predicate. Any input is just "not in scope"
    if it fails to parse."""
    s = Scope.parse(cidrs=["10.0.0.0/8"], hosts=["*.scope.example.com"])
    result = s.permits(target)
    assert isinstance(result, bool)


@given(
    argv=st.lists(
        st.text(min_size=0, max_size=80),
        min_size=0,
        max_size=10,
    )
)
def test_extract_targets_returns_list_for_any_argv(argv: list[str]) -> None:
    """``extract_targets`` must never raise; result is a list of
    str, possibly empty."""
    out = Scope.extract_targets(argv)
    assert isinstance(out, list)
    assert all(isinstance(t, str) for t in out)
