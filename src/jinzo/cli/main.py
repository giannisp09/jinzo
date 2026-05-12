"""Typer command surface for Jinzo (Phase 0).

Lands the M0.1 / M0.2 milestones:

* ``jinzo run`` — single-turn model call with full audit + trajectory
* ``jinzo trace show`` — display a stored trajectory
* ``jinzo trace replay --mode trace`` — render the audit timeline of a run

Phase 1 will add tool subcommands; Phase 3 adds ``trace verify``;
Phase 5 adds ``evolve``. Each command is a thin wrapper around a
harness function returning typed results, so a future server mode
can expose the same operations as JSON-RPC/HTTP without rewrites
(tech-stack.md §13).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from audit.log import read_entries, verify_chain
from jinzo.config import Settings, bootstrap_environment
from jinzo.core.agent import Agent, RunResult, default_runs_root
from jinzo.core.budget import Budget
from jinzo.core.scope import Scope
from jinzo.core.trajectory import read_trajectory
from jinzo.llm.client import Client
from jinzo.mcp.client import MCPServerConfig
from jinzo.mcp.skills_config import (
    SkillsConfigDuplicateError,
    SkillsConfigError,
    add_server,
    default_skills_config_path,
)
from jinzo.observability import bootstrap_observability
from jinzo.sandbox.base import NetworkPolicy, ResourceLimits, SandboxSpec
from jinzo.sandbox.docker import LocalDockerSandbox
from jinzo.skills.loader import (
    Skill,
    SkillError,
    SkillFormatError,
    SkillNotFoundError,
    SkillValidationError,
    default_search_paths,
    discover,
    find_skill,
    load_skill,
)
from jinzo.tools.base import SANDBOX_PROFILES, SandboxProfile
from jinzo.tools.bash import BashTool
from jinzo.tools.registry import ToolRegistry
from jinzo.tools.submit_report import SubmitReportTool

if TYPE_CHECKING:
    from collections.abc import Sequence

app = typer.Typer(
    name="jinzo",
    help="Jinzo — agentic cybersecurity harness with HyperAgents-style self-improvement.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)

trace_app = typer.Typer(
    name="trace",
    help="Inspect and replay stored trajectories.",
    no_args_is_help=True,
)
app.add_typer(trace_app)

skill_app = typer.Typer(
    name="skill",
    help="List, describe, and validate SKILL.md folders.",
    no_args_is_help=True,
)
app.add_typer(skill_app)

console = Console()


# ─── Helpers ──────────────────────────────────────────────────────


async def _run_with_skill(
    *,
    agent: Agent,
    prompt: str,
    skill_name: str,
    skills_root: Path | None,
    settings: Settings,
    max_tokens: int | None,
    temperature: float | None,
) -> RunResult:
    """Build skill + scope + sandbox + registry and dispatch the M1.7 loop.

    Kept separate from the ``run`` Typer command so the orchestration
    logic is easy to test in isolation and so the synchronous Typer
    body stays under PLR0912's branch budget.
    """
    try:
        skill = find_skill(skill_name, _resolve_search_paths(skills_root))
    except SkillNotFoundError as exc:
        console.print(f"[red]skill not found:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    except SkillError as exc:
        console.print(f"[red]invalid skill:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    scope = _resolve_scope(settings)
    sandbox_spec = _build_sandbox_spec(skill, settings, scope)
    tool_registry = _build_tool_registry(skill, scope)
    budget = _build_budget(skill, settings)

    proxy_url = settings.sandbox.tool_exec.egress_proxy_url
    async with LocalDockerSandbox(sandbox_spec) as sandbox:
        return await agent.run_with_skill(
            prompt,
            skill=skill,
            sandbox=sandbox,
            tool_registry=tool_registry,
            task_id=f"skill.{skill.frontmatter.name}",
            task_type="recon" if "recon" in skill.frontmatter.jinzo_stages else "chat",
            max_tokens=max_tokens,
            temperature=temperature,
            budget=budget,
            proxy_url=proxy_url,
        )


def _resolve_scope(settings: Settings) -> Scope:
    """Build the engagement :class:`Scope` from settings.

    An operator with no ``[engagement]`` section configured trips the
    Scope's empty-construction guard — we re-raise as a Typer error
    rather than letting the harness bubble a ValueError up the stack.
    """
    try:
        return Scope.from_engagement(settings.engagement)
    except ValueError as exc:
        console.print(
            f"[red]engagement scope not configured:[/red] {exc}\n"
            "Set [engagement].scope_hosts or scope_cidrs in jinzo.toml, or "
            "JINZO_ENGAGEMENT__SCOPE_HOSTS=... in the environment."
        )
        raise typer.Exit(code=2) from exc


def _build_sandbox_spec(skill: Skill, settings: Settings, scope: Scope) -> SandboxSpec:
    """Assemble the Layer-A sandbox spec from the skill's profile and
    the operator's settings.

    Skill profile choices:

    * ``DEFAULT`` — no caps, no network.
    * ``NMAP_RAW`` — adds ``CAP_NET_RAW`` for SYN-style scans.
    * ``NETWORK_VIA_PROXY`` — attaches to ``jinzo-egress`` so HTTP-
      based tools reach the engagement scope through the egress proxy.

    The actual network policy comes from the skill's profile combined
    with the engagement scope (so a misconfigured skill can't widen
    the sandbox beyond what the operator authorised).
    """
    profile_name = skill.frontmatter.sandbox_profile or SandboxProfile.DEFAULT
    profile = SANDBOX_PROFILES[profile_name]
    tool_exec = settings.sandbox.tool_exec

    network_profiles = {SandboxProfile.NETWORK_VIA_PROXY, SandboxProfile.NMAP_RAW}
    if profile.proxy_required or profile_name in network_profiles:
        network = NetworkPolicy.allow(
            hosts=list(scope.hosts), cidrs=[str(c) for c in scope.cidrs]
        )
    else:
        network = NetworkPolicy.deny_all()

    return SandboxSpec(
        backend=tool_exec.backend if tool_exec.backend == "docker" else "docker",
        image=tool_exec.image,
        capabilities=profile.capabilities,
        network=network,
        resources=ResourceLimits(
            memory_mb=tool_exec.memory_mb,
            cpus=tool_exec.cpus,
            pids=tool_exec.pids,
            tmpfs_mb=tool_exec.tmpfs_mb,
        ),
    )


def _build_tool_registry(skill: Skill, scope: Scope) -> ToolRegistry:
    """Construct a registry containing :class:`BashTool` (binary-
    restricted to the skill's ``allowed-tools``) and
    :class:`SubmitReportTool`.

    The skill's ``allowed-tools`` field is interpreted per ADR 0007 as
    a list of *binary names* the bash tool may invoke (subfinder, httpx,
    nmap, ...). The Jinzo-tool layer is implicitly ``{bash,
    submit_report}`` for every skill — bash is how work happens,
    submit_report is how the run terminates.
    """
    bash = BashTool(scope, allowed_binaries=list(skill.frontmatter.allowed_tools) or None)
    registry = ToolRegistry()
    # mypy reads ``Tool.run``'s ``inp`` parameter as invariant in
    # ``ToolInput`` and so refuses ``BashTool`` even though it satisfies
    # the runtime-checkable Protocol. Cast at the registration site to
    # match the pattern in ``tests/unit/test_tools_registry.py``.
    registry.register(bash)  # type: ignore[arg-type]
    registry.register(SubmitReportTool())  # type: ignore[arg-type]
    return registry


def _build_budget(skill: Skill, settings: Settings) -> Budget:
    """Pick the budget — operator settings, narrowed by skill defaults.

    The skill's ``jinzo-default-budget`` is a hint, not a ceiling; we
    apply it only when the operator did not explicitly tighten settings
    further. Roadmap M1.6's docstring ("hint, not enforcement gate")
    is the intent we match here.
    """
    fm_budget = skill.frontmatter.jinzo_default_budget
    max_steps = settings.agent.max_steps
    max_cost = settings.agent.max_cost_usd
    if fm_budget is not None:
        if fm_budget.max_steps is not None:
            max_steps = min(max_steps, fm_budget.max_steps)
        if fm_budget.max_cost_usd is not None:
            max_cost = min(max_cost, fm_budget.max_cost_usd)
    return Budget(max_steps=max_steps, max_cost_usd=max_cost)


def _resolve_run_dir(trajectory_id: str, runs_root: Path | None = None) -> Path:
    root = runs_root or default_runs_root()
    candidate = root / trajectory_id
    if not candidate.is_dir():
        raise typer.BadParameter(
            f"no run found for trajectory_id={trajectory_id!r} under {root}"
        )
    return candidate


def _format_first_errors(errors: Sequence[str], limit: int = 3) -> str:
    head = list(errors[:limit])
    suffix = f" (+ {len(errors) - limit} more)" if len(errors) > limit else ""
    return "; ".join(head) + suffix


def _print_chat_turn(result: RunResult) -> None:
    """Render one chat turn — model output + a one-line provenance footer.

    Tighter than the multi-line block ``run`` prints, since chat
    repeats this on every turn.
    """
    body = result.content if result.content.strip() else "[i]<empty content>[/i]"
    console.print(Panel(body, border_style="cyan"))
    cost = f"  cost=${result.cost_usd:.6f}" if result.cost_usd is not None else ""
    console.print(
        f"[dim]{result.trajectory_id}  "
        f"tokens={result.usage.prompt_tokens}/{result.usage.completion_tokens}  "
        f"latency={result.latency_ms}ms{cost}[/dim]"
    )


def _print_last(last: RunResult | None) -> None:
    """Full provenance block for ``/last`` — mirrors ``run``'s footer."""
    if last is None:
        console.print("[dim]no turns yet[/dim]")
        return
    console.print(f"  [bold]trajectory_id[/bold]  {last.trajectory_id}")
    console.print(f"  [bold]model[/bold]          {last.model}")
    console.print(
        f"  [bold]tokens[/bold]         "
        f"{last.usage.prompt_tokens}/{last.usage.completion_tokens} "
        "(prompt/completion)"
    )
    console.print(f"  [bold]latency[/bold]        {last.latency_ms} ms")
    if last.cost_usd is not None:
        console.print(f"  [bold]cost_usd[/bold]       {last.cost_usd:.6f}")
    console.print(
        f"  [bold]outcome[/bold]        "
        f"{last.outcome}  (termination_reason={last.finish_reason})"
    )
    console.print(
        f"  [bold]audit[/bold]          "
        f"seq {last.audit_first_seq}..{last.audit_last_seq}, "
        f"head={last.audit_head[:24]}…"
    )
    console.print(f"  [bold]run_dir[/bold]        {last.run_dir}")


# ─── jinzo run ────────────────────────────────────────────────────


@app.command()
def run(
    prompt: Annotated[str, typer.Argument(help="The user prompt to send to the model.")],
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", help="Override the configured default model."),
    ] = None,
    system: Annotated[
        str | None,
        typer.Option("--system", help="Optional system prompt."),
    ] = None,
    max_tokens: Annotated[
        int,
        typer.Option("--max-tokens", help="Max output tokens."),
    ] = 1024,
    temperature: Annotated[
        float | None,
        typer.Option("--temperature", help="Sampling temperature."),
    ] = None,
    api_base: Annotated[
        str | None,
        typer.Option(
            "--api-base",
            help="Override the LLM endpoint (e.g. http://localhost:11434 for Ollama).",
        ),
    ] = None,
    runs_root: Annotated[
        Path | None,
        typer.Option(
            "--runs-root",
            help="Override the default ~/.jinzo/runs directory.",
        ),
    ] = None,
    skill_name: Annotated[
        str | None,
        typer.Option(
            "--skill",
            help=(
                "Run under a SKILL.md playbook. Switches the agent into "
                "multi-turn tool-dispatch mode against the engagement-scoped "
                "sandbox; the skill's body is the system prompt and only "
                "the binaries it whitelists are reachable through bash."
            ),
        ),
    ] = None,
    skills_root: Annotated[
        Path | None,
        typer.Option(
            "--skills-root",
            help="Search this directory only when resolving --skill.",
        ),
    ] = None,
) -> None:
    """Run a model call with full audit + trajectory provenance.

    Without ``--skill``: a single-turn chat completion (Phase 0).
    With ``--skill``: a multi-turn tool-dispatch loop (M1.7).
    """
    bootstrap_environment(".env")
    bootstrap_observability()
    settings = Settings()

    target_model = model or settings.agent.default_model
    client = Client(
        model=target_model,
        fallback_models=settings.agent.fallback_models,
        api_base=api_base,
    )

    agent = Agent(client, runs_root=runs_root)

    if skill_name is not None:
        result = asyncio.run(
            _run_with_skill(
                agent=agent,
                prompt=prompt,
                skill_name=skill_name,
                skills_root=skills_root,
                settings=settings,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        )
    else:
        result = asyncio.run(
            agent.run(
                prompt,
                system_prompt=system,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        )

    body = result.content if result.content.strip() else "[i]<empty content>[/i]"
    console.print(Panel(body, title="model", border_style="cyan"))
    console.print()
    console.print(f"  [bold]trajectory_id[/bold]  {result.trajectory_id}")
    console.print(f"  [bold]model[/bold]          {result.model}")
    console.print(
        f"  [bold]tokens[/bold]         "
        f"{result.usage.prompt_tokens}/{result.usage.completion_tokens} "
        "(prompt/completion)"
    )
    console.print(f"  [bold]latency[/bold]        {result.latency_ms} ms")
    if result.cost_usd is not None:
        console.print(f"  [bold]cost_usd[/bold]       {result.cost_usd:.6f}")
    console.print(
        f"  [bold]outcome[/bold]        "
        f"{result.outcome}  (termination_reason={result.finish_reason})"
    )
    console.print(
        f"  [bold]audit[/bold]          "
        f"seq {result.audit_first_seq}..{result.audit_last_seq}, "
        f"head={result.audit_head[:24]}…"
    )
    console.print(f"  [bold]run_dir[/bold]        {result.run_dir}")
    if result.outcome_kind is not None:
        console.print(
            f"  [bold]outcome_kind[/bold]   {result.outcome_kind}  "
            f"(iterations={result.iterations})"
        )


# ─── jinzo chat ───────────────────────────────────────────────────


_CHAT_HELP = (
    "[bold]jinzo chat[/bold]   "
    "type a prompt and hit return.\n"
    "[dim]/exit /quit  end the session[/dim]\n"
    "[dim]/clear       drop conversation history[/dim]\n"
    "[dim]/last        show the previous turn's provenance[/dim]\n"
    "[dim]Ctrl-D / Ctrl-C also exits[/dim]"
)


@app.command()
def chat(
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", help="Override the configured default model."),
    ] = None,
    system: Annotated[
        str | None,
        typer.Option("--system", help="System prompt sent on every turn."),
    ] = None,
    max_tokens: Annotated[
        int,
        typer.Option("--max-tokens", help="Max output tokens per turn."),
    ] = 1024,
    temperature: Annotated[
        float | None,
        typer.Option("--temperature", help="Sampling temperature."),
    ] = None,
    api_base: Annotated[
        str | None,
        typer.Option(
            "--api-base",
            help="Override the LLM endpoint (e.g. http://localhost:11434 for Ollama).",
        ),
    ] = None,
    runs_root: Annotated[
        Path | None,
        typer.Option("--runs-root", help="Override the default ~/.jinzo/runs directory."),
    ] = None,
) -> None:
    """Interactive chat — history carries across turns within the session.

    A stopgap REPL: each turn is its own trajectory + audit log, but
    prior turns are fed back to the model as message history so the
    conversation feels continuous. The proper ``jinzo repl`` (with
    prompt_toolkit) is planned for a later phase — see specs/tech-stack.md §13.
    """
    bootstrap_environment(".env")
    bootstrap_observability()
    settings = Settings()

    target_model = model or settings.agent.default_model
    client = Client(
        model=target_model,
        fallback_models=settings.agent.fallback_models,
        api_base=api_base,
    )
    agent = Agent(client, runs_root=runs_root)

    console.print(Panel(_CHAT_HELP, border_style="cyan"))

    history: list[dict[str, Any]] = []
    last: RunResult | None = None

    while True:
        try:
            line = console.input("[bold cyan]» [/bold cyan]").strip()
        except (EOFError, KeyboardInterrupt):
            console.print()
            break

        if not line:
            continue
        if line in {"/exit", "/quit"}:
            break
        if line == "/clear":
            history.clear()
            console.print("[dim]history cleared[/dim]")
            continue
        if line == "/last":
            _print_last(last)
            continue

        result = asyncio.run(
            agent.run(
                line,
                system_prompt=system,
                history=history,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        )
        history.append({"role": "user", "content": line})
        history.append({"role": "assistant", "content": result.content})
        last = result
        _print_chat_turn(result)


# ─── jinzo trace show ─────────────────────────────────────────────


@trace_app.command("show")
def trace_show(
    trajectory_id: Annotated[str, typer.Argument(help="The trajectory ID.")],
    runs_root: Annotated[
        Path | None,
        typer.Option("--runs-root"),
    ] = None,
) -> None:
    """Display a stored trajectory in human-readable form."""
    run_dir = _resolve_run_dir(trajectory_id, runs_root)
    traj = read_trajectory(run_dir / "trajectory")

    console.print(
        Panel(
            f"[bold cyan]{traj.trajectory_id}[/bold cyan]\n"
            f"[dim]schema_version[/dim]   {traj.schema_version}\n"
            f"[dim]agent.model[/dim]      {traj.agent.model}\n"
            f"[dim]agent.scaffold[/dim]   {traj.agent.scaffold}\n"
            f"[dim]agent.policy[/dim]     {traj.agent.policy_version}\n"
            f"[dim]task[/dim]             {traj.task.task_id}  ({traj.task.task_type})\n"
            f"[dim]started_at[/dim]       {traj.started_at}\n"
            f"[dim]ended_at[/dim]         {traj.ended_at}\n"
            f"[dim]outcome[/dim]          {traj.outcome}  ({traj.termination_reason})",
            title="trajectory",
            border_style="cyan",
        )
    )

    if traj.steps:
        table = Table(title=f"steps ({len(traj.steps)})", header_style="bold")
        table.add_column("#", justify="right")
        table.add_column("kind")
        table.add_column("tokens")
        table.add_column("latency")
        table.add_column("audit_seq", justify="right")
        for s in traj.steps:
            tokens = f"{s.tokens.prompt}/{s.tokens.completion}" if s.tokens else "-"
            latency = f"{s.latency_ms} ms" if s.latency_ms is not None else "-"
            audit_seq = str(s.audit_seq) if s.audit_seq is not None else "-"
            table.add_row(str(s.step_id), s.kind, tokens, latency, audit_seq)
        console.print(table)

    if traj.reward is not None:
        console.print(
            f"[bold]reward[/bold]  scalar={traj.reward.scalar}  "
            f"components={traj.reward.components}"
        )

    if traj.audit is not None:
        console.print(
            f"[bold]audit window[/bold]  log_id={traj.audit.log_id}  "
            f"first_seq={traj.audit.first_seq}  last_seq={traj.audit.last_seq}"
        )


# ─── jinzo trace replay ───────────────────────────────────────────


@trace_app.command("replay")
def trace_replay(
    trajectory_id: Annotated[str, typer.Argument(help="The trajectory ID.")],
    mode: Annotated[
        str,
        typer.Option(
            "--mode",
            help="Replay mode: trace (Phase 0) | shadow (Phase 4) | live (Phase 4).",
        ),
    ] = "trace",
    verify: Annotated[
        bool,
        typer.Option("--verify/--no-verify", help="Verify chain hashes + Ed25519 signatures."),
    ] = True,
    runs_root: Annotated[
        Path | None,
        typer.Option("--runs-root"),
    ] = None,
) -> None:
    """Replay the audit timeline of a stored run."""
    if mode != "trace":
        console.print(
            f"[red]Mode {mode!r} is not implemented in Phase 0; "
            "use --mode trace.[/red]"
        )
        raise typer.Exit(code=2)

    run_dir = _resolve_run_dir(trajectory_id, runs_root)
    audit_dir = run_dir / "audit"

    entries = read_entries(audit_dir)
    if not entries:
        console.print(f"[yellow]no audit entries under {audit_dir}[/yellow]")
        return

    head_short = entries[-1].entry_hash[:24]
    console.print(
        f"[bold]replay[/bold]  mode=trace  entries={len(entries)}  "
        f"seq={entries[0].seq}..{entries[-1].seq}  head={head_short}…"
    )

    if verify:
        ok, errors = verify_chain(audit_dir)
        if ok:
            console.print("  [green]chain verified[/green]  (hashes + Ed25519 signatures)")
        else:
            console.print(
                "  [red]chain verification FAILED[/red] — "
                + _format_first_errors(errors)
            )
            raise typer.Exit(code=1)

    console.print()
    table = Table(header_style="bold", show_lines=False)
    table.add_column("seq", justify="right")
    table.add_column("ts")
    table.add_column("event")
    table.add_column("payload_hash")
    for e in entries:
        table.add_row(
            str(e.seq),
            e.ts,
            e.event_type,
            e.payload_hash[:24] + "…",
        )
    console.print(table)


# ─── jinzo skill ──────────────────────────────────────────────────


def _resolve_search_paths(skills_root: Path | None) -> tuple[Path, ...]:
    """If ``--skills-root`` was passed, search there *only*; otherwise
    fall back to the default project + user paths. The override exists
    for tests and for operators who want to point at a checkout under
    review."""
    if skills_root is not None:
        return (skills_root,)
    return default_search_paths()


def _frontmatter_lines(skill: Skill) -> list[str]:
    """Render a skill's frontmatter as a list of Rich-formatted lines.

    Factored out of :func:`skill_describe` to keep the command body
    under the ``PLR0912`` branch budget — ``Optional`` field rendering
    naturally fans out into one branch per field.
    """
    fm = skill.frontmatter
    lines = [
        f"[bold cyan]{fm.name}[/bold cyan]",
        f"[dim]description[/dim]      {fm.description}",
    ]
    if fm.license:
        lines.append(f"[dim]license[/dim]          {fm.license}")
    if fm.allowed_tools:
        lines.append(f"[dim]allowed-tools[/dim]    {list(fm.allowed_tools)}")
    if fm.sandbox_profile is not None:
        lines.append(f"[dim]sandbox-profile[/dim]  {fm.sandbox_profile.value}")
    if fm.jinzo_version:
        lines.append(f"[dim]jinzo-version[/dim]    {fm.jinzo_version}")
    if fm.jinzo_required_scope:
        lines.append(
            f"[dim]jinzo-required-scope[/dim]  {list(fm.jinzo_required_scope)}"
        )
    if fm.jinzo_default_budget is not None:
        budget = fm.jinzo_default_budget
        lines.append(
            f"[dim]jinzo-default-budget[/dim]  "
            f"max_steps={budget.max_steps} max_cost_usd={budget.max_cost_usd}"
        )
    if fm.jinzo_verifiers:
        lines.append(f"[dim]jinzo-verifiers[/dim] {list(fm.jinzo_verifiers)}")
    if fm.jinzo_stages:
        lines.append(f"[dim]jinzo-stages[/dim]    {list(fm.jinzo_stages)}")
    lines.append(f"[dim]path[/dim]             {skill.path}")
    if skill.has_resources:
        lines.append(f"[dim]resources/[/dim]       {skill.resources_dir}")
    if skill.has_scripts:
        lines.append(f"[dim]scripts/[/dim]         {skill.scripts_dir}")
    return lines


@skill_app.command("list")
def skill_list(
    skills_root: Annotated[
        Path | None,
        typer.Option(
            "--skills-root",
            help="Search this directory only, ignoring the default search paths.",
        ),
    ] = None,
) -> None:
    """List every discoverable skill — name, description, source path."""
    sources = list(discover(_resolve_search_paths(skills_root)))
    if not sources:
        console.print("[yellow]no skills found[/yellow]")
        return

    table = Table(title=f"skills ({len(sources)})", header_style="bold")
    table.add_column("name")
    table.add_column("source")
    table.add_column("description", overflow="fold")
    for src in sources:
        try:
            skill = load_skill(src.path)
        except SkillError as exc:
            table.add_row(src.name, str(src.root), f"[red]invalid: {exc}[/red]")
            continue
        table.add_row(skill.frontmatter.name, str(src.root), skill.frontmatter.description)
    console.print(table)


@skill_app.command("describe")
def skill_describe(
    name: Annotated[str, typer.Argument(help="Skill name (matches the folder).")],
    skills_root: Annotated[
        Path | None,
        typer.Option("--skills-root"),
    ] = None,
    show_body: Annotated[
        bool,
        typer.Option("--body/--no-body", help="Print the SKILL.md body too."),
    ] = False,
) -> None:
    """Print a skill's frontmatter (and optionally its body)."""
    try:
        skill = find_skill(name, _resolve_search_paths(skills_root))
    except SkillNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    except SkillError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    console.print(
        Panel("\n".join(_frontmatter_lines(skill)), title="skill", border_style="cyan")
    )

    if show_body:
        console.print()
        console.print(Panel(skill.load_body(), title="SKILL.md body", border_style="dim"))


@skill_app.command("validate")
def skill_validate(
    target: Annotated[
        str,
        typer.Argument(
            help="Skill name (resolved on the search path) or a path to a skill folder."
        ),
    ],
    skills_root: Annotated[
        Path | None,
        typer.Option("--skills-root"),
    ] = None,
) -> None:
    """Parse and validate a skill, printing a structured pass/fail line.

    Exits 0 on success, 1 on validation failure, 2 on a name that
    cannot be resolved.
    """
    target_path = Path(target)
    try:
        skill = (
            load_skill(target_path)
            if target_path.is_dir()
            else find_skill(target, _resolve_search_paths(skills_root))
        )
    except SkillNotFoundError as exc:
        console.print(f"[red]not found:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    except SkillValidationError as exc:
        console.print(f"[red]invalid:[/red] {exc}")
        for err in exc.cause.errors():
            loc = ".".join(str(part) for part in err["loc"])
            console.print(f"  [yellow]{loc}[/yellow]: {err['msg']}")
        raise typer.Exit(code=1) from exc
    except SkillFormatError as exc:
        console.print(f"[red]invalid:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]ok[/green]  {skill.frontmatter.name}  "
        f"({len(skill.frontmatter.allowed_tools)} allowed tools, "
        f"resources={skill.has_resources}, scripts={skill.has_scripts})"
    )


# ─── jinzo skill add ──────────────────────────────────────────────


def _parse_env_pair(pair: str) -> tuple[str, str]:
    """Parse one ``KEY=VALUE`` --env argument.

    Empty key is rejected; an empty value is allowed (useful for
    "unset this in the server's env without inheriting"). Values may
    contain ``=`` — only the first one is the separator."""
    if "=" not in pair:
        raise typer.BadParameter(
            f"--env entry {pair!r} is not KEY=VALUE"
        )
    key, _, value = pair.partition("=")
    if not key:
        raise typer.BadParameter(f"--env entry {pair!r} has empty key")
    return key, value


@skill_app.command("add")
def skill_add(
    path: Annotated[
        Path,
        typer.Argument(
            help=(
                "Path to the MCP server executable to register. The "
                "server name defaults to the path's stem; use --name "
                "to override. The path is recorded as-is — relative "
                "paths resolve against the harness's cwd at run time."
            ),
        ),
    ],
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            help="Override the server name (defaults to the path stem).",
        ),
    ] = None,
    arg: Annotated[
        list[str] | None,
        typer.Option(
            "--arg",
            help=(
                "Append a positional argument to the server's command "
                "line. May be passed multiple times; order is preserved."
            ),
        ),
    ] = None,
    env: Annotated[
        list[str] | None,
        typer.Option(
            "--env",
            help=(
                "Add a ``KEY=VALUE`` to the server's environment "
                "overlay. May be passed multiple times."
            ),
        ),
    ] = None,
    cwd: Annotated[
        str | None,
        typer.Option(
            "--cwd",
            help="Working directory for the server; default is the harness's cwd.",
        ),
    ] = None,
    config_path: Annotated[
        Path | None,
        typer.Option(
            "--config",
            help=(
                "Override the skills.toml location (default: "
                "$JINZO_SKILLS_CONFIG or ~/.jinzo/skills.toml)."
            ),
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force/--no-force",
            help="Overwrite an existing entry with the same name.",
        ),
    ] = False,
) -> None:
    """Register an MCP server in ``~/.jinzo/skills.toml`` (M1.9, ADR 0008).

    The on-disk shape is one ``[mcp_servers.<name>]`` table per server.
    Entries are sorted by name on save so file diffs stay reviewable.
    """
    server_name = name or path.stem
    args_tuple: tuple[str, ...] = tuple(arg) if arg else ()
    env_dict: dict[str, str] = {}
    for pair in env or ():
        k, v = _parse_env_pair(pair)
        env_dict[k] = v

    try:
        cfg = MCPServerConfig(
            name=server_name,
            command=str(path),
            args=args_tuple,
            env=env_dict,
            cwd=cwd,
        )
    except (ValueError, TypeError) as exc:
        console.print(f"[red]invalid server config:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    target_path = config_path or default_skills_config_path()
    try:
        written = add_server(cfg, path=target_path, force=force)
    except SkillsConfigDuplicateError as exc:
        console.print(
            f"[red]server {exc.name!r} already registered[/red] in "
            f"{target_path} — re-run with --force to overwrite"
        )
        raise typer.Exit(code=2) from exc
    except SkillsConfigError as exc:
        console.print(f"[red]skills config error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]registered[/green]  {cfg.name}  "
        f"command={cfg.command}  args={list(cfg.args)}\n"
        f"  [dim]wrote[/dim] {written}"
    )


__all__ = ["app", "skill_app", "trace_app"]
