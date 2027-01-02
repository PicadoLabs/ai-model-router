import sys
import os
import asyncio
import httpx
import typer
import json
from typing import Any, Callable, Optional, List, Dict
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.text import Text

# Set UTF-8 encoding support for Windows terminals
if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from app.config.settings import get_settings
from app.analyzer.heuristics import analyze_request_heuristics
from app.router.engine import route_request
from app.storage.database import init_db, AsyncSessionLocal
from app.storage.models import ModelRecord, RoutingPolicyRecord
from app.api.routes import db_model_to_meta
from app.fallback.handler import execute_with_fallback
from sqlalchemy import select

app = typer.Typer(help="Model Router: Intelligent LLM Request Routing Platform")
console = Console(safe_box=True)
err_console = Console(stderr=True, safe_box=True)
settings = get_settings()


def _render_output(json_output: bool, data: Any, render_fn: Callable[[], None]) -> None:
    if json_output:
        if hasattr(data, "model_dump_json"):
            print(data.model_dump_json(indent=2))
        elif isinstance(data, list) and all(hasattr(x, "model_dump") for x in data):
            print(json.dumps([m.model_dump(mode="json") for m in data], indent=2))
        else:
            print(json.dumps(data, indent=2))
    else:
        render_fn()


@app.command()
def doctor(
    json_output: bool = typer.Option(False, "--json", "-j", help="Output raw JSON instead of formatted tables"),
):
    """Run environment, connectivity, and dependency health checks."""
    data = {
        "python": {"version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}", "ok": True},
        "database": {"ok": False, "message": ""},
        "ollama": {"ok": False, "models": [], "message": ""},
        "mock_engine": {"ok": True},
        "providers": {
            "openai": {"configured": bool(settings.OPENAI_API_KEY)},
            "anthropic": {"configured": bool(settings.ANTHROPIC_API_KEY)},
            "gemini": {"configured": bool(settings.GEMINI_API_KEY)},
        }
    }

    try:
        asyncio.run(init_db())
        data["database"]["ok"] = True
        data["database"]["message"] = "Initialized & Ready"
    except Exception as exc:
        data["database"]["message"] = str(exc)

    try:
        r = httpx.get(f"{settings.OLLAMA_BASE_URL}/api/tags", timeout=1.5)
        if r.status_code == 200:
            models = [m.get("name") for m in r.json().get("models", [])]
            data["ollama"]["ok"] = True
            data["ollama"]["models"] = models
    except Exception:
        pass
    
    if not data["ollama"]["ok"]:
        data["ollama"]["message"] = f"Not running on {settings.OLLAMA_BASE_URL}"

    def _render() -> None:
        console.print(Panel.fit("[bold cyan]Model Router Diagnostics (modelrouter doctor)[/bold cyan]"))
        
        console.print(f" [green][OK][/green] Python: [bold]{data['python']['version']}[/bold]")
        
        if data["database"]["ok"]:
            console.print(" [green][OK][/green] SQLite Database: [bold]Initialized & Ready[/bold]")
        else:
            console.print(f" [red][FAIL][/red] Database Error: {data['database']['message']}")
            
        if data["ollama"]["ok"]:
            console.print(f" [green][OK][/green] Ollama (Local): [bold]Connected[/bold] ({len(data['ollama']['models'])} local models found)")
        else:
            console.print(f" [yellow][!][/yellow] Ollama (Local): [dim]Not running on {settings.OLLAMA_BASE_URL} (Optional, local fallback available)[/dim]")
            
        console.print(" [green][OK][/green] Mock Engine: [bold]Ready (Zero API keys required)[/bold]")
        
        for prov, name in [("openai", "OpenAI"), ("anthropic", "Anthropic"), ("gemini", "Gemini")]:
            if data["providers"][prov]["configured"]:
                console.print(f" [green][OK][/green] {name} Provider: [bold]API Key Configured in .env[/bold]")
            else:
                console.print(f" [yellow][!][/yellow] {name} Provider: [dim]Not configured (Optional)[/dim]")
                
        console.print("\n[bold green]Ready for local-first intelligent routing![/bold green]\n")

    _render_output(json_output, data, _render)


