"""Schema tests for :mod:`jinzo.skills.recon` (M1.7)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from jinzo.skills.recon import LiveHost, OpenPort, ReconReport, Subdomain

# ─── Subdomain ────────────────────────────────────────────────────


def test_subdomain_roundtrip() -> None:
    sd = Subdomain(name="api.lab.local", source="subfinder")
    assert sd.name == "api.lab.local"
    assert sd.source == "subfinder"


def test_subdomain_rejects_blank_name() -> None:
    with pytest.raises(ValidationError):
        Subdomain(name="", source="subfinder")


def test_subdomain_rejects_extra_field() -> None:
    with pytest.raises(ValidationError, match="extra"):
        Subdomain(name="x.lab.local", source="x", confidence=0.9)  # type: ignore[call-arg]


def test_subdomain_is_frozen() -> None:
    sd = Subdomain(name="a.lab.local", source="s")
    with pytest.raises(ValidationError):
        sd.name = "b.lab.local"  # type: ignore[misc]


# ─── LiveHost ─────────────────────────────────────────────────────


def test_live_host_minimum() -> None:
    h = LiveHost(host="lab.local", url="http://lab.local/", status_code=200)
    assert h.title is None
    assert h.tech == ()


def test_live_host_status_code_range() -> None:
    with pytest.raises(ValidationError):
        LiveHost(host="x", url="http://x/", status_code=99)
    with pytest.raises(ValidationError):
        LiveHost(host="x", url="http://x/", status_code=600)


def test_live_host_tech_tuple() -> None:
    h = LiveHost(
        host="lab.local",
        url="http://lab.local/",
        status_code=200,
        tech=("Express", "Angular"),
    )
    assert h.tech == ("Express", "Angular")


# ─── OpenPort ─────────────────────────────────────────────────────


def test_open_port_defaults_tcp() -> None:
    p = OpenPort(host="lab.local", port=80)
    assert p.protocol == "tcp"


def test_open_port_protocol_constrained() -> None:
    with pytest.raises(ValidationError):
        OpenPort(host="lab.local", port=80, protocol="icmp")


def test_open_port_range() -> None:
    with pytest.raises(ValidationError):
        OpenPort(host="lab.local", port=0)
    with pytest.raises(ValidationError):
        OpenPort(host="lab.local", port=65536)


# ─── ReconReport ──────────────────────────────────────────────────


def test_recon_report_minimum() -> None:
    r = ReconReport(target_scope=("lab.local",))
    assert r.subdomains == ()
    assert r.live_hosts == ()
    assert r.open_ports == ()
    assert r.notes == ""


def test_recon_report_requires_target_scope() -> None:
    with pytest.raises(ValidationError):
        ReconReport(target_scope=())  # min_length=1


def test_recon_report_full_payload_roundtrips() -> None:
    payload: dict = {
        "target_scope": ["lab.local"],
        "subdomains": [
            {"name": "api.lab.local", "source": "subfinder"},
        ],
        "live_hosts": [
            {
                "host": "api.lab.local",
                "url": "http://api.lab.local/",
                "status_code": 200,
                "title": "API",
                "tech": ["Express"],
            }
        ],
        "open_ports": [
            {
                "host": "api.lab.local",
                "port": 80,
                "protocol": "tcp",
                "service": "http",
                "version": "Express",
                "banner": None,
            }
        ],
        "notes": "first run",
    }
    r = ReconReport.model_validate(payload)
    assert r.subdomains[0].name == "api.lab.local"
    assert r.live_hosts[0].tech == ("Express",)
    assert r.open_ports[0].port == 80
    # JSON round-trip is byte-stable enough that re-validation matches.
    again = ReconReport.model_validate_json(r.model_dump_json())
    assert again == r


def test_recon_report_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError, match="extra"):
        ReconReport(  # type: ignore[call-arg]
            target_scope=("lab.local",),
            attacker_advice="exploit it",
        )
