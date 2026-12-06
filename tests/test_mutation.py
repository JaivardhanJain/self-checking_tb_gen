"""Offline tests for the bug injector, equivalence harness, scoring and report."""
import json
import shutil
from pathlib import Path

import pytest

from tbagent import sim
from tbagent.bench import render_report
from tbagent.equiv import build_harness, paired_dut, rename_modules
from tbagent.mutate import generate_mutants, sample_mutants
from tbagent.mutation import EquivCache, score_testbench
from tbagent.problems import Problem, extract_interface, parse_ports

FSM = """\
// comment with a & b and q <= d that must not be mutated
module top_module(input clk, input areset, input j, input k, output out);
    parameter OFF=0, ON=1;
    reg state, next_state;
    always @(*) begin
        case (state)
            OFF: next_state = j ? ON : OFF;
            ON:  next_state = k ? OFF : ON;
        endcase
    end
    always @(posedge clk, posedge areset) begin
        if (areset) state <= OFF;
        else state <= next_state;
    end
    assign out = (state == ON);
endmodule

module alt1(input a, input b, output y);
    assign y = a & b;   // never instantiated: must not be mutated
endmodule
"""


def _ops(src):
    return {(m.op, m.original.strip(), m.replacement.strip()) for m in generate_mutants(src)}


def test_fsm_mutants_cover_each_bug_class():
    ops = _ops(FSM)
    assert ("ternary_stuck", "j ? ON : OFF", "ON") in ops
    assert ("ternary_stuck", "j ? ON : OFF", "OFF") in ops
    assert ("case_item_drop", "next_state = k ? OFF : ON;", ";") in ops
    assert ("nb_to_blocking", "<=", "=") in ops
    assert ("cond_stuck", "areset", "1'b0") in ops
    assert ("async_to_sync", ", posedge areset", "") in ops
    assert ("clock_edge", "posedge", "negedge") in ops
    assert ("binary_op", "==", "!=") in ops
    assert ("constant", "1", "0") in ops


def test_nonblocking_assignment_is_not_treated_as_comparison():
    assert not any(op == "binary_op" and orig == "<=" for op, orig, _ in _ops(FSM))
    src = "module top_module(input [3:0] a, output reg y);\n always @(*) y = (a <= 4'd3);\nendmodule\n"
    assert ("binary_op", "<=", "<") in _ops(src)
    seq = ("module top_module(input clk, input [3:0] d, output reg [3:0] q);\n"
           " always @(posedge clk) begin\n  if (d[0]) q[3:0] <= d;\n  else q <= 0;\n end\nendmodule\n")
    assert not any(op == "binary_op" for op, *_ in _ops(seq))


def test_comments_and_unused_modules_untouched():
    for m in generate_mutants(FSM):
        assert m.src.splitlines()[0] == FSM.splitlines()[0]
        assert "assign y = a & b;" in m.src


def test_declaration_ranges_and_for_headers_skipped():
    src = ("module top_module(input [7:0] in, output reg [3:0] out);\n"
           " integer i;\n always @(*) begin\n  out = 0;\n"
           "  for (i = 0; i < 8; i = i + 1) out = out + in[i];\n end\nendmodule\n")
    ms = generate_mutants(src)
    assert all("for (i = 0; i < 8; i = i + 1)" in m.src for m in ms)
    assert all("input [7:0] in" in m.src for m in ms)
    assert any(m.op == "binary_op" and m.original == "+" for m in ms)


def test_reduction_and_xnor():
    src = "module top_module(input [3:0] a, input b, output p, output q);\n assign p = ^a;\n assign q = b ~^ a[0];\nendmodule\n"
    ops = _ops(src)
    assert ("reduction_op", "^", "~^") in ops
    assert ("binary_op", "~^", "^") in ops


def test_sample_is_stratified_and_deterministic():
    ms = generate_mutants(FSM)
    a, b = sample_mutants(ms, 6, seed=3), sample_mutants(ms, 6, seed=3)
    assert [m.id for m in a] == [m.id for m in b] and len(a) == 6
    assert len({m.op for m in a}) == 6