@app.command()
def models(
    json_output: bool = typer.Option(False, "--json", "-j", help="Output raw JSON instead of formatted tables"),
):
    """List all registered candidate models and their capability scores."""
    async def _list():
        await init_db()
        async with AsyncSessionLocal() as db:
            res = await db.execute(select(ModelRecord).order_by(ModelRecord.tier, ModelRecord.name))
            records = res.scalars().all()
            
            def _render() -> None:
                table = Table(title="Model Router Registry", border_style="bright_blue")
                table.add_column("Model ID", style="cyan", no_wrap=True)
                table.add_column("Tier", style="magenta")
                table.add_column("Provider", style="green")
                table.add_column("Context", style="yellow")
                table.add_column("Quality", style="blue")
                table.add_column("Speed", style="cyan")
                table.add_column("Cost / 1K In/Out", style="white")

                for m in records:
                    cost_str = f"${m.cost_per_input_token*1000:.4f} / ${m.cost_per_output_token*1000:.4f}" if m.cost_per_input_token > 0 else "Free ($0)"
                    table.add_row(
                        m.id,
                        m.tier,
                        m.provider,
                        f"{m.context_window:,}",
                        f"{m.quality_score*100:.0f}%",
                        f"{m.speed_score*100:.0f}%",
                        cost_str,
                    )
                console.print(table)
            
            data = [db_model_to_meta(m) for m in records]
            _render_output(json_output, data, _render)

    asyncio.run(_list())


@app.command()
def route(
    prompt: str = typer.Argument(..., help="Prompt text to route"),
    policy: str = typer.Option("balanced", "--policy", "-p", help="Routing policy to use"),
    json_output: bool = typer.Option(False, "--json", "-j", help="Output raw JSON instead of formatted tables"),
):
    """Analyze prompt and explain why the optimal model was selected (Dry Run)."""
    async def _route():
        await init_db()
        analysis = analyze_request_heuristics(prompt)
        
        async with AsyncSessionLocal() as db:
            res_m = await db.execute(select(ModelRecord).filter_by(is_active=True))
            models = [db_model_to_meta(m) for m in res_m.scalars().all()]
            
            res_p = await db.execute(select(RoutingPolicyRecord).filter_by(id=policy))
            pol = res_p.scalar_one_or_none()
            weights = {
                "quality_weight": pol.quality_weight if pol else 0.35,
                "cost_weight": pol.cost_weight if pol else 0.25,
                "speed_weight": pol.speed_weight if pol else 0.20,
                "capability_weight": pol.capability_weight if pol else 0.15,
                "reliability_weight": pol.reliability_weight if pol else 0.05,
            }

            decision = route_request(
                analysis=analysis,
                available_models=models,
                policy_weights=weights,
                policy_name=policy,
            )

            def _render() -> None:
                console.print(Panel.fit(
                    f"[bold white]Prompt:[/bold white] \"{prompt}\"\n"
                    f"[bold cyan]Task Type:[/bold cyan] {analysis.task_type.value} | [bold cyan]Complexity:[/bold cyan] {analysis.complexity_label.value} ({analysis.complexity:.2f})\n"
                    f"[bold green]Selected Model:[/bold green] [bold yellow]{decision.selected_model_name}[/bold yellow] ({decision.selected_model})\n"
                    f"[bold magenta]Confidence:[/bold magenta] {decision.confidence * 100:.0f}%\n"
                    f"[bold blue]Estimated Latency:[/bold blue] {decision.estimated_latency_ms:.0f}ms | [bold blue]Estimated Cost:[/bold blue] ${decision.estimated_cost_usd:.6f}",
                    title="ROUTING DECISION",
                    border_style="bright_blue",
                ))

                console.print("[bold cyan]Why this model?[/bold cyan]")
                for r in decision.reasons:
                    console.print(f"  [green]+[/green] {r}")

                if decision.rejected_candidates:
                    console.print("\n[bold red]Rejected Candidates:[/bold red]")
                    for cid, reason in decision.rejected_candidates.items():
                        console.print(f"  [dim]- {cid}: {reason}[/dim]")
            
            _render_output(json_output, decision, _render)

    asyncio.run(_route())


