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
from pathlib import Path  # noqa: TC003 - Typer reads runtime annotations
from typing import TYPE_CHECKING, Annotated

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from audit.log import read_entries, verify_chain
from jinzo.config import Settings, bootstrap_environment
from jinzo.core.agent import Agent, default_runs_root
from jinzo.core.trajectory import read_trajectory
from jinzo.llm.client import Client
from jinzo.observability import bootstrap_observability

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

console = Console()


# ─── Helpers ──────────────────────────────────────────────────────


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
) -> None:
    """Run a single-turn model call with full audit + trajectory provenance."""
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


__all__ = ["app", "trace_app"]
