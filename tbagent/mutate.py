"""Text-substitution bug injector for HDLBits solutions.

Every mutant changes exactly one site in the source. Sites inside comments and strings, inside
modules that top_module never instantiates (alt1/alt2 variants), inside `for (...)` headers
(loop-bound edits can hang elaboration) and inside declaration ranges (`[7:0]`) are skipped.

Operators (the `op` field), roughly in the order a reviewer would care about them:
  binary_op       & <-> |, ^ -> |, + <-> -, == <-> !=, < <-> <=, > <-> >=, && <-> ||, << <-> >>
  reduction_op    unary &x <-> |x
  negation_drop   ~x -> x, !x -> x
  constant        flip the LSB of a sized literal (4'd9 -> 4'd8), n -> n+1 / n-1 for bare integers
  index           in[7] -> in[6]: off-by-one bit select
  cond_stuck      if (c) -> if (1'b1) and if (1'b0)
  ternary_stuck   c ? a : b -> a, and -> b (a dropped or forced FSM transition)
  case_item_drop  `S: stmt;` -> `S: ;` (an FSM state forgets its transition)
  nb_to_blocking  `q <= d;` -> `q = d;` in a clocked block
  blocking_to_nb  `x = d;` -> `x <= d;` in a clocked block
  clock_edge      posedge clk -> negedge clk
  async_to_sync   drop `posedge areset` from a sensitivity list
"""
from __future__ import annotations

import random
import re
from collections import defaultdict
from dataclasses import dataclass

_BINARY_SWAP = {
    "&": "|", "|": "&", "^": "|", "+": "-", "-": "+",
    "==": "!=", "!=": "==", "===": "!==", "!==": "===",
    "<": "<=", "<=": "<", ">": ">=", ">=": ">",
    "&&": "||", "||": "&&", "<<": ">>", ">>": "<<",
    "~^": "^", "^~": "^", "~&": "&", "~|": "|",
}
_REDUCTION_SWAP = {"&": "|", "|": "&", "^": "~^", "~&": "~|", "~|": "~&", "~^": "^", "^~": "^"}
_OP_RE = re.compile(r"===|!==|==|!=|<=|>=|<<|>>|&&|\|\||~\^|\^~|~&|~\||[&|^+\-<>]")
_DECL_LINE = re.compile(r"^\s*(input|output|inout|wire|reg|logic|integer|parameter|localparam|genvar)\b")


@dataclass
class Mutant:
    id: str
    op: str
    line: int
    original: str      # text that was replaced
    replacement: str
    src: str

    def describe(self) -> str:
        return f"{self.op} @ line {self.line}: `{self.original.strip()}` -> `{self.replacement.strip()}`"


# ---------------------------------------------------------------- source structure helpers

def _masked(src: str) -> str:
    """Same length as src, with comments and string literals blanked out."""
    out = list(src)
    for m in re.finditer(r"/\*.*?\*/|//[^\n]*|\"(?:\\.|[^\"\\])*\"", src, flags=re.DOTALL):
        for i in range(m.start(), m.end()):
            if out[i] != "\n":
                out[i] = " "
    return "".join(out)


def _module_spans(masked: str) -> dict[str, tuple[int, int]]:
    spans = {}
    for m in re.finditer(r"\bmodule\s+(\w+)", masked):
        end = masked.find("endmodule", m.end())
        spans[m.group(1)] = (m.start(), len(masked) if end == -1 else end)
    return spans


def _reachable_spans(masked: str) -> list[tuple[int, int]]:
    spans = _module_spans(masked)
    seen, todo = set(), ["top_module"]
    while todo:
        name = todo.pop()
        if name in seen or name not in spans:
            continue
        seen.add(name)
        s, e = spans[name]
        for other in spans:
            if other != name and re.search(rf"^\s*{other}\s+(?:#\s*\(.*?\)\s*)?\w+\s*\(",
                                           masked[s:e], flags=re.MULTILINE | re.DOTALL):
                todo.append(other)
    return [spans[n] for n in seen]