@app.command()
def run(
    prompt: str = typer.Argument(..., help="Prompt to route and execute"),
    policy: str = typer.Option("balanced", "--policy", "-p", help="Routing policy to use"),
    json_output: bool = typer.Option(False, "--json", "-j", help="Output raw JSON instead of formatted tables"),
):
    """Route request and execute inference through the chosen provider."""
    async def _run():
        await init_db()
        analysis = analyze_request_heuristics(prompt)
        
        async with AsyncSessionLocal() as db:
            res_m = await db.execute(select(ModelRecord).filter_by(is_active=True))
            models = [db_model_to_meta(m) for m in res_m.scalars().all()]
            
            decision = route_request(
                analysis=analysis,
                available_models=models,
                policy_weights={"quality_weight": 0.35, "cost_weight": 0.25, "speed_weight": 0.20, "capability_weight": 0.15, "reliability_weight": 0.05},
                policy_name=policy,
            )

            routing_msg = f"[bold cyan]Routing to:[/bold cyan] {decision.selected_model} via provider: {decision.provider}..."
            if json_output:
                err_console.print(routing_msg)
            else:
                console.print(routing_msg)
            
            resp, fallback_used, orig_m, fb_reason = await execute_with_fallback(
                prompt=prompt,
                selected_model_id=decision.selected_model,
                selected_provider_id=decision.provider,
                all_models=models,
            )

            def _render() -> None:
                console.print(Panel(
                    resp.content,
                    title=f"RESPONSE from {resp.model} ({'FALLBACK: ' + orig_m if fallback_used else 'PRIMARY'})",
                    subtitle=f"Latency: {resp.provider_latency_ms:.0f}ms | Tokens: {resp.total_tokens}",
                    border_style="green" if not fallback_used else "yellow",
                ))
            
            data = {
                "decision": json.loads(decision.model_dump_json()) if hasattr(decision, "model_dump_json") else (decision.model_dump() if hasattr(decision, "model_dump") else decision),
                "response": json.loads(resp.model_dump_json()) if hasattr(resp, "model_dump_json") else {
                    "content": getattr(resp, "content", ""),
                    "model": getattr(resp, "model", ""),
                    "provider_latency_ms": getattr(resp, "provider_latency_ms", 0),
                    "total_tokens": getattr(resp, "total_tokens", 0),
                },
                "fallback": {
                    "used": fallback_used,
                    "original_model": orig_m,
                    "reason": fb_reason,
                }
            }
            if hasattr(resp, "model_dump") and not hasattr(resp, "model_dump_json"):
                data["response"] = resp.model_dump()
                
            _render_output(json_output, data, _render)

    asyncio.run(_run())


@app.command()
def traffic(limit: int = 10):
    """View recent routed traffic log."""
    async def _traffic():
        await init_db()
        from app.storage.models import RequestRecord
        from sqlalchemy import desc
        async with AsyncSessionLocal() as db:
            res = await db.execute(select(RequestRecord).order_by(desc(RequestRecord.timestamp)).limit(limit))
            records = res.scalars().all()
            
            table = Table(title="Recent Routed Traffic Feed", border_style="bright_blue")
            table.add_column("Time", style="dim")
            table.add_column("Task", style="cyan")
            table.add_column("Selected Model", style="green")
            table.add_column("Latency", style="yellow")
            table.add_column("Cost", style="magenta")
            table.add_column("Prompt Sample", style="white")

            for r in records:
                t_str = r.timestamp.strftime("%H:%M:%S") if r.timestamp else "N/A"
                table.add_row(
                    t_str,
                    r.task_type,
                    r.selected_model,
                    f"{r.total_latency_ms:.0f}ms",
                    f"${r.estimated_cost:.5f}",
                    r.prompt[:40] + ("..." if len(r.prompt) > 40 else ""),
                )
            console.print(table)

    asyncio.run(_traffic())


@app.command()
def analytics(
    json_output: bool = typer.Option(False, "--json", "-j", help="Output raw JSON instead of formatted tables"),
):
    """Display system-wide routing performance and cost savings analytics."""
    async def _analytics():
        await init_db()
        from app.analytics.service import get_system_analytics
        async with AsyncSessionLocal() as db:
            data = await get_system_analytics(db)
            
            def _render() -> None:
                console.print(Panel.fit(
                    f"[bold cyan]Total Routed Requests:[/bold cyan] {data['total_requests']}\n"
                    f"[bold green]Average Latency:[/bold green] {data['avg_latency_ms']}ms (Routing overhead: {data['avg_routing_latency_ms']}ms)\n"
                    f"[bold yellow]Total Cost:[/bold yellow] ${data['total_cost_usd']:.6f}\n"
                    f"[bold magenta]Cost Saved vs Baseline:[/bold magenta] ${data['savings']['cost_saved_usd']:.6f} ({data['savings']['savings_percentage']}%)\n"
                    f"[bold blue]Fallback Rate:[/bold blue] {data['fallback_rate_percent']}%\n",
                    title="MODEL ROUTER ANALYTICS OVERVIEW",
                    border_style="bright_blue",
                ))
                
            _render_output(json_output, data, _render)

    asyncio.run(_analytics())


