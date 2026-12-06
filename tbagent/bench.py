"""Batch run: generate a testbench per problem, mutation-score it, write a report."""
from __future__ import annotations

import json
import time
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from . import sim
from .agent import generate_testbench
from .equiv import build_harness, paired_dut
from .llm import TestbenchWriter
from .mutation import EquivCache, ProblemScore, score_testbench
from .problems import Problem, find_problem, load_problem

# A spread across the HDLBits categories, weighted toward sequential logic where testbenches
# are hardest to get right. All are self-contained (no HDLBits black-box submodules).
DEFAULT_PROBLEMS = [
    # combinational
    "Gates", "7458", "Vectorgates", "Conditional", "Always_casez", "Popcount3", "Adder3",
    "Exams_ece241_2014_q1c", "Mux256to1v", "Kmap2", "Thermostat", "Mt2015_eq2",
    # flip-flops, counters, shift registers
    "Dff8ar", "Edgedetect", "Edgecapture", "Dualedge", "Count10", "Countbcd", "Count_clock",
    "Shift18", "Lfsr5",
    # FSMs
    "Fsm2", "Fsm3", "Fsm3onehot", "Exams_ece241_2013_q4", "Fsm_onehot", "Fsm_ps2", "Fsm_serial",
]

# USD per million tokens, for the cost estimate in the report (claude-opus-5-5 list price).
PRICE = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}


def golden_compiles(problem: Problem, simulate=sim.run) -> tuple[bool, str]:
    res = simulate(build_harness(problem.interface), paired_dut(problem.solution_src, problem.solution_src))
    if res.outcome is sim.Outcome.COMPILE_ERROR:
        return False, (res.errors[:1] or [res.log[:200]])[0]
    return True, ""


