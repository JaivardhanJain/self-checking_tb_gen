"""Mutation scoring: what share of injected bugs does a testbench catch?

For each mutant:
  1. Differential run (golden vs mutant, generic random stimulus, see equiv.py):
       compile error -> `stillborn`  (not a valid bug, excluded)
       no difference -> `likely_equivalent` (no testbench could catch it, excluded)
       difference    -> a real bug, goes on to step 2
  2. Run the generated testbench against the mutant:
       anything but TB_PASS -> `killed`, TB_PASS -> `survived`

score = killed / (killed + survived)
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from . import sim
from .equiv import build_harness, paired_dut
from .mutate import Mutant, generate_mutants, sample_mutants
from .problems import Problem


@dataclass
class MutantResult:
    id: str
    op: str
    line: int
    description: str
    status: str            # stillborn | likely_equivalent | killed | survived
    tb_outcome: str = ""   # testbench outcome against this mutant
    tb_first_error: str = ""


@dataclass
class ProblemScore:
    problem: str
    mutants_total: int
    results: list[MutantResult] = field(default_factory=list)
    harness_ok: bool = True
    note: str = ""

    def count(self, status: str) -> int:
        return sum(r.status == status for r in self.results)

    @property
    def killed(self) -> int:
        return self.count("killed")

    @property
    def valid(self) -> int:
        return self.count("killed") + self.count("survived")

    @property
    def score(self) -> float | None:
        return self.killed / self.valid if self.valid else None

    def by_op(self) -> dict[str, tuple[int, int]]:
        out: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for r in self.results:
            if r.status in ("killed", "survived"):
                out[r.op][1] += 1
                out[r.op][0] += r.status == "killed"
        return {k: (v[0], v[1]) for k, v in out.items()}

    def to_json(self) -> dict:
        d = asdict(self)
        d.update(killed=self.killed, valid=self.valid, score=self.score,
                 counts=dict(Counter(r.status for r in self.results)))
        return d


class EquivCache:
    """Remembers differential-run verdicts across runs (they don't depend on the testbench)."""

    def __init__(self, path: Path | None):
        self.path = path
        self.data: dict[str, str] = {}
        if path and path.exists():
            self.data = json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def key(golden: str, mutant: str) -> str:
        return hashlib.sha256((golden + "\0" + mutant).encode()).hexdigest()[:24]

    def save(self) -> None:
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, indent=0, sort_keys=True), encoding="utf-8")


def classify_mutant(problem: Problem, harness: str, m: Mutant, simulate: Callable, cache: EquivCache) -> str:
    k = cache.key(problem.solution_src, m.src)
    if k in cache.data:
        return cache.data[k]
    res = simulate(harness, paired_dut(problem.solution_src, m.src))
    status = {sim.Outcome.COMPILE_ERROR: "stillborn",
              sim.Outcome.PASS: "likely_equivalent"}.get(res.outcome, "distinguishable")
    cache.data[k] = status
    return status


def score_testbench(
    problem: Problem,
    tb_src: str,
    *,
    max_mutants: int = 40,
    seed: int = 0,
    workers: int = 4,
    simulate: Callable[..., sim.SimResult] = sim.run,
    cache: EquivCache | None = None,
    log: Callable[[str], None] = print,
) -> ProblemScore:
    cache = cache or EquivCache(None)
    all_mutants = generate_mutants(problem.solution_src)
    mutants = sample_mutants(all_mutants, max_mutants, seed)
    out = ProblemScore(problem.name, len(all_mutants))

    harness = build_harness(problem.interface)
    sanity = simulate(harness, paired_dut(problem.solution_src, problem.solution_src))
    if not sanity.passed:
        # Golden vs golden should never differ. If it does (or doesn't compile), equivalence
        # can't be judged, so every mutant is treated as a real bug.
        out.harness_ok = False
        out.note = f"differential harness unusable ({sanity.outcome.value}): {sanity.errors[:1]}"
        log(f"[{problem.name}] warning: {out.note}")

    def one(m: Mutant) -> MutantResult:
        status = classify_mutant(problem, harness, m, simulate, cache) if out.harness_ok else "distinguishable"
        r = MutantResult(m.id, m.op, m.line, m.describe(), status)
        if status != "distinguishable":
            return r
        res = simulate(tb_src, m.src)
        r.tb_outcome = res.outcome.value
        r.status = "survived" if res.passed else "killed"
        if res.outcome is sim.Outcome.COMPILE_ERROR:
            r.status = "stillborn"   # mutant breaks compilation with the TB; not a fair test
        r.tb_first_error = res.errors[0][:200] if res.errors else ""
        return r

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        out.results = list(pool.map(one, mutants))
    cache.save()
    s = out.score
    log(f"[{problem.name}] {out.killed}/{out.valid} killed"
        + (f" ({s:.0%})" if s is not None else "")
        + f"; {out.count('likely_equivalent')} equivalent, {out.count('stillborn')} stillborn,"
          f" {len(mutants)} sampled of {len(all_mutants)}")
    return out