@app.command()
def benchmark(
    dataset: str = typer.Option("gsm8k", "--dataset", "-d", help="Benchmark dataset: gsm8k, humaneval, mmlu, or custom JSON/JSONL file path"),
    limit: int = typer.Option(10, "--limit", "-n", help="Number of benchmark samples to evaluate"),
    policy: str = typer.Option("all", "--policy", "-p", help="Routing policy to evaluate ('all' or specific e.g. balanced, cost_optimized)"),
    baseline: str = typer.Option("gpt-6.2-astra", "--baseline", "-b", help="Baseline frontier model ID for comparison"),
    format: str = typer.Option("table", "--format", "-f", help="Output format: table, markdown, json"),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="File path to save results (Markdown or JSON)"),
    json_output: bool = typer.Option(False, "--json", "-j", help="Output raw JSON instead of formatted tables"),
):
    """Run automated routing benchmark and compute Cost-Accuracy Pareto Frontier."""
    from app.experiments.benchmark import benchmark_runner

    async def _run_benchmark():
        policies = None if policy == "all" else [policy]
        report = await benchmark_runner.run_benchmark(
            dataset_name=dataset,
            limit=limit,
            policies_to_test=policies,
            baseline_model=baseline,
        )

        def _generate_markdown() -> str:
            lines = [
                f"# Model Router Benchmark & Pareto Evaluation Report",
                f"**Dataset:** {report.dataset_name} | **Samples:** {report.sample_count} | **Baseline Model:** `{report.baseline_model}` | **Date:** {report.generated_at}\n",
                "| Candidate / Policy | Accuracy | Accuracy Retention | Latency (Avg / p95) | Cost / 1K Reqs | Cost Savings | Latency Reduction | Pareto Optimal |",
                "|---|---|---|---|---|---|---|---|",
            ]
            for c in report.candidates:
                ret_str = f"{c.accuracy_retention_percent:.1f}%"
                savings_str = f"{'+' if c.cost_savings_percent >= 0 else ''}{c.cost_savings_percent:.1f}%"
                lat_red_str = f"{'+' if c.latency_reduction_percent >= 0 else ''}{c.latency_reduction_percent:.1f}%"
                pareto_str = "**YES** (Frontier)" if c.is_pareto_optimal else "No (Dominated)"
                lines.append(
                    f"| `{c.name}` | {c.accuracy_percent:.1f}% | {ret_str} | {c.avg_latency_ms:.0f}ms / {c.p95_latency_ms:.0f}ms | ${c.avg_cost_per_1k_usd:.4f} | {savings_str} | {lat_red_str} | {pareto_str} |"
                )
            lines.append("\n```text\n" + report.ascii_graph + "\n```")
            return "\n".join(lines)

        def _render() -> None:
            console.print(Panel.fit(
                f"[bold cyan]Automated Routing Benchmark & Pareto Evaluator[/bold cyan]\n"
                f"Dataset: [bold yellow]{report.dataset_name}[/bold yellow] ({report.sample_count} samples) | Baseline: [bold green]{report.baseline_model}[/bold green]",
                border_style="bright_blue"
            ))

            table = Table(title="Benchmark Performance & Pareto Frontier", border_style="bright_blue")
            table.add_column("Candidate / Policy", style="cyan", no_wrap=True)
            table.add_column("Accuracy", style="green")
            table.add_column("Retention vs Baseline", style="magenta")
            table.add_column("Avg / p95 Latency", style="yellow")
            table.add_column("Cost / 1K Reqs", style="white")
            table.add_column("Cost Savings", style="green")
            table.add_column("Pareto Optimal", style="bold yellow")

            for c in report.candidates:
                savings_style = "green" if c.cost_savings_percent >= 0 else "red"
                savings_str = f"[{savings_style}]{'+' if c.cost_savings_percent >= 0 else ''}{c.cost_savings_percent:.1f}%[/{savings_style}]"
                pareto_tag = "[bold green][*] YES[/bold green]" if c.is_pareto_optimal else "[dim]No[/dim]"
                table.add_row(
                    c.name,
                    f"{c.accuracy_percent:.1f}%",
                    f"{c.accuracy_retention_percent:.1f}%",
                    f"{c.avg_latency_ms:.0f}ms / {c.p95_latency_ms:.0f}ms",
                    f"${c.avg_cost_per_1k_usd:.4f}",
                    savings_str,
                    pareto_tag,
                )

            console.print(table)
            console.print("\n" + report.ascii_graph + "\n")

        # Handle formatting and file export
        if json_output or format.lower() == "json":
            json_str = report.model_dump_json(indent=2)
            if output:
                with open(output, "w", encoding="utf-8") as f:
                    f.write(json_str)
                console.print(f"[bold green]Saved benchmark report to {output}[/bold green]")
            else:
                print(json_str)
        elif format.lower() == "markdown":
            md_str = _generate_markdown()
            if output:
                with open(output, "w", encoding="utf-8") as f:
                    f.write(md_str)
                console.print(f"[bold green]Saved markdown benchmark report to {output}[/bold green]")
            else:
                print(md_str)
        else:
            _render()
            if output:
                if output.endswith(".json"):
                    with open(output, "w", encoding="utf-8") as f:
                        f.write(report.model_dump_json(indent=2))
                else:
                    with open(output, "w", encoding="utf-8") as f:
                        f.write(_generate_markdown())
                console.print(f"[bold green]Saved benchmark report to {output}[/bold green]")

    asyncio.run(_run_benchmark())


