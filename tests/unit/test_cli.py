"""Unit tests for ``jinzo.cli`` — Typer command surface."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import litellm
import pytest
import typer
from typer.testing import CliRunner

from jinzo.cli import app

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run CLI commands from a clean CWD with no JINZO_* env leakage."""
    cwd = tmp_path / "project"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    for k in list(os.environ):
        if k.startswith("JINZO_"):
            monkeypatch.delenv(k, raising=False)
    return cwd


@pytest.fixture
def runs_root(tmp_path: Path) -> Path:
    return tmp_path / "runs"


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch):
    """Patch litellm.acompletion to return a deterministic response."""

    def make_response(content: str = "hello from cli") -> SimpleNamespace:
        msg = SimpleNamespace(content=content, role="assistant", tool_calls=[])
        choice = SimpleNamespace(message=msg, finish_reason="stop")
        usage = SimpleNamespace(
            prompt_tokens=11, completion_tokens=4, total_tokens=15
        )
        return SimpleNamespace(
            choices=[choice], usage=usage, model="ollama_chat/test", id="resp_x"
        )

    async def fake_acompletion(**_: Any) -> SimpleNamespace:
        return make_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    monkeypatch.setattr(litellm, "completion_cost", lambda **_: 0.0)


# ─── jinzo run ────────────────────────────────────────────────────