def _paren_end(text: str, open_idx: int) -> int:
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] in "([{":
            depth += 1
        elif text[i] in ")]}":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _excluded_ranges(masked: str) -> list[tuple[int, int]]:
    """for-loop headers and bracketed ranges on declaration lines."""
    out = []
    for m in re.finditer(r"\bfor\s*\(", masked):
        end = _paren_end(masked, m.end() - 1)
        out.append((m.start(), end + 1 if end != -1 else len(masked)))
    for b in re.finditer(r"\[[^\]]*\]", masked):
        line_start = masked.rfind("\n", 0, b.start()) + 1
        prefix = masked[line_start: b.start()]
        if re.search(r"\b(input|output|inout|wire|reg|logic|integer|parameter|localparam|genvar)"
                     r"(\s+(wire|reg|logic|signed|unsigned))*\s*$", prefix):
            out.append((b.start(), b.end()))
    # `#(...)` parameter overrides and `#delay`s
    for m in re.finditer(r"#\s*(\(|\d+)", masked):
        if m.group(1) == "(":
            end = _paren_end(masked, m.end() - 1)
            out.append((m.start(), end + 1))
        else:
            out.append((m.start(), m.end()))
    return out


def _always_blocks(masked: str) -> list[tuple[int, int, bool]]:
    """(start, end, is_clocked) for each always block, ending at the next module-level item."""
    starts = [m for m in re.finditer(r"\balways(_ff|_comb|_latch)?\b", masked)]
    stops = [m.start() for m in re.finditer(r"\b(always(_ff|_comb|_latch)?|assign|initial|endmodule)\b", masked)]
    out = []
    for m in starts:
        end = next((s for s in stops if s > m.start()), len(masked))
        header = masked[m.start(): m.start() + 80]
        clocked = m.group(1) == "_ff" or bool(re.match(r"always\s*@\s*\(\s*(posedge|negedge)", header))
        out.append((m.start(), end, clocked))
    return out


def _is_assignment_lt_eq(masked: str, pos: int) -> bool:
    """True if the `<=` at pos is a nonblocking assignment rather than a comparison."""
    i, depth = pos - 1, 0
    while i >= 0:
        c = masked[i]
        if c in "]}":
            depth += 1
        elif c in "[{":
            if depth == 0:
                return False
            depth -= 1
        elif depth == 0 and c in ";)(:=?,":
            break
        i -= 1
    before = masked[i + 1: pos]
    if i >= 0 and masked[i] == "(":
        return False
    # strip a leading keyword (else / begin) left between the boundary and the lvalue
    before = re.sub(r"^(\s*\b(else|begin|end)\b)+", "", before)
    return bool(re.fullmatch(r"\s*(\w+(\s*\[[^\]]*\])*|\{[^}]*\})\s*", before))


def _is_binary(masked: str, pos: int) -> bool:
    j = pos - 1
    while j >= 0 and masked[j] in " \t\n":
        j -= 1
    return j >= 0 and (masked[j].isalnum() or masked[j] in "_)]}'")


# ---------------------------------------------------------------- site finders
# Each finder yields (start, end, replacement, op).

def _binary_sites(src, masked, blocks):
    for m in _OP_RE.finditer(masked):
        tok, s, e = m.group(0), m.start(), m.end()
        if tok not in _BINARY_SWAP:
            continue
        prev, nxt = masked[s - 1: s], masked[e: e + 1]
        if (prev == "~" and tok in "&|^") or (tok in "+-" and nxt == ":") or nxt == "=" and tok in "<>!=" \
                or (tok == "-" and nxt == ">") or prev in "<>=!" and tok in ("=", "=="):
            continue
        if tok == "<=" and _is_assignment_lt_eq(masked, s):
            continue
        if tok in _REDUCTION_SWAP and not _is_binary(masked, s):
            yield s, e, _REDUCTION_SWAP[tok], "reduction_op"
            continue
        if tok in ("-", "+") and not _is_binary(masked, s):
            continue  # unary minus / plus
        if not _is_binary(masked, s):
            continue
        yield s, e, _BINARY_SWAP[tok], "binary_op"