def test_parse_ports_ansi_shared_direction():
    ports = parse_ports("module top_module(input [2:0] a, b, input cin, output reg [3:0] s);")
    assert [(p.direction, p.name, p.width) for p in ports] == [
        ("input", "a", 3), ("input", "b", 3), ("input", "cin", 1), ("output", "s", 4)]


def test_harness_shapes():
    seq = build_harness(extract_interface(FSM))
    assert "top_module_golden G" in seq and "top_module_mut M" in seq
    assert "always #5 clk = ~clk;" in seq and "areset = 1;" in seq and "TB_PASS" in seq
    comb = build_harness("module top_module(input [2:0] a, input c, output y);")
    assert "for (i = 0; i < 16; i = i + 1)" in comb
    dut = paired_dut(FSM, FSM)
    assert "module top_module_golden" in dut and "module alt1_mut" in dut
    assert rename_modules("module fa(); endmodule\nmodule top_module(); fa u(); endmodule", "_x").count("fa_x") == 2


def _problem():
    return Problem("Fsm2", 120, Path("."), "spec", "", Path("fsm2.v"), FSM, extract_interface(FSM), [])


def test_scoring_with_fake_simulator(tmp_path):
    """Fake sim: every mutant counts as different from golden; the 'testbench' only kills
    mutants that removed a ternary."""
    def fake_run(tb, dut, workdir=None, **kw):
        if "top_module_golden" in dut:   # differential run
            plain = dut.replace("_golden", "").replace("_mut", "")
            equivalent = plain[: len(plain) // 2] == plain[len(plain) // 2:]
            return sim.SimResult(sim.Outcome.PASS if equivalent else sim.Outcome.FAIL, "", [])
        killed = dut.count("?") < FSM.count("?")   # a ternary was removed
        return sim.SimResult(sim.Outcome.FAIL if killed else sim.Outcome.PASS, "",
                             ["ERROR: x"] if killed else [])

    cache = EquivCache(tmp_path / "cache.json")
    sc = score_testbench(_problem(), "tb", max_mutants=100, workers=2, simulate=fake_run,
                         cache=cache, log=lambda s: None)
    assert sc.harness_ok
    by = {r.description: r.status for r in sc.results}
    assert all(v == "killed" for k, v in by.items() if "ternary_stuck" in k)
    assert any(v == "survived" for v in by.values())
    assert sc.valid == sc.killed + sc.count("survived") and 0 < sc.score < 1
    assert json.loads((tmp_path / "cache.json").read_text())
    rows = [{"problem": "Fsm2", "status": "scored",
             "gen": {"success": True, "attempts": 1, "usage": {"input_tokens": 1000, "output_tokens": 5000},
                     "reused": False},
             "score": sc.to_json()}]
    md = render_report({"meta": {"model": "claude-opus-5-5", "effort": "high", "retries": 3,
                                 "show_rtl": False, "max_mutants": 40, "finished": "now"},
                        "problems": rows})
    assert "Caught" in md and "ternary_stuck" in md and "Bugs the testbenches missed" in md


@pytest.mark.skipif(not (shutil.which("iverilog") or __import__("os").environ.get("IVERILOG_HOME")),
                    reason="Icarus Verilog not installed")
def test_differential_harness_with_icarus():
    p = _problem()
    harness = build_harness(p.interface)
    assert sim.run(harness, paired_dut(FSM, FSM)).passed, "golden vs golden must match"
    stuck = FSM.replace("j ? ON : OFF", "OFF")
    assert sim.run(harness, paired_dut(FSM, stuck)).outcome is sim.Outcome.FAIL


def test_casez_patterns_are_not_ternaries():
    src = ("module top_module(input [3:0] in, output reg [1:0] pos);\n always @(*) begin\n"
           "  casez (in)\n   4'b???1: pos = 2'd0;\n   4'b??10: pos = 2'd1;\n   default: pos = 2'd0;\n"
           "  endcase\n end\nendmodule\n")
    ms = generate_mutants(src)
    assert not any(m.op == "ternary_stuck" for m in ms)
    assert all("4'b???1" in m.src or m.op == "case_item_drop" for m in ms if m.line == 4)
