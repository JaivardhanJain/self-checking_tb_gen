"""Run a testbench against a DUT with Icarus Verilog and classify the result.

Verdict protocol the generated testbench must follow (enforced by the prompt):
  * print `TB_PASS` once at the end if every check passed
  * print `TB_FAIL` (with details on preceding `ERROR:` lines) if any check failed
  * call $finish
Anything else (no verdict line, timeout, crash) is treated as a broken testbench.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

TB_TOP = "tb"


class Outcome(str, Enum):
    COMPILE_ERROR = "compile_error"   # iverilog rejected the sources
    TIMEOUT = "timeout"               # vvp ran past the wall-clock limit
    NO_VERDICT = "no_verdict"         # sim ended without TB_PASS / TB_FAIL
    FAIL = "fail"                     # testbench reported TB_FAIL
    PASS = "pass"                     # testbench reported TB_PASS


@dataclass
class SimResult:
    outcome: Outcome
    log: str
    errors: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.outcome is Outcome.PASS


_ERR_LINE = re.compile(r"^.*(\berror\b|\bunknown module\b|\bunable to bind\b|"
                       r"\bI give up\b|\bsorry:|\bTB_FAIL\b).*$", re.MULTILINE | re.IGNORECASE)


def _tool(name: str) -> str:
    """Locate an Icarus binary. IVERILOG_HOME may point at the install (bin/ inside)."""
    home = os.environ.get("IVERILOG_HOME")
    if home:
        for cand in (Path(home) / "bin" / name, Path(home) / name):
            for suffix in ("", ".exe"):
                p = cand.with_name(cand.name + suffix)
                if p.exists():
                    return str(p)
    found = shutil.which(name)
    if not found:
        raise FileNotFoundError(f"{name} not found on PATH (set IVERILOG_HOME to the Icarus install)")
    return found


def parse_log(log: str) -> list[str]:
    """Pull the lines that explain a failure, deduplicated, in order."""
    seen, out = set(), []
    for m in _ERR_LINE.finditer(log):
        line = m.group(0).strip()
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out


def classify_sim_output(stdout: str) -> Outcome:
    if re.search(r"^\s*TB_FAIL\b", stdout, re.MULTILINE):
        return Outcome.FAIL
    if re.search(r"^\s*TB_PASS\b", stdout, re.MULTILINE):
        # An ERROR: line alongside TB_PASS means the testbench's own bookkeeping is wrong.
        return Outcome.FAIL if re.search(r"^\s*ERROR:", stdout, re.MULTILINE) else Outcome.PASS
    return Outcome.NO_VERDICT


def run(tb_src: str, dut_src: str, *, timeout_s: float = 20.0, workdir: Path | None = None) -> SimResult:
    """Compile tb + dut with iverilog -g2012, run with vvp, return a classified result.

    With no workdir, a temporary directory is used and deleted afterwards.
    """
    if workdir is None:
        with tempfile.TemporaryDirectory(prefix="tbagent_", ignore_cleanup_errors=True) as tmp:
            return _run_in(Path(tmp), tb_src, dut_src, timeout_s)
    return _run_in(Path(workdir), tb_src, dut_src, timeout_s)


def _run_in(tmp: Path, tb_src: str, dut_src: str, timeout_s: float) -> SimResult:
    # Resolve: iverilog runs with cwd=tmp, so a relative -o path would be resolved twice.
    tmp = tmp.resolve()
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "tb.sv").write_text(tb_src, encoding="utf-8")
    (tmp / "dut.sv").write_text(dut_src, encoding="utf-8")
    out = tmp / "sim.vvp"

    try:
        comp = subprocess.run(
            [_tool("iverilog"), "-g2012", "-s", TB_TOP, "-o", str(out), "tb.sv", "dut.sv"],
            cwd=tmp, capture_output=True, text=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        return SimResult(Outcome.COMPILE_ERROR, "iverilog timed out", ["iverilog timed out (elaboration loop?)"])
    comp_log = (comp.stdout + comp.stderr).strip()
    if comp.returncode != 0:
        return SimResult(Outcome.COMPILE_ERROR, comp_log, parse_log(comp_log))

    try:
        sim = subprocess.run([_tool("vvp"), "-n", str(out)], cwd=tmp,
                             capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired as e:
        partial = (e.stdout or b"")
        partial = partial.decode(errors="replace") if isinstance(partial, bytes) else partial
        return SimResult(Outcome.TIMEOUT, partial[-4000:],
                         [f"simulation did not finish within {timeout_s:.0f}s wall clock "
                          "(missing $finish, or a clock with no stop condition?)"])
    sim_log = (sim.stdout + sim.stderr).strip()
    outcome = classify_sim_output(sim.stdout)
    return SimResult(outcome, sim_log, parse_log(sim_log))