def _negation_sites(src, masked, blocks):
    for m in re.finditer(r"[~!](?![&|^=])", masked):
        yield m.start(), m.end(), "", "negation_drop"


_SIZED = re.compile(r"(\d+)'([sS]?)([bBdDhHoO])([0-9a-fA-F_]+)\b")


def _constant_sites(src, masked, blocks):
    taken = []
    for m in _SIZED.finditer(masked):
        width, signed, base, digits = m.groups()
        radix = {"b": 2, "d": 10, "h": 16, "o": 8}[base.lower()]
        try:
            val = int(digits.replace("_", ""), radix)
        except ValueError:
            continue
        new = val ^ 1
        new_digits = format(new, {2: "b", 10: "d", 16: "x", 8: "o"}[radix])
        bare = digits.replace("_", "")
        new_digits = new_digits.zfill(len(bare)) if radix != 10 else new_digits  # keep 3'b011 -> 3'b010
        taken.append((m.start(), m.end()))
        yield m.start(), m.end(), f"{width}'{signed}{base}{new_digits}", "constant"
    for m in re.finditer(r"(?<![\w'.$])\d+(?![\w'.])", masked):
        if any(s <= m.start() < e for s, e in taken):
            continue
        # inside [...] it's a bit index; elsewhere a value
        line_start = masked.rfind("\n", 0, m.start()) + 1
        prefix = masked[line_start: m.start()]
        in_brackets = prefix.count("[") > prefix.count("]")
        n = int(m.group(0))
        new = n - 1 if (in_brackets and n > 0) or (not in_brackets and n > 0 and n % 2) else n + 1
        yield m.start(), m.end(), str(new), "index" if in_brackets else "constant"


def _cond_sites(src, masked, blocks):
    for m in re.finditer(r"\bif\s*\(", masked):
        open_i = m.end() - 1
        close_i = _paren_end(masked, open_i)
        if close_i == -1:
            continue
        yield open_i + 1, close_i, "1'b1", "cond_stuck"
        yield open_i + 1, close_i, "1'b0", "cond_stuck"


def _ternary_sites(src, masked, blocks):
    for m in re.finditer(r"\?", masked):
        q = m.start()
        # condition: scan back to a boundary at depth 0
        i, depth = q - 1, 0
        while i >= 0:
            c = masked[i]
            if c in ")]}":
                depth += 1
            elif c in "([{":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and (c in ";,:?" or (c == "=" and masked[i - 1: i] not in ("=", "!", "<", ">")
                                                and masked[i + 1: i + 2] != "=")):
                break
            i -= 1
        cond_start = i + 1
        # true branch up to the matching ':' and false branch up to ; , ) at depth 0
        j, depth, nest, colon = q + 1, 0, 0, -1
        while j < len(masked):
            c = masked[j]
            if c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and c == "?":
                nest += 1
            elif depth == 0 and c == ":":
                if nest == 0:
                    if colon == -1:
                        colon = j
                    else:
                        break
                else:
                    nest -= 1
            elif depth == 0 and c in ";,":
                break
            j += 1
        if colon == -1:
            continue
        start = cond_start + (len(masked[cond_start:q]) - len(masked[cond_start:q].lstrip()))
        end = j
        while end > colon and masked[end - 1] in " \t\n":
            end -= 1
        true_b, false_b = src[q + 1: colon].strip(), src[colon + 1: end].strip()
        if not true_b or not false_b:
            continue
        yield start, end, true_b, "ternary_stuck"
        yield start, end, false_b, "ternary_stuck"


