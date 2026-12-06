"""Differential check between the golden solution and a mutant.

Some mutants don't change behaviour (e.g. `<=` -> `=` on the only assignment in a block).
No testbench can kill those, so counting them would make every score look worse than it is.
We approximate equivalence with a generic random-stimulus harness that runs golden and mutant
side by side and compares every output twice per clock cycle. A mutant no difference is seen
for is labelled `likely_equivalent` and left out of the score's denominator.

This is a heuristic: a mutant that only misbehaves after a long specific input sequence can be
mislabelled equivalent. The report lists those mutants so they can be checked by hand.
"""
from __future__ import annotations

import re

from .problems import Port, parse_ports

_RESET_RE = re.compile(r"(?i)^a?(reset|rst)n?$|^a?(reset|rst)_?n$|^areset$|^aresetn$")
_CLOCK_NAMES = {"clk", "clock"}


def rename_modules(src: str, suffix: str) -> str:
    names = re.findall(r"\bmodule\s+(\w+)", re.sub(r"//[^\n]*|/\*.*?\*/", "", src, flags=re.DOTALL))
    for n in sorted(set(names), key=len, reverse=True):
        src = re.sub(rf"\b{n}\b", f"{n}{suffix}", src)
    return src


def _is_reset(p: Port) -> bool:
    return p.direction == "input" and p.width == 1 and bool(_RESET_RE.match(p.name))


def _active_low(p: Port) -> bool:
    return p.name.lower().endswith("n")


def build_harness(interface: str, cycles: int = 3000) -> str:
    """A `tb` module that instantiates top_module_golden and top_module_mut on shared inputs."""
    ports = parse_ports(interface)
    ins = [p for p in ports if p.direction == "input"]
    outs = [p for p in ports if p.direction != "input"]
    clk = next((p for p in ins if p.name.lower() in _CLOCK_NAMES and p.width == 1), None)
    resets = [p for p in ins if _is_reset(p)]
    data = [p for p in ins if p is not clk and p not in resets]

    def decl(p: Port, kind: str, prefix: str = "") -> str:
        rng = f"[{p.width - 1}:0] " if p.width > 1 else ""
        return f"    {kind} {rng}{prefix}{p.name};"

    def rand_expr(width: int) -> str:
        words = (width + 31) // 32
        return "{" + ", ".join(["$urandom"] * words) + "}" if words > 1 else "$urandom"

    lines = ["`timescale 1ns/1ps", "module tb;"]
    lines += [decl(p, "reg") for p in ins]
    lines += [decl(p, "wire", "g_") for p in outs] + [decl(p, "wire", "m_") for p in outs]
    conn = lambda pre: ", ".join(f".{p.name}({p.name if p.direction == 'input' else pre + p.name})"
                                 for p in ports)
    lines.append(f"    top_module_golden G ({conn('g_')});")
    lines.append(f"    top_module_mut M ({conn('m_')});")
    g_cat = "{" + ", ".join("g_" + p.name for p in outs) + "}"
    m_cat = "{" + ", ".join("m_" + p.name for p in outs) + "}"
    lines += [
        "    integer mism = 0, i;",
        "    task cmp; begin",
        f"        if ({g_cat} !== {m_cat}) begin",
        "            mism = mism + 1;",
        f'            if (mism <= 5) $display("ERROR: t=%0t golden=%h mutant=%h", $time, {g_cat}, {m_cat});',
        "        end",
        "    end endtask",
    ]
    drive = []
    for p in data:
        drive.append(f"            if ($urandom % 4 != 0) {p.name} = {rand_expr(p.width)};")
    for p in resets:
        on, off = ("1'b0", "1'b1") if _active_low(p) else ("1'b1", "1'b0")
        drive.append(f"            {p.name} = ($urandom % 32 == 0) ? {on} : {off};")
    init = [f"        {p.name} = 0;" for p in data]
    init += [f"        {p.name} = {'0' if _active_low(p) else '1'};" for p in resets]  # start in reset
    if clk:
        lines += [
            f"    initial {clk.name} = 0;",
            f"    always #5 {clk.name} = ~{clk.name};",
            "    initial begin",
            *init,
            f"        repeat (2) @(negedge {clk.name});",
            f"        for (i = 0; i < {cycles}; i = i + 1) begin",
            f"            @(negedge {clk.name}); cmp;",
            *drive,
            "            #1 cmp;",
            "            #3 cmp;",
            "        end",
        ]
    else:
        total = sum(p.width for p in ins)
        all_in = "{" + ", ".join(p.name for p in ins) + "}"
        if total <= 16:
            loop = [f"        for (i = 0; i < {1 << total}; i = i + 1) begin",
                    f"            {all_in} = i; #1 cmp;", "        end",
                    f"        for (i = 0; i < {1 << total}; i = i + 1) begin",
                    f"            {all_in} = {(1 << total) - 1} - i; #1 cmp;", "        end"]
        else:
            loop = [f"        for (i = 0; i < {cycles * 4}; i = i + 1) begin",
                    *[f"            {p.name} = {rand_expr(p.width)};" for p in ins],
                    "            #1 cmp;", "        end"]
        lines += ["    initial begin", *[f"        {p.name} = 0;" for p in ins], "        #1;", *loop]
    lines += [
        '        if (mism == 0) $display("TB_PASS"); else $display("TB_FAIL");',
        "        $finish;",
        "    end",
        "endmodule",
    ]
    return "\n".join(lines) + "\n"


def paired_dut(golden_src: str, mutant_src: str) -> str:
    return rename_modules(golden_src, "_golden") + "\n" + rename_modules(mutant_src, "_mut") + "\n"


def tb_dut(mutant_src: str) -> str:
    """The mutant as a drop-in top_module for the generated testbench."""
    return mutant_src
