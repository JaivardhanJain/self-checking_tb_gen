"""The generate -> compile -> simulate -> parse -> retry loop."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from . import sim
from .llm import TestbenchWriter
from .problems import Problem


@dataclass
class Attempt:
    index: int
    outcome: str
    errors: list[str]
    plan: str
    seconds: float


@dataclass
class AgentResult:
    problem: str
    success: bool
    testbench: str
    attempts: list[Attempt] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    model: str = ""

    @property
    def retries_used(self) -> int:
        return max(0, len(self.attempts) - 1)


SimFn = Callable[..., sim.SimResult]


def generate_testbench(
    problem: Problem,
    *,
    writer: TestbenchWriter | None = None,
    max_retries: int = 3,
    show_rtl: bool = False,
    run_dir: Path | None = None,
    simulate: SimFn = sim.run,
    log: Callable[[str], None] = print,
) -> AgentResult:
    """Draft a testbench for `problem`, then repair it until it passes on the golden solution.

    The golden solution is assumed correct, so any failure against it is the testbench's fault.
    """
    if not problem.self_contained:
        raise ValueError(f"{problem.name} instantiates black-box modules {problem.missing_modules} "
                         "that aren't in the repo; it can't be simulated standalone.")
    writer = writer or TestbenchWriter()
    result = AgentResult(problem=problem.name, success=False, testbench="", model=writer.model)
    rtl = problem.solution_src if show_rtl else None

    draft = writer.draft(problem.name, problem.spec, problem.interface, rtl)
    for i in range(max_retries + 1):
        t0 = time.monotonic()
        attempt_dir = (run_dir / f"attempt_{i}") if run_dir else None
        res = simulate(draft.testbench, problem.solution_src, workdir=attempt_dir)
        dt = time.monotonic() - t0
        result.attempts.append(Attempt(i, res.outcome.value, res.errors[:30], draft.plan, round(dt, 2)))
        result.testbench = draft.testbench
        if attempt_dir:
            attempt_dir.mkdir(parents=True, exist_ok=True)
            (attempt_dir / "sim.log").write_text(res.log, encoding="utf-8")
        log(f"[{problem.name}] attempt {i}: {res.outcome.value}"
            + (f" ({res.errors[0][:100]})" if res.errors and not res.passed else ""))
        if res.passed:
            result.success = True
            break
        if i == max_retries:
            break
        draft = writer.fix(res.outcome.value, res.errors, res.log)

    result.usage = asdict(writer.usage)
    if run_dir:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "tb_final.sv").write_text(result.testbench, encoding="utf-8")
        summary = {**asdict(result), "attempts": [asdict(a) for a in result.attempts]}
        (run_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return result