def _case_item_sites(src, masked, blocks):
    for cm in re.finditer(r"\bcase[zx]?\s*\(", masked):
        end = masked.find("endcase", cm.end())
        if end == -1:
            continue
        body_start = _paren_end(masked, cm.end() - 1) + 1
        for item in re.finditer(r"(?m)^[ \t]*((?:[\w']+)(?:\s*,\s*[\w']+)*)\s*:(?!:)\s*", masked[body_start:end]):
            label = item.group(1)
            if label == "default":
                continue
            s = body_start + item.end()
            if masked.startswith("begin", s):
                close = s
                depth = 0
                for tok in re.finditer(r"\b(begin|end)\b", masked[s:end]):
                    depth += 1 if tok.group(1) == "begin" else -1
                    if depth == 0:
                        close = s + tok.end()
                        break
                if close == s:
                    continue
                yield s, close, ";", "case_item_drop"
            else:
                semi = masked.find(";", s, end)
                if semi != -1:
                    yield s, semi + 1, ";", "case_item_drop"


def _assign_style_sites(src, masked, blocks):
    for bs, be, clocked in blocks:
        if not clocked:
            continue
        body = masked[bs:be]
        for m in re.finditer(r"<=", body):
            if _is_assignment_lt_eq(masked, bs + m.start()):
                yield bs + m.start(), bs + m.end(), "=", "nb_to_blocking"
        for m in re.finditer(r"(?<![=!<>])=(?!=)", body):
            p = bs + m.start()
            # skip `for (i = 0` (excluded anyway) and declarations with initialisers
            line_start = masked.rfind("\n", 0, p) + 1
            if _DECL_LINE.match(masked[line_start:p]):
                continue
            yield p, p + 1, "<=", "blocking_to_nb"


def _sensitivity_sites(src, masked, blocks):
    for m in re.finditer(r"@\s*\(", masked):
        close = _paren_end(masked, m.end() - 1)
        sens = masked[m.end(): close]
        for e in re.finditer(r"\bposedge\s+(clk\w*)\b", sens):
            s = m.end() + e.start()
            yield s, s + len("posedge"), "negedge", "clock_edge"
        for e in re.finditer(r"(\s*(?:\bor\b|,)\s*)(posedge|negedge)\s+(\w*(?:rese|rst)\w*)\b", sens):
            s = m.end() + e.start()
            yield s, m.end() + e.end(), "", "async_to_sync"


_FINDERS = [_binary_sites, _negation_sites, _constant_sites, _cond_sites, _ternary_sites,
            _case_item_sites, _assign_style_sites, _sensitivity_sites]


def generate_mutants(src: str) -> list[Mutant]:
    """All single-site mutants of src, deduplicated."""
    masked = _masked(src)
    allowed = _reachable_spans(masked)
    excluded = _excluded_ranges(masked)
    blocks = _always_blocks(masked)
    # Sized literals, including casez patterns like 8'b??10_0000: only mutated as a whole.
    literals = {(m.start(), m.end()) for m in re.finditer(r"\d*'[sS]?[bBdDhHoO][0-9a-fA-FxXzZ?_]+", masked)}
    seen = {re.sub(r"\s+", "", src)}
    mutants: list[Mutant] = []
    for finder in _FINDERS:
        for s, e, repl, op in finder(src, masked, blocks):
            if not any(a <= s and e <= b for a, b in allowed):
                continue
            if any(a <= s < b for a, b in excluded):
                continue
            if (s, e) not in literals and any(a <= s < b for a, b in literals):
                continue
            new_src = src[:s] + repl + src[e:]
            key = re.sub(r"\s+", "", new_src)
            if key in seen:
                continue
            seen.add(key)
            line = src.count("\n", 0, s) + 1
            mutants.append(Mutant(f"m{len(mutants):03d}", op, line, src[s:e], repl, new_src))
    return mutants


def sample_mutants(mutants: list[Mutant], limit: int, seed: int = 0) -> list[Mutant]:
    """Pick up to `limit` mutants, round-robin across operators so rare ones aren't crowded out."""
    if len(mutants) <= limit:
        return mutants
    rng = random.Random(seed)
    by_op = defaultdict(list)
    for m in mutants:
        by_op[m.op].append(m)
    for lst in by_op.values():
        rng.shuffle(lst)
    picked = []
    while len(picked) < limit:
        for op in sorted(by_op):
            if by_op[op] and len(picked) < limit:
                picked.append(by_op[op].pop())
    return sorted(picked, key=lambda m: m.id)
