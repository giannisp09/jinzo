"""Engagement-scope checking.

The :class:`Scope` carries the legal/ethical boundary of one
engagement: a set of allowed CIDRs and a set of allowed host globs.
The harness enforces it at the tool boundary — the ``bash`` tool's
:meth:`BashTool.run` calls :meth:`Scope.assert_argv_in_scope` before
dispatching to the sandbox. A target outside the scope raises
:class:`~jinzo.sandbox.base.ScopeViolation` (the same exception path
the sandbox uses for path-traversal inside it; one error type for
"the call was refused for a scope reason" keeps audit shape uniform).

Hostname extraction from ``argv`` is heuristic — the model is meant
to be cooperative; this is the *audit* surface, not adversarial
isolation. Adversarial isolation lives in the egress-proxy + iptables
rules at Layer A. This module catches obvious "wrong target" bugs
fast, with structured audit trails when the agent tries to step
outside scope (roadmap.md risk #7).

Scope is *not* the only barrier to out-of-scope action. The Layer-A
sandbox attaches to ``jinzo-egress`` only when the policy says so;
the proxy enforces the host allowlist; iptables enforces deny-all.
This module is the first gate, not the only one.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jinzo.sandbox.base import ScopeViolation

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from jinzo.config.settings import EngagementSettings

# Hostname pattern (RFC 1123-ish). Allows IDN-ish strict ASCII;
# punycode is matched as ``xn--…``. We deliberately accept a leading
# digit (``8.8.8.8`` is a "hostname" in argv too — we disambiguate
# IP vs hostname downstream).
_HOSTNAME = re.compile(
    r"(?<![A-Za-z0-9\-_.])"  # left boundary: not in the middle of a token
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,63}"
    r"(?![A-Za-z0-9\-_])"
)
_IPV4_OR_CIDR = re.compile(
    r"(?<![0-9.])"
    r"(?:\d{1,3}\.){3}\d{1,3}"
    r"(?:/\d{1,2})?"
    r"(?![0-9.])"
)
# URL → hostname extractor (we only care about authority).
_URL_HOST = re.compile(r"^https?://([A-Za-z0-9.\-]+)(?::\d+)?(?:/|$)")


@dataclass(frozen=True, slots=True)
class Scope:
    """Authorised CIDRs + host globs for one engagement.

    Construct via :meth:`from_engagement` to wire from
    ``[engagement]`` settings; tests can build directly via
    ``Scope(cidrs=…, hosts=…)``.

    Empty scope is *not* a permissive default — it raises at
    construction. The operator must opt into either real entries or
    the explicit single-element ``hosts=("*",)`` development mode
    (which is logged as a warning by the harness wiring layer, not
    by this class).
    """

    cidrs: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
    hosts: tuple[str, ...]
    """Host globs in :mod:`fnmatch` syntax: ``"*.scope.example.com"``,
    ``"target.local"``, or ``"*"`` for development-only permit-all."""

    def __post_init__(self) -> None:
        if not self.cidrs and not self.hosts:
            raise ValueError(
                "Scope is empty; configure [engagement].scope_cidrs or "
                "scope_hosts in jinzo.toml, or pass hosts=('*',) for "
                "explicit development-mode permit-all"
            )

    @classmethod
    def from_engagement(cls, engagement: EngagementSettings) -> Scope:
        """Build from the layered ``[engagement]`` settings."""
        nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for raw in engagement.scope_cidrs:
            nets.append(ipaddress.ip_network(raw, strict=False))
        return cls(cidrs=tuple(nets), hosts=tuple(engagement.scope_hosts))

    @classmethod
    def parse(
        cls,
        *,
        cidrs: Sequence[str] = (),
        hosts: Sequence[str] = (),
    ) -> Scope:
        """Parse string CIDRs into network objects; pass through hosts."""
        nets = [ipaddress.ip_network(c, strict=False) for c in cidrs]
        return cls(cidrs=tuple(nets), hosts=tuple(hosts))

    # ── Predicates ───────────────────────────────────────────────

    def permits(self, target: str) -> bool:
        """``True`` if ``target`` is permitted by this scope.

        ``target`` may be a hostname, an IPv4/IPv6 literal, or a
        CIDR. URLs should be passed via :meth:`extract_targets` first;
        a token like ``https://x.example/y`` is *not* recognised here.
        """
        target = target.strip()
        if not target:
            return False

        # Permit-all wildcard.
        if "*" in self.hosts:
            return True

        # IP / CIDR membership. An IP literal not matched by any CIDR
        # is out of scope — we do not fall through to host-glob
        # matching for IPs.
        ip_or_net = _try_parse_ip_or_net(target)
        if ip_or_net is not None:
            return any(_ip_or_net_subset(ip_or_net, net) for net in self.cidrs)

        # Hostname glob match.
        return any(fnmatch.fnmatchcase(target, h) for h in self.hosts)

    # ── argv inspection ──────────────────────────────────────────

    @staticmethod
    def extract_targets(argv: Iterable[str]) -> list[str]:
        """Pull plausible network targets out of an argv.

        Heuristics:

        * URLs (``http://…`` / ``https://…``) → host part only.
        * Tokens that contain a dot and match a hostname pattern.
        * Tokens that match an IPv4 or IPv4/CIDR pattern.

        Tokens that look like *flag values* (``-p``, ``--rate``,
        ``-T4``) are skipped by virtue of not matching the patterns.
        Order is preserved; duplicates are deduplicated.
        """
        seen: set[str] = set()
        out: list[str] = []
        for tok in argv:
            for cand in _candidates_in_token(tok):
                if cand not in seen:
                    seen.add(cand)
                    out.append(cand)
        return out

    def assert_argv_in_scope(self, argv: Sequence[str]) -> None:
        """Raise :class:`ScopeViolation` if any target in ``argv`` is
        outside this scope. No-op if no targets are detected — a
        ``ls /tmp`` call has no network targets and is permitted by
        any scope (the sandbox itself is the gate for non-network
        actions).
        """
        targets = self.extract_targets(argv)
        for tgt in targets:
            if not self.permits(tgt):
                raise ScopeViolation(
                    f"target {tgt!r} is outside engagement scope "
                    f"(cidrs={[str(c) for c in self.cidrs]}, "
                    f"hosts={list(self.hosts)})"
                )


# ─── Internal helpers ──────────────────────────────────────────────


_IPNet = ipaddress.IPv4Network | ipaddress.IPv6Network
_IPAddr = ipaddress.IPv4Address | ipaddress.IPv6Address
_IPNetOrAddr = _IPNet | _IPAddr


def _try_parse_ip_or_net(s: str) -> _IPNetOrAddr | None:
    """Parse ``s`` as either an IP address or a CIDR network."""
    try:
        return ipaddress.ip_address(s)
    except ValueError:
        pass
    try:
        return ipaddress.ip_network(s, strict=False)
    except ValueError:
        return None


def _ip_or_net_subset(obj: _IPNetOrAddr, container: _IPNet) -> bool:
    """Is ``obj`` (an IP or a network) entirely within ``container``?

    ``subnet_of`` and ``in`` both refuse cross-family compares, so we
    gate the check by family up front and dispatch on the narrowed
    pair. The early ``return False`` covers IPv6 obj vs IPv4
    container and vice versa.
    """
    if isinstance(obj, (ipaddress.IPv4Address, ipaddress.IPv4Network)):
        if not isinstance(container, ipaddress.IPv4Network):
            return False
    elif not isinstance(container, ipaddress.IPv6Network):
        return False
    if isinstance(obj, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return obj in container
    return obj.subnet_of(container)  # type: ignore[arg-type]


def _candidates_in_token(tok: str) -> list[str]:
    """Return every plausible network-target substring inside ``tok``."""
    found: list[str] = []
    # 1. URL hosts.
    url_match = _URL_HOST.match(tok)
    if url_match:
        found.append(url_match.group(1))
        return found
    # 2. Hostnames + IPs anywhere in the token. We scan both regexes
    # because flags like ``-otarget=10.0.0.1`` should still surface
    # the IP.
    for m in _IPV4_OR_CIDR.finditer(tok):
        found.append(m.group(0))
    for m in _HOSTNAME.finditer(tok):
        # Exclude tokens that are purely a TLD-shaped suffix of an IP
        # match we already collected.
        candidate = m.group(0)
        if not any(candidate in ip for ip in found):
            found.append(candidate)
    return found


__all__ = ["Scope"]