def run_bench(
    repo: Path,
    names: list[str],
    out_dir: Path,
    *,
    model: str,
    effort: str = "high",
    retries: int = 3,
    show_rtl: bool = False,
    max_mutants: int = 40,
    workers: int = 4,
    reuse_dir: Path | None = None,
    log: Callable[[str], None] = print,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {"model": model, "effort": effort, "retries": retries, "show_rtl": show_rtl,
            "max_mutants": max_mutants, "reuse_dir": str(reuse_dir) if reuse_dir else None,
            "finished": None}
    cache = EquivCache(out_dir.parent / "equiv_cache.json")
    rows = []
    for name in names:
        row: dict = {"problem": name}
        rows.append(row)
        try:
            problem = load_problem(find_problem(repo, name))
        except (FileNotFoundError, ValueError) as e:
            row["status"] = f"skipped: {e}"
            log(f"[{name}] skipped: {e}")
            continue
        if not problem.self_contained:
            row["status"] = f"skipped: needs {problem.missing_modules}"
            continue
        ok, why = golden_compiles(problem)
        if not ok:
            row["status"] = f"skipped: solution doesn't compile in Icarus ({why})"
            log(f"[{name}] {row['status']}")
            continue

        pdir = out_dir / problem.name
        reused = reuse_dir and (reuse_dir / problem.name / "tb_final.sv").exists()
        if reused:
            tb = (reuse_dir / problem.name / "tb_final.sv").read_text(encoding="utf-8")
            prev = json.loads((reuse_dir / problem.name / "summary.json").read_text(encoding="utf-8"))
            gen = {k: prev[k] for k in ("success", "attempts", "usage", "model")}
            if gen["success"]:
                gen["success"] = sim.run(tb, problem.solution_src).passed
        else:
            writer = TestbenchWriter(model=model, effort=effort)
            try:
                r = generate_testbench(problem, writer=writer, max_retries=retries,
                                       show_rtl=show_rtl, run_dir=pdir, log=log)
            except Exception as e:  # API errors, refusals: record and move on
                row["status"] = f"generation error: {type(e).__name__}: {e}"
                log(f"[{name}] {row['status']}")
                continue
            tb = r.testbench
            gen = {"success": r.success, "attempts": [asdict(a) for a in r.attempts],
                   "usage": r.usage, "model": r.model}
        row["gen"] = {"success": gen["success"], "attempts": len(gen["attempts"]),
                      "usage": gen["usage"], "reused": bool(reused)}
        if not gen["success"]:
            row["status"] = "no passing testbench"
            continue
        sc = score_testbench(problem, tb, max_mutants=max_mutants, workers=workers, cache=cache, log=log)
        row["status"] = "scored"
        row["score"] = sc.to_json()
        (out_dir / "results.json").write_text(json.dumps({"meta": meta, "problems": rows}, indent=2),
                                              encoding="utf-8")

    meta["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    result = {"meta": meta, "problems": rows}
    (out_dir / "results.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    (out_dir / "report.md").write_text(render_report(result), encoding="utf-8")
    return result


def render_report(result: dict) -> str:
    meta, rows = result["meta"], result["problems"]
    scored = [r for r in rows if r.get("status") == "scored"]
    attempted = [r for r in rows if "gen" in r or r.get("status", "").startswith("generation error")]
    gen_ok = [r for r in rows if r.get("gen", {}).get("success")]
    first_try = [r for r in gen_ok if r["gen"]["attempts"] == 1]
    killed = sum(r["score"]["killed"] for r in scored)
    valid = sum(r["score"]["valid"] for r in scored)
    per_problem = [r["score"]["score"] for r in scored if r["score"]["score"] is not None]
    tin = sum(r["gen"]["usage"].get("input_tokens", 0) for r in rows if "gen" in r and not r["gen"]["reused"])
    tout = sum(r["gen"]["usage"].get("output_tokens", 0) for r in rows if "gen" in r and not r["gen"]["reused"])
    pin, pout = PRICE.get(meta["model"], (0, 0))
    cost = tin / 1e6 * pin + tout / 1e6 * pout

    L = [f"# Mutation score report", "",
         f"Model `{meta['model']}` (effort {meta['effort']}), up to {meta['retries']} fix retries, "
         f"RTL {'shown' if meta['show_rtl'] else 'hidden'} from the model, "
         f"up to {meta['max_mutants']} mutants per problem. Finished {meta['finished']}.", ""]
    if valid:
        L += [f"**Caught {killed} of {valid} injected bugs ({killed / valid:.1%}) across "
              f"{len(scored)} HDLBits problems.** Mean per-problem score "
              f"{sum(per_problem) / len(per_problem):.1%}.", ""]
    L += [f"- Testbench generation: {len(gen_ok)}/{len(attempted)} problems got a testbench that "
          f"passes on the correct solution ({len(first_try)} on the first attempt).",
          f"- Tokens: {tin:,} in / {tout:,} out" + (f", about ${cost:.2f}" if pin else "") + ".",
          ""]

    L += ["## Per problem", "",
          "| Problem | Attempts | Mutants (sampled/total) | Equivalent | Stillborn | Killed / valid | Score |",
          "|---|---:|---:|---:|---:|---:|---:|"]
    for r in rows:
        if r.get("status") != "scored":
            L.append(f"| {r['problem']} | {r.get('gen', {}).get('attempts', '–')} | – | – | – | – | "
                     f"{r.get('status', '')} |")
            continue
        s = r["score"]
        c = s["counts"]
        sampled = len(s["results"])
        L.append(f"| {r['problem']} | {r['gen']['attempts']} | {sampled}/{s['mutants_total']} | "
                 f"{c.get('likely_equivalent', 0)} | {c.get('stillborn', 0)} | {s['killed']}/{s['valid']} | "
                 + (f"{s['score']:.0%}" if s["score"] is not None else "–") + " |")

    ops: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in scored:
        for m in r["score"]["results"]:
            if m["status"] in ("killed", "survived"):
                ops[m["op"]][1] += 1
                ops[m["op"]][0] += m["status"] == "killed"
    L += ["", "## Per bug type", "", "| Mutation operator | Killed / valid | Score |", "|---|---:|---:|"]
    for op, (k, v) in sorted(ops.items(), key=lambda kv: kv[1][0] / kv[1][1] if kv[1][1] else 1):
        L.append(f"| {op} | {k}/{v} | {k / v:.0%} |")

    L += ["", "## Bugs the testbenches missed", "",
          "Each of these changes behaviour (the differential check saw a difference), yet the "
          "generated testbench still printed TB_PASS.", ""]
    any_surv = False
    for r in scored:
        for m in r["score"]["results"]:
            if m["status"] == "survived":
                any_surv = True
                L.append(f"- **{r['problem']}**: {m['description']}")
    if not any_surv:
        L.append("None.")
    L += ["", "## Notes", "",
          "- *Equivalent* mutants showed no output difference against the correct solution under "
          "3,000 cycles of random stimulus (or exhaustive inputs for small combinational designs). "
          "They're excluded from the score, since no testbench can catch them. A mutant that only "
          "misbehaves after a long, specific input sequence could be mislabelled here.",
          "- *Stillborn* mutants don't compile and are excluded."]
    return "\n".join(L) + "\n"
