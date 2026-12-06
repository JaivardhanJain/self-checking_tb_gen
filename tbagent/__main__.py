"""CLI.

    python -m tbagent list  --repo ../hdlbits_solns
    python -m tbagent gen   --repo ../hdlbits_solns Fsm2 [--retries 3] [--show-rtl] [--model ...]
    python -m tbagent check --repo ../hdlbits_solns Fsm2 path/to/tb.sv   # run an existing TB
    python -m tbagent mutants --repo ../hdlbits_solns Fsm2                # list injected bugs
    python -m tbagent score --repo ../hdlbits_solns Fsm2 path/to/tb.sv    # mutation-score a TB
    python -m tbagent bench --repo ../hdlbits_solns [Problem ...]         # gen + score, report
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import sim
from .agent import generate_testbench
from .bench import DEFAULT_PROBLEMS, run_bench
from .mutate import generate_mutants
from .mutation import EquivCache, score_testbench
from .llm import DEFAULT_MODEL, TestbenchWriter
from .problems import all_problems, find_problem, load_problem


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tbagent")
    ap.add_argument("--repo", type=Path, default=Path("../hdlbits_solns"),
                    help="path to the hdlbits_solns checkout")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list problems and whether they can be simulated standalone")

    g = sub.add_parser("gen", help="generate a testbench for one problem")
    g.add_argument("problem", help="HDLBits name, e.g. Fsm2, or a path to the problem folder")
    g.add_argument("--retries", type=int, default=3)
    g.add_argument("--model", default=DEFAULT_MODEL)
    g.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    g.add_argument("--show-rtl", action="store_true",
                   help="also show Claude the solution source (off by default: black-box testing)")
    g.add_argument("--runs", type=Path, default=Path("runs"))

    c = sub.add_parser("check", help="run an existing testbench against a problem's solution")
    c.add_argument("problem")
    c.add_argument("testbench", type=Path)

    mu = sub.add_parser("mutants", help="list the bugs the injector would create for a problem")
    mu.add_argument("problem")

    s = sub.add_parser("score", help="mutation-score an existing testbench")
    s.add_argument("problem")
    s.add_argument("testbench", type=Path)
    s.add_argument("--max-mutants", type=int, default=40)
    s.add_argument("--workers", type=int, default=4)

    b = sub.add_parser("bench", help="generate and mutation-score testbenches for many problems")
    b.add_argument("problems", nargs="*", help=f"default: {len(DEFAULT_PROBLEMS)} built-in problems")
    b.add_argument("--retries", type=int, default=3)
    b.add_argument("--model", default=DEFAULT_MODEL)
    b.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    b.add_argument("--show-rtl", action="store_true")
    b.add_argument("--max-mutants", type=int, default=40)
    b.add_argument("--workers", type=int, default=4)
    b.add_argument("--reuse", type=Path, help="re-score testbenches from an earlier bench dir (no API calls)")
    b.add_argument("--runs", type=Path, default=Path("runs"))

    a = ap.parse_args(argv)

    if a.cmd == "bench":
        out = a.runs / "bench" / time.strftime("%Y%m%d-%H%M%S")
        run_bench(a.repo, a.problems or DEFAULT_PROBLEMS, out, model=a.model, effort=a.effort,
                  retries=a.retries, show_rtl=a.show_rtl, max_mutants=a.max_mutants,
                  workers=a.workers, reuse_dir=a.reuse)
        print(f"\nreport: {out / 'report.md'}")
        return 0

    if a.cmd == "list":
        for p in all_problems(a.repo):
            flag = "ok " if p.self_contained else "BB "
            extra = "" if p.self_contained else f"  (needs {', '.join(p.missing_modules)})"
            print(f"{flag}{p.number:>4}  {p.name}{extra}")
        return 0

    folder = Path(a.problem) if Path(a.problem).is_dir() else find_problem(a.repo, a.problem)
    problem = load_problem(folder)

    if a.cmd == "mutants":
        for m in generate_mutants(problem.solution_src):
            print(f"{m.id}  {m.describe()}")
        return 0

    if a.cmd == "score":
        sc = score_testbench(problem, a.testbench.read_text(encoding="utf-8"), max_mutants=a.max_mutants,
                             workers=a.workers, cache=EquivCache(Path("runs") / "equiv_cache.json"))
        for r in sc.results:
            print(f"{r.status:18} {r.description}")
        return 0

    if a.cmd == "check":
        res = sim.run(a.testbench.read_text(encoding="utf-8"), problem.solution_src)
        print(res.log)
        print(f"\n== {res.outcome.value} ==")
        return 0 if res.passed else 1

    run_dir = a.runs / problem.name / time.strftime("%Y%m%d-%H%M%S")
    writer = TestbenchWriter(model=a.model, effort=a.effort)
    result = generate_testbench(problem, writer=writer, max_retries=a.retries,
                                show_rtl=a.show_rtl, run_dir=run_dir)
    u = result.usage
    print(f"\n{'PASS' if result.success else 'GAVE UP'} after {len(result.attempts)} attempt(s); "
          f"{u['calls']} API calls, {u['input_tokens']} in / {u['output_tokens']} out tokens")
    print(f"artifacts: {run_dir}")
    return 0 if result.success else 1


if __name__ == "__main__":
    sys.exit(main())
