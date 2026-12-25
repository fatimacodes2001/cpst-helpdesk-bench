"""Command line entry point.

cpst-bench run     --config configs/nvidia.yaml --out runs/nvidia
cpst-bench judge   --config configs/nvidia.yaml --out runs/nvidia     runtime verifier over stored runs
cpst-bench report  --config configs/nvidia.yaml --out runs/nvidia     rebuild the report, no model calls
cpst-bench freeze  --out runs/nvidia                                  failed runs become regression cases
cpst-bench tasks                                                      list the tickets
"""

from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from .llm import load_dotenv
from .report import do_report
from .runner import do_judge, do_run, freeze_failures
from .tasks import ticket_set


def main() -> None:
    parser = argparse.ArgumentParser(prog="cpst-bench")
    parser.add_argument("command", choices=["run", "report", "tasks", "judge", "freeze"])
    parser.add_argument("--config", default="configs/nvidia.yaml")
    parser.add_argument("--out", default="runs/nvidia")
    parser.add_argument("--arms", help="comma separated subset of arms")
    parser.add_argument("--limit", type=int, help="only the first N tickets")
    parser.add_argument("--trials", type=int)
    parser.add_argument("--workers", type=int, help="parallel requests, overrides the config")
    parser.add_argument("--tickets", help="for `judge`: comma separated ticket ids to judge")
    parser.add_argument("--judgements", default="judgements.jsonl", help="for `judge`: file to write, to re-judge a subset without overwriting")
    parser.add_argument("--judge-inputs", type=int, choices=[1, 2], default=2, help="for `judge`: version of what the verifier is shown")
    parser.add_argument("--max-usd", type=float, default=30.0, help="stop starting new runs once model spend in this folder passes this")
    args = parser.parse_args()
    load_dotenv()
    cfg = yaml.safe_load(Path(args.config).read_text())
    if args.workers:
        cfg["workers"] = args.workers
    if args.command == "tasks":
        for t in ticket_set(cfg.get("tickets", "main")):
            print(f"{t.id} [{t.category}] {t.disposition:9} writes={len(t.expected)}  {t.note}")
    elif args.command == "freeze":
        dest = Path("tests/fixtures/recorded_failures.jsonl")
        print(f"{freeze_failures(Path(args.out), dest)} distinct failures written to {dest}")
    elif args.command == "judge":
        do_judge(
            cfg,
            Path(args.out),
            args.trials,
            args.max_usd,
            arms=args.arms.split(",") if args.arms else None,
            tickets=args.tickets.split(",") if args.tickets else None,
            name=args.judgements,
            inputs=args.judge_inputs,
        )
        write_reports(cfg, Path(args.out))
    elif args.command == "run":
        arms = args.arms.split(",") if args.arms else list(cfg["arms"])
        do_run(cfg, Path(args.out), arms, args.limit, args.trials or cfg["trials"], args.max_usd)
        write_reports(cfg, Path(args.out))
    else:
        write_reports(cfg, Path(args.out))


def write_reports(cfg: dict, out_dir: Path) -> None:
    """Write every report the config defines (one over all arms if it defines none) and print the first."""
    reports = cfg.get("reports") or {"REPORT.md": {}}
    for i, (name, spec) in enumerate(reports.items()):
        text = do_report(
            cfg, out_dir, only=spec.get("arms"), max_trials=spec.get("trials"), name=name, title=spec.get("title", "Results"), full=spec.get("full", True)
        )
        if i == 0:
            print(text)
        else:
            print(f"also wrote {out_dir / name}")


if __name__ == "__main__":
    main()
