"""Load HDLBits problems (spec + known-correct solution) from an hdlbits_solns checkout.

Layout assumed (see hdlbits_solns/CLAUDE.md):
    <category>/<NN. ProblemName>/README.md   -- "## Problem summary" is the spec
    <category>/<NN. ProblemName>/<name>.v     -- solution containing `module top_module`
Some folders also hold alt1.v / alt2.v with alternative implementations; we use the
file that defines `top_module`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_MODULE_RE = re.compile(r"^\s*module\s+(\w+)", re.MULTILINE)
_INSTANCE_RE = re.compile(r"^\s*(\w+)\s+(?:#\s*\(.*?\)\s*)?(\w+)\s*\(", re.MULTILINE | re.DOTALL)
_VERILOG_KEYWORDS = {
    "module", "input", "output", "inout", "wire", "reg", "logic", "assign", "always",
    "always_comb", "always_ff", "always_latch", "if", "else", "case", "casez", "casex",
    "for", "begin", "end", "initial", "function", "task", "integer", "genvar", "generate",
    "parameter", "localparam", "return", "while", "repeat", "and", "or", "not", "nand",
    "nor", "xor", "xnor", "buf", "posedge", "negedge", "default", "endcase",
}
_GATE_PRIMITIVES = {"and", "or", "not", "nand", "nor", "xor", "xnor", "buf"}


@dataclass
class Problem:
    name: str            # e.g. "Fsm2"
    number: int          # HDLBits order number from the folder name
    folder: Path
    spec: str            # plain-English spec (README "Problem summary")
    hdlbits_url: str
    solution_path: Path
    solution_src: str
    interface: str       # the `module top_module (...);` header, comments stripped
    missing_modules: list[str]  # modules instantiated but not defined (HDLBits black boxes)

    @property
    def self_contained(self) -> bool:
        return not self.missing_modules


def _strip_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", "", src)


def extract_interface(src: str) -> str:
    """Return the `module top_module ... );` header with comments removed."""
    clean = _strip_comments(src)
    m = re.search(r"module\s+top_module\b.*?\)\s*;", clean, flags=re.DOTALL)
    if not m:
        raise ValueError("no `module top_module (...);` header found")
    header = m.group(0)
    # Non-ANSI style: port directions declared in the body. Pull them in too.
    if not re.search(r"\b(input|output|inout)\b", header):
        body_end = clean.find("endmodule", m.end())
        body = clean[m.end(): body_end if body_end != -1 else None]
        decls = re.findall(r"^\s*(?:input|output|inout)\b[^;]*;", body, flags=re.MULTILINE)
        header = header + "\n" + "\n".join(d.strip() for d in decls)
    return re.sub(r"\n\s*\n+", "\n", header).strip()


def find_missing_modules(src: str) -> list[str]:
    clean = _strip_comments(src)
    defined = set(_MODULE_RE.findall(clean))
    used = set()
    for mod, _inst in _INSTANCE_RE.findall(clean):
        if mod in _VERILOG_KEYWORDS or mod in _GATE_PRIMITIVES:
            continue
        used.add(mod)
    return sorted(used - defined)


def extract_spec(readme: str) -> str:
    m = re.search(r"^##\s*Problem summary\s*\n(.*?)(?=^##\s)", readme, flags=re.DOTALL | re.MULTILINE)
    if not m:
        raise ValueError("README has no '## Problem summary' section")
    return m.group(1).strip()


def load_problem(folder: Path) -> Problem:
    folder = Path(folder)
    m = re.match(r"(\d+)\.\s*(.+)", folder.name)
    if not m:
        raise ValueError(f"folder name doesn't look like 'NN. Name': {folder.name}")
    number, name = int(m.group(1)), m.group(2).strip()
    readme = (folder / "README.md").read_text(encoding="utf-8")
    url_m = re.search(r"https://hdlbits\.01xz\.net/wiki/\S+", readme)
    candidates = sorted(folder.glob("*.v"), key=lambda p: (p.name.startswith("alt"), p.name))
    for path in candidates:
        src = path.read_text(encoding="utf-8")
        if re.search(r"\bmodule\s+top_module\b", src):
            break
    else:
        raise ValueError(f"no .v file defining top_module in {folder}")
    return Problem(
        name=name,
        number=number,
        folder=folder,
        spec=extract_spec(readme),
        hdlbits_url=url_m.group(0) if url_m else "",
        solution_path=path,
        solution_src=src,
        interface=extract_interface(src),
        missing_modules=find_missing_modules(src),
    )


def find_problem(repo: Path, name: str) -> Path:
    """Find a problem folder by HDLBits name (case-insensitive), e.g. 'Fsm2'."""
    hits = [p for p in Path(repo).rglob("*") if p.is_dir()
            and re.match(r"\d+\.\s*", p.name)
            and re.sub(r"^\d+\.\s*", "", p.name).lower() == name.lower()]
    if not hits:
        raise FileNotFoundError(f"no problem folder named {name!r} under {repo}")
    return hits[0]


def all_problems(repo: Path) -> list[Problem]:
    out = []
    for readme in Path(repo).rglob("README.md"):
        if re.match(r"\d+\.\s*", readme.parent.name):
            try:
                out.append(load_problem(readme.parent))
            except ValueError:
                continue
    return sorted(out, key=lambda p: p.number)


@dataclass
class Port:
    direction: str   # input / output / inout
    name: str
    width: int


def _eval_width(rng: str | None) -> int:
    if not rng:
        return 1
    hi, lo = rng.split(":", 1)
    try:
        return abs(int(eval(hi, {"__builtins__": {}})) - int(eval(lo, {"__builtins__": {}}))) + 1
    except Exception as e:  # parameterised widths aren't used in HDLBits top modules
        raise ValueError(f"can't evaluate port range [{rng}]") from e


def parse_ports(interface: str) -> list[Port]:
    """Parse port directions/widths from the header returned by extract_interface().

    Handles ANSI lists where a direction carries over (`input [7:0] a, b`) and the non-ANSI
    form where directions are declared in the body.
    """
    text = re.sub(r"\s+", " ", interface)
    m = re.search(r"module\s+top_module\s*(?:#\s*\(.*?\)\s*)?\((.*?)\)\s*;", text)
    if not m:
        raise ValueError("can't find port list")
    ansi = re.search(r"\b(input|output|inout)\b", m.group(1))
    decl_text = m.group(1) if ansi else text[m.end():]
    items = re.split(r"[,;]", decl_text)
    ports: list[Port] = []
    direction, rng = None, None
    for item in items:
        item = item.strip()
        if not item:
            continue
        d = re.match(r"(input|output|inout)\b\s*(.*)", item)
        if d:
            direction, rest = d.group(1), d.group(2)
            rest = re.sub(r"^(wire|reg|logic|signed|unsigned)\s+", "", rest)
            rest = re.sub(r"^(signed|unsigned)\s+", "", rest)
            r = re.match(r"\[([^\]]+)\]\s*(.*)", rest)
            rng, rest = (r.group(1), r.group(2)) if r else (None, rest)
        else:
            rest = item
        name = re.match(r"(\w+)", rest.strip())
        if direction and name:
            ports.append(Port(direction, name.group(1), _eval_width(rng)))
    if not ports:
        raise ValueError("no ports parsed")
    return ports