def test_run_command_succeeds(
    runner: CliRunner, fake_llm, isolated_cwd: Path, runs_root: Path
) -> None:
    result = runner.invoke(
        app,
        [
            "run",
            "say hi",
            "--model",
            "ollama_chat/test",
            "--runs-root",
            str(runs_root),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "hello from cli" in result.output
    assert "trajectory_id" in result.output
    assert "audit" in result.output

    # Exactly one run dir was created.
    children = list(runs_root.iterdir())
    assert len(children) == 1
    assert children[0].name.startswith("tr_")
    assert (children[0] / "audit" / "log.jsonl").is_file()
    assert (children[0] / "trajectory" / "trajectory.jsonl").is_file()


def test_run_command_help_works(runner: CliRunner) -> None:
    result = runner.invoke(app, ["run", "--help"])
    assert result.exit_code == 0
    assert "--model" in result.output
    assert "--max-tokens" in result.output
    assert "--api-base" in result.output


# ─── jinzo trace show ─────────────────────────────────────────────


def test_trace_show_after_run(
    runner: CliRunner, fake_llm, isolated_cwd: Path, runs_root: Path
) -> None:
    run_result = runner.invoke(
        app,
        ["run", "hi", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
    )
    assert run_result.exit_code == 0, run_result.output
    trajectory_id = next(runs_root.iterdir()).name

    show_result = runner.invoke(
        app,
        ["trace", "show", trajectory_id, "--runs-root", str(runs_root)],
    )
    assert show_result.exit_code == 0, show_result.output
    assert trajectory_id in show_result.output
    assert "model_generation" in show_result.output
    assert "ollama_chat/test" in show_result.output


def test_trace_show_unknown_run_errors(runner: CliRunner, runs_root: Path) -> None:
    runs_root.mkdir(parents=True)
    result = runner.invoke(
        app,
        ["trace", "show", "tr_does_not_exist", "--runs-root", str(runs_root)],
    )
    assert result.exit_code != 0
    assert "no run found" in result.output


# ─── jinzo trace replay ───────────────────────────────────────────


def test_trace_replay_verifies_chain(
    runner: CliRunner, fake_llm, isolated_cwd: Path, runs_root: Path
) -> None:
    run_result = runner.invoke(
        app,
        ["run", "hi", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
    )
    assert run_result.exit_code == 0
    trajectory_id = next(runs_root.iterdir()).name

    replay_result = runner.invoke(
        app,
        ["trace", "replay", trajectory_id, "--runs-root", str(runs_root)],
    )
    assert replay_result.exit_code == 0, replay_result.output
    assert "chain verified" in replay_result.output
    assert "session.start" in replay_result.output
    assert "session.end" in replay_result.output
    # Five events for a Phase-0 run.
    assert "entries=5" in replay_result.output


# ─── jinzo skill ──────────────────────────────────────────────────


def _make_skill(root: Path, name: str, frontmatter: str, body: str = "# body\n") -> Path:
    """Helper: write a SKILL.md under ``<root>/<name>/``."""
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(f"---\n{frontmatter}---\n{body}", encoding="utf-8")
    return skill_dir


def test_skill_list_shows_discovered_skills(
    runner: CliRunner, isolated_cwd: Path, tmp_path: Path
) -> None:
    skills_root = tmp_path / "skills"
    _make_skill(skills_root, "recon-broad", "name: recon-broad\ndescription: Wide recon.\n")
    _make_skill(skills_root, "ctf-linux", "name: ctf-linux\ndescription: CTF linux box flow.\n")

    result = runner.invoke(app, ["skill", "list", "--skills-root", str(skills_root)])
    assert result.exit_code == 0, result.output
    assert "ctf-linux" in result.output
    assert "recon-broad" in result.output
    assert "Wide recon." in result.output


def test_skill_list_empty_search_path(
    runner: CliRunner, isolated_cwd: Path, tmp_path: Path
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    result = runner.invoke(app, ["skill", "list", "--skills-root", str(skills_root)])
    assert result.exit_code == 0
    assert "no skills found" in result.output


def test_skill_describe_prints_frontmatter(
    runner: CliRunner, isolated_cwd: Path, tmp_path: Path
) -> None:
    skills_root = tmp_path / "skills"
    _make_skill(
        skills_root,
        "recon-broad",
        (
            "name: recon-broad\n"
            "description: Wide bug-bounty recon.\n"
            "allowed-tools: [\"bash\"]\n"
            "sandbox-profile: network-via-proxy\n"
            "jinzo-version: \"1\"\n"
        ),
    )
    result = runner.invoke(
        app,
        ["skill", "describe", "recon-broad", "--skills-root", str(skills_root)],
    )
    assert result.exit_code == 0, result.output
    assert "recon-broad" in result.output
    assert "Wide bug-bounty recon." in result.output
    assert "network-via-proxy" in result.output
    assert "bash" in result.output


def test_skill_describe_with_body(
    runner: CliRunner, isolated_cwd: Path, tmp_path: Path
) -> None:
    skills_root = tmp_path / "skills"
    _make_skill(
        skills_root,
        "recon-broad",
        "name: recon-broad\ndescription: x\n",
        body="# Recon\n\nUse subfinder, then httpx.\n",
    )
    result = runner.invoke(
        app,
        ["skill", "describe", "recon-broad", "--body", "--skills-root", str(skills_root)],
    )
    assert result.exit_code == 0, result.output
    assert "Use subfinder" in result.output


def test_skill_describe_unknown_exits_2(
    runner: CliRunner, isolated_cwd: Path, tmp_path: Path
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    result = runner.invoke(
        app,
        ["skill", "describe", "nothing", "--skills-root", str(skills_root)],
    )
    assert result.exit_code == 2
    assert "no skill named" in result.output


def test_skill_validate_ok(
    runner: CliRunner, isolated_cwd: Path, tmp_path: Path
) -> None:
    skills_root = tmp_path / "skills"
    _make_skill(
        skills_root,
        "recon-broad",
        "name: recon-broad\ndescription: x\nallowed-tools: [\"bash\"]\n",
    )
    result = runner.invoke(
        app,
        ["skill", "validate", "recon-broad", "--skills-root", str(skills_root)],
    )
    assert result.exit_code == 0, result.output
    assert "ok" in result.output


def test_skill_validate_missing_required_field_exits_1(
    runner: CliRunner, isolated_cwd: Path, tmp_path: Path
) -> None:
    skills_root = tmp_path / "skills"
    # Missing description.
    _make_skill(skills_root, "broken", "name: broken\n")
    result = runner.invoke(
        app,
        ["skill", "validate", "broken", "--skills-root", str(skills_root)],
    )
    assert result.exit_code == 1
    assert "invalid" in result.output
    assert "description" in result.output


def test_skill_validate_against_path_arg(
    runner: CliRunner, isolated_cwd: Path, tmp_path: Path
) -> None:
    """``jinzo skill validate <path>`` works without --skills-root."""
    skill_dir = _make_skill(
        tmp_path / "skills",
        "recon-broad",
        "name: recon-broad\ndescription: x\n",
    )
    result = runner.invoke(app, ["skill", "validate", str(skill_dir)])
    assert result.exit_code == 0, result.output
    assert "ok" in result.output


def test_skill_validate_unknown_exits_2(
    runner: CliRunner, isolated_cwd: Path, tmp_path: Path
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    result = runner.invoke(
        app, ["skill", "validate", "nope", "--skills-root", str(skills_root)]
    )
    assert result.exit_code == 2
    assert "not found" in result.output


# ─── jinzo run --skill helpers ────────────────────────────────────


def test_run_with_unknown_skill_exits_2(
    runner: CliRunner, isolated_cwd: Path, tmp_path: Path
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    result = runner.invoke(
        app,
        [
            "run",
            "go",
            "--skill",
            "no-such-skill",
            "--skills-root",
            str(skills_root),
            "--model",
            "fake/test",
        ],
    )
    assert result.exit_code == 2
    assert "not found" in result.output


def test_run_skill_helper_resolve_scope_errors_when_empty(
    isolated_cwd: Path,
) -> None:
    """``_resolve_scope`` must surface the empty-scope guard as a Typer
    exit, not a raw ValueError."""
    from jinzo.cli.main import _resolve_scope  # noqa: PLC0415
    from jinzo.config.settings import Settings  # noqa: PLC0415

    settings = Settings()  # default engagement has no scope
    with pytest.raises(typer.Exit) as ei:
        _resolve_scope(settings)
    assert ei.value.exit_code == 2


def test_run_skill_helper_build_sandbox_spec_uses_profile(
    tmp_path: Path,
) -> None:
    from jinzo.cli.main import _build_sandbox_spec  # noqa: PLC0415
    from jinzo.config.settings import Settings  # noqa: PLC0415
    from jinzo.core.scope import Scope  # noqa: PLC0415
    from jinzo.skills.loader import load_skill  # noqa: PLC0415

    skill_dir = tmp_path / "skills" / "rb"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: rb\ndescription: x\n"
        "allowed-tools: [\"echo\"]\n"
        "sandbox-profile: network-via-proxy\n---\n# body\n",
        encoding="utf-8",
    )
    skill = load_skill(skill_dir)
    settings = Settings()
    scope = Scope(cidrs=(), hosts=("lab.local",))

    spec = _build_sandbox_spec(skill, settings, scope)
    assert spec.backend == "docker"
    # network-via-proxy profile + non-empty scope → allowlist policy.
    assert spec.network.mode == "allowlist"
    assert "lab.local" in spec.network.hosts


def test_run_skill_helper_build_sandbox_spec_default_profile_is_deny_all(
    tmp_path: Path,
) -> None:
    from jinzo.cli.main import _build_sandbox_spec  # noqa: PLC0415
    from jinzo.config.settings import Settings  # noqa: PLC0415
    from jinzo.core.scope import Scope  # noqa: PLC0415
    from jinzo.skills.loader import load_skill  # noqa: PLC0415

    skill_dir = tmp_path / "skills" / "rb"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: rb\ndescription: x\nallowed-tools: [\"echo\"]\n"
        "sandbox-profile: default\n---\n# body\n",
        encoding="utf-8",
    )
    skill = load_skill(skill_dir)
    settings = Settings()
    scope = Scope(cidrs=(), hosts=("lab.local",))

    spec = _build_sandbox_spec(skill, settings, scope)
    assert spec.network.mode == "deny"


def test_run_skill_helper_build_sandbox_spec_nmap_raw_adds_capability(
    tmp_path: Path,
) -> None:
    from jinzo.cli.main import _build_sandbox_spec  # noqa: PLC0415
    from jinzo.config.settings import Settings  # noqa: PLC0415
    from jinzo.core.scope import Scope  # noqa: PLC0415
    from jinzo.skills.loader import load_skill  # noqa: PLC0415

    skill_dir = tmp_path / "skills" / "rb"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: rb\ndescription: x\nallowed-tools: [\"nmap\"]\n"
        "sandbox-profile: nmap-raw\n---\n# body\n",
        encoding="utf-8",
    )
    skill = load_skill(skill_dir)
    settings = Settings()
    scope = Scope(cidrs=(), hosts=("lab.local",))

    spec = _build_sandbox_spec(skill, settings, scope)
    assert "NET_RAW" in spec.capabilities


def test_run_skill_helper_build_tool_registry(tmp_path: Path) -> None:
    from jinzo.cli.main import _build_tool_registry  # noqa: PLC0415
    from jinzo.core.scope import Scope  # noqa: PLC0415
    from jinzo.skills.loader import load_skill  # noqa: PLC0415

    skill_dir = tmp_path / "skills" / "rb"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: rb\ndescription: x\nallowed-tools: [\"echo\", \"true\"]\n---\n# body\n",
        encoding="utf-8",
    )
    skill = load_skill(skill_dir)
    scope = Scope(cidrs=(), hosts=("*",))

    reg = _build_tool_registry(skill, scope)
    assert "bash" in reg
    assert "submit_report" in reg


def test_run_skill_helper_build_budget_narrows_to_skill_hint(
    tmp_path: Path,
) -> None:
    from jinzo.cli.main import _build_budget  # noqa: PLC0415
    from jinzo.config.settings import Settings  # noqa: PLC0415
    from jinzo.skills.loader import load_skill  # noqa: PLC0415

    skill_dir = tmp_path / "skills" / "rb"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: rb\ndescription: x\n"
        "jinzo-default-budget: { max_steps: 5, max_cost_usd: 0.01 }\n"
        "---\n# body\n",
        encoding="utf-8",
    )
    skill = load_skill(skill_dir)
    settings = Settings()  # defaults: 50 steps, $5

    budget = _build_budget(skill, settings)
    # Skill hint is tighter — that wins.
    assert budget.max_steps == 5
    assert budget.max_cost_usd == 0.01


def test_run_skill_helper_build_budget_falls_back_to_settings(
    tmp_path: Path,
) -> None:
    from jinzo.cli.main import _build_budget  # noqa: PLC0415
    from jinzo.config.settings import Settings  # noqa: PLC0415
    from jinzo.skills.loader import load_skill  # noqa: PLC0415

    skill_dir = tmp_path / "skills" / "rb"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: rb\ndescription: x\n---\n# body\n",
        encoding="utf-8",
    )
    skill = load_skill(skill_dir)
    settings = Settings()

    budget = _build_budget(skill, settings)
    assert budget.max_steps == settings.agent.max_steps
    assert budget.max_cost_usd == settings.agent.max_cost_usd


def test_trace_replay_rejects_unsupported_modes(
    runner: CliRunner, fake_llm, isolated_cwd: Path, runs_root: Path
) -> None:
    run_result = runner.invoke(
        app,
        ["run", "hi", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
    )
    assert run_result.exit_code == 0
    trajectory_id = next(runs_root.iterdir()).name

    for unsupported in ("shadow", "live"):
        out = runner.invoke(
            app,
            [
                "trace",
                "replay",
                trajectory_id,
                "--mode",
                unsupported,
                "--runs-root",
                str(runs_root),
            ],
        )
        assert out.exit_code == 2
        assert "not implemented in Phase 0" in out.output


def test_trace_replay_detects_tampered_chain(
    runner: CliRunner, fake_llm, isolated_cwd: Path, runs_root: Path
) -> None:
    run_result = runner.invoke(
        app,
        ["run", "hi", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
    )
    assert run_result.exit_code == 0
    trajectory_id = next(runs_root.iterdir()).name

    # Tamper with the audit log: flip a bit in the first entry.
    log_path = runs_root / trajectory_id / "audit" / "log.jsonl"
    lines = log_path.read_text().splitlines()
    line0 = json.loads(lines[0])
    line0["payload_hash"] = "sha256:" + "0" * 64
    lines[0] = json.dumps(line0)
    log_path.write_text("\n".join(lines) + "\n")

    result = runner.invoke(
        app,
        ["trace", "replay", trajectory_id, "--runs-root", str(runs_root)],
    )
    assert result.exit_code == 1
    assert "FAILED" in result.output