@app.command(name="create-admin-key")
def create_admin_key(
    name: str = typer.Option("Bootstrap Admin Key", "--name", "-n", help="Human-readable name for the API key"),
    workspace: str = typer.Option("default", "--workspace", "-w", help="Workspace ID to bind the admin key to"),
    json_output: bool = typer.Option(False, "--json", "-j", help="Output raw JSON instead of formatted panel"),
):
    """Provision an administrator API key locally (e.g. bootstrap first admin key when AUTH_REQUIRED=True)."""
    import uuid
    from sqlalchemy import select
    from app.auth.security import generate_api_key
    from app.storage.database import AsyncSessionLocal, init_db
    from app.storage.models import ApiKeyRecord, WorkspaceRecord

    async def _provision():
        await init_db()
        async with AsyncSessionLocal() as session:
            ws_res = await session.execute(select(WorkspaceRecord).filter_by(id=workspace))
            if not ws_res.scalar_one_or_none():
                console.print(f"[bold red]Workspace '{workspace}' not found.[/bold red]")
                raise typer.Exit(code=1)

            raw_key, key_hash, key_prefix = generate_api_key()
            key_id = f"key_{uuid.uuid4().hex[:8]}"
            record = ApiKeyRecord(
                id=key_id,
                key_hash=key_hash,
                key_prefix=key_prefix,
                name=name,
                workspace_id=workspace,
                is_admin=True,
                is_active=True,
            )
            session.add(record)
            await session.commit()

            metadata = {
                "id": record.id,
                "name": record.name,
                "workspace_id": record.workspace_id,
                "is_admin": record.is_admin,
                "key_prefix": record.key_prefix,
            }

            if json_output:
                sys.stdout.write(json.dumps({**metadata, "key": raw_key}, indent=2) + "\n")
            else:
                console.print(Panel.fit(
                    f"[bold cyan]ID:[/bold cyan] {metadata['id']}\n"
                    f"[bold cyan]Workspace:[/bold cyan] {metadata['workspace_id']}\n"
                    f"[bold cyan]Role:[/bold cyan] Administrator\n"
                    f"[bold cyan]Prefix:[/bold cyan] {metadata['key_prefix']}",
                    title="ADMIN API KEY PROVISIONED",
                    border_style="green",
                ))
                sys.stdout.write(f"API Key (save now — shown once): {raw_key}\n")

    asyncio.run(_provision())


@app.command()
def ui(
    host: str = typer.Option("127.0.0.1", "--host", "-h", help="Host address to bind the web server"),
    port: int = typer.Option(8000, "--port", "-p", help="Port to run the Model Router Control Room on"),
    open_browser: bool = typer.Option(False, "--open-browser", help="Automatically open dashboard in default web browser"),
):
    """Launch the Model Router API Gateway & AI Traffic Control Room UI."""
    import uvicorn
    import webbrowser
    import threading
    import time

    url = f"http://{host}:{port}"
    message = (
        f"[bold cyan]Starting Model Router AI Traffic Control Room[/bold cyan]\n"
        f"Web Dashboard: [bold green]{url}[/bold green]\n"
        f"API Documentation: [bold green]{url}/docs[/bold green]"
    )
    console.print(Panel.fit(
        message,
        title="MODEL ROUTER UI LAUNCHER",
        border_style="cyan"
    ))

    if open_browser:
        def _open():
            time.sleep(1.2)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    from app.server import app as fastapi_app
    uvicorn.run(fastapi_app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    app()

