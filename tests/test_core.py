"""Offline tests: no simulator and no API key needed."""
from pathlib import Path
import os
import pytest

from tbagent import sim
from tbagent.agent import generate_testbench
from tbagent.llm import TestbenchDraft, feedback_prompt, initial_prompt
from tbagent.problems import extract_interface, extract_spec, find_missing_modules, load_problem, Problem

HDLBITS = Path(os.environ.get("HDLBITS_REPO", Path(__file__).resolve().parents[2] / "hdlbits_solns"))


def test_classify_verdicts():
    assert sim.classify_sim_output("foo\nTB_PASS\n") is sim.Outcome.PASS
    assert sim.classify_sim_output("ERROR: x\nTB_FAIL\n") is sim.Outcome.FAIL
    assert sim.classify_sim_output("ERROR: x\nTB_PASS\n") is sim.Outcome.FAIL
    assert sim.classify_sim_output("done\n") is sim.Outcome.NO_VERDICT
    assert sim.classify_sim_output("checking TB_PASS soon\n") is sim.Outcome.NO_VERDICT


def test_parse_log_picks_error_lines():
    log = ("tb.sv:12: syntax error\ntb.sv:12: error: Invalid module item.\nok line\n"
           "ERROR: t=5 expected 1 got 0\nTB_FAIL\n")
    errs = sim.parse_log(log)
    assert errs[0] == "tb.sv:12: syntax error"
    assert "ERROR: t=5 expected 1 got 0" in errs
    assert "ok line" not in errs


def test_extract_interface_ansi_and_non_ansi():
    ansi = "// hi\nmodule top_module (\n input a, // c\n output b);\n assign b=a;\nendmodule"
    assert extract_interface(ansi) == "module top_module (\n input a, \n output b);"
    old = "module top_module(a, b);\n input a;\n output reg b;\n always @* b=a;\nendmodule"
    iface = extract_interface(old)
    assert "input a;" in iface and "output reg b;" in iface


def test_missing_modules():
    src = ("module top_module(input a, output b);\n  add16 u0(.a(a));\n  fa f(a, b);\n"
           "  and g(b, a, a);\nendmodule\nmodule fa(input a, output b);\nendmodule\n")
    assert find_missing_modules(src) == ["add16"]


def test_extract_spec():
    readme = "# X\n\n## Problem summary\n\nDo the thing.\n\n## Approach\nstuff"
    assert extract_spec(readme) == "Do the thing."


@pytest.mark.skipif(not HDLBITS.exists(), reason="hdlbits_solns checkout not found")
def test_loads_real_problem():
    from tbagent.problems import find_problem
    p = load_problem(find_problem(HDLBITS, "Fsm2"))
    assert p.self_contained and "areset" in p.interface and "OFF" in p.spec


class FakeWriter:
    model = "fake"
    def __init__(self, tbs):
        self.tbs, self.calls = list(tbs), []
        from tbagent.llm import Usage
        self.usage = Usage()
    def draft(self, *a, **k):
        self.calls.append(("draft", a)); return TestbenchDraft(plan="p", testbench=self.tbs.pop(0))
    def fix(self, outcome, errors, log):
        self.calls.append(("fix", outcome)); return TestbenchDraft(plan="p", testbench=self.tbs.pop(0))


def _problem(missing=()):
    return Problem("X", 1, Path("."), "spec", "", Path("x.v"), "module top_module(); endmodule",
                   "module top_module();", list(missing))


def _fake_sim(script):
    outcomes = iter(script)
    def run(tb, dut, workdir=None):
        o = next(outcomes)
        return sim.SimResult(o, f"log for {tb}", ["err"] if o is not sim.Outcome.PASS else [])
    return run


def test_loop_retries_then_passes(tmp_path):
    w = FakeWriter(["tb0", "tb1", "tb2"])
    r = generate_testbench(_problem(), writer=w, simulate=_fake_sim(
        [sim.Outcome.COMPILE_ERROR, sim.Outcome.FAIL, sim.Outcome.PASS]), run_dir=tmp_path, log=lambda s: None)
    assert r.success and r.testbench == "tb2" and r.retries_used == 2
    assert [c[1] if c[0] == "fix" else "draft" for c in w.calls] == ["draft", "compile_error", "fail"]
    assert (tmp_path / "summary.json").exists() and (tmp_path / "attempt_0" / "sim.log").exists()


def test_loop_gives_up_after_cap():
    w = FakeWriter([f"tb{i}" for i in range(10)])
    r = generate_testbench(_problem(), writer=w, max_retries=3,
                           simulate=_fake_sim([sim.Outcome.FAIL] * 10), log=lambda s: None)
    assert not r.success and len(r.attempts) == 4 and len(w.calls) == 4


def test_black_box_problem_rejected():
    with pytest.raises(ValueError):
        generate_testbench(_problem(["add16"]), writer=FakeWriter([]), log=lambda s: None)


def test_prompts_hide_rtl_by_default():
    assert "black box" in initial_prompt("X", "spec", "module top_module();", None)
    assert "assign" in initial_prompt("X", "spec", "iface", "assign y = a;")
    assert "known-correct" in feedback_prompt("fail", ["ERROR: x"], "log")


def test_run_with_relative_workdir_uses_absolute_paths(tmp_path, monkeypatch):
    """Regression: gen passes a relative run dir; iverilog runs with cwd=workdir, so the
    -o path must be absolute or it resolves to workdir/workdir/sim.vvp."""
    calls = []

    class Done:
        returncode, stdout, stderr = 0, "TB_PASS\n", ""

    def fake_run(cmd, cwd=None, **kw):
        calls.append((cmd, Path(cwd)))
        return Done()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sim, "_tool", lambda name: name)
    monkeypatch.setattr(sim.subprocess, "run", fake_run)
    res = sim.run("module tb; endmodule", "module top_module; endmodule", workdir=Path("runs/x/attempt_0"))
    assert res.passed
    iverilog_cmd, cwd = calls[0]
    out = Path(iverilog_cmd[iverilog_cmd.index("-o") + 1])
    assert out.is_absolute() and cwd.is_absolute()
    assert out == tmp_path / "runs/x/attempt_0/sim.vvp"
    assert Path(calls[1][0][-1]) == out
