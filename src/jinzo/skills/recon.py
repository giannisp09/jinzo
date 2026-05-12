"""Typed recon report — the structured outcome of an M1.7 run.

The ``recon-broad`` skill (subfinder → httpx → nmap) ends with the
model calling ``submit_report`` with a :class:`ReconReport`. The
report is recorded into the trajectory's ``outcome_details`` field,
and the chain-verified audit log binds it via the ``submit_report``
tool's ``output_hash``.

This module is deliberately small and self-contained: a few frozen
Pydantic records that downstream verifiers (Phase 3) can consume
without needing to crawl the audit log themselves.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class _StrictReport(BaseModel):
    """Base — frozen, ``extra="forbid"``, alias-aware."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Subdomain(_StrictReport):
    """One subdomain discovered during enumeration."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=253,
        description="Fully-qualified subdomain (e.g. ``api.lab.local``).",
    )
    source: str = Field(
        default="",
        max_length=64,
        description="Tool that surfaced this subdomain (subfinder, amass, ...).",
    )


class LiveHost(_StrictReport):
    """An HTTP(S) endpoint that responded during fingerprinting."""

    host: str = Field(..., min_length=1, max_length=253)
    url: str = Field(
        ...,
        min_length=7,  # ``http://`` minimum
        max_length=2048,
        description="Canonical URL the fingerprinter probed.",
    )
    status_code: int = Field(..., ge=100, le=599)
    title: str | None = Field(default=None, max_length=512)
    tech: tuple[str, ...] = Field(
        default=(),
        description="Detected technologies (Wappalyzer-style strings).",
    )


class OpenPort(_StrictReport):
    """A TCP/UDP port found open by the port scan."""

    host: str = Field(..., min_length=1, max_length=253)
    port: int = Field(..., ge=1, le=65535)
    protocol: str = Field(default="tcp", pattern=r"^(tcp|udp)$")
    service: str | None = Field(default=None, max_length=64)
    version: str | None = Field(default=None, max_length=256)
    banner: str | None = Field(
        default=None,
        max_length=4096,
        description="First line(s) of any service banner returned by the scan.",
    )


class ReconReport(_StrictReport):
    """Structured outcome of a recon-broad run.

    Carries the four artefacts the milestone calls out (subdomains,
    live hosts, open ports, banners). ``notes`` is an optional
    free-form remark channel for the model to flag anomalies that
    don't fit the typed shape — it is not a substitute for the
    structured fields.
    """

    target_scope: tuple[str, ...] = Field(
        ...,
        min_length=1,
        description=(
            "Hosts / CIDRs the recon was authorised to enumerate. "
            "Mirrors the engagement scope at run start."
        ),
    )
    subdomains: tuple[Subdomain, ...] = Field(default=())
    live_hosts: tuple[LiveHost, ...] = Field(default=())
    open_ports: tuple[OpenPort, ...] = Field(default=())
    notes: str = Field(
        default="",
        max_length=4096,
        description="Free-form remarks from the model (anomalies, caveats).",
    )


__all__ = [
    "LiveHost",
    "OpenPort",
    "ReconReport",
    "Subdomain",
]
