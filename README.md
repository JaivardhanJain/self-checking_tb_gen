# self-checking_tb_gen

An LLM testbench generator that checks its own work. Give it a Verilog module's spec and
port list; it writes a self-checking testbench, runs it in Icarus Verilog, reads the log,
fixes the testbench, and repeats (up to 3 retries) until it compiles and passes against a
known-correct implementation.

The test set is [hdlbits_solns](https://github.com/JaivardhanJain/hdlbits_solns): each
problem folder has a plain-English spec (the README's *Problem summary*) and a solution
that passes the HDLBits grader.

Then it measures whether the testbench is any good: it injects bugs into the solution
(mutation testing) and reports the share of bugs the testbench catches.

## How it works

```
spec + port list ──► Claude (structured output: {plan, testbench})
                           │
                           ▼
            iverilog -g2012 tb.sv dut.sv ─► vvp
                           │
          TB_PASS? ── yes ─► done
                           │ no
      compile error / TB_FAIL / timeout / no verdict
                           │
        error lines + log tail ─► Claude: "fix the testbench" (same conversation)
```

Design choices worth knowing:

- **Black-box by default.** Claude sees the spec and the port list, not the solution's
  source. If it saw the RTL, it could copy the implementation into its "reference model",
  and mutation scores would measure copying, not verification. `--show-rtl` turns it on
  for comparison.
- **The golden solution is trusted.** A `TB_FAIL` against it is always the testbench's
  fault, and the fix prompt says so. That's only valid because the solutions are
  known-correct.
- **A fixed verdict protocol.** Every testbench prints `ERROR:` lines per mismatch and
  exactly one `TB_PASS` / `TB_FAIL`, then `$finish`, with a watchdog. The harness never
  has to guess whether a run passed.
- **Structured output** (`messages.parse` with a Pydantic schema), not regex over
  markdown fences.
- Problems that instantiate HDLBits-provided black boxes (`add16`, `mod_a`, ...) aren't
  in the repo, so they're skipped. `python -m tbagent list` shows which.

## Mutation scoring

`tbagent/mutate.py` makes single-site text substitutions in the solution. Each mutant
is one bug:

| Operator | Example |
|---|---|
| `binary_op` | `a & b` → `a \| b`, `==` → `!=`, `<` → `<=`, `+` → `-` |
| `reduction_op` | `^in` → `~^in` |
| `negation_drop` | `~a` → `a` |
| `constant` | `4'd9` → `4'd8`, state encoding `B=1` → `B=0` |
| `index` | `in[7]` → `in[6]` |
| `cond_stuck` | `if (reset)` → `if (1'b0)` |
| `ternary_stuck` | `j ? ON : OFF` → `OFF` (a dropped FSM transition) |
| `case_item_drop` | `S: next = ...;` → `S: ;` |
| `nb_to_blocking` / `blocking_to_nb` | `q <= d;` ↔ `q = d;` in a clocked block |
| `clock_edge` | `posedge clk` → `negedge clk` |
| `async_to_sync` | `@(posedge clk, posedge areset)` → `@(posedge clk)` |

Comments, unused `alt1`/`alt2` modules, `for (...)` headers and declaration ranges are
never mutated.

Some mutants don't change behaviour at all, and no testbench could catch them. So before
scoring, each mutant runs side by side with the golden solution under a generic stimulus
harness (exhaustive inputs for small combinational designs, otherwise 3,000 random
cycles with random resets, outputs compared twice per cycle). Mutants that never differ
are labelled *likely equivalent* and left out of the denominator; ones that don't compile
are *stillborn*. The score is `killed / (killed + survived)` over the rest.

## Setup

Requires Python 3.10+ and [Icarus Verilog](https://bleyer.org/icarus/) 11 or newer.

```bash
pip install -r requirements.txt
ant auth login            # or set ANTHROPIC_API_KEY
# if iverilog isn't on PATH:  set IVERILOG_HOME=C:\Users\<you>\iverilog   (Windows)
```

Clone this repo next to `hdlbits_solns` (or pass `--repo`).

## Usage

```bash
python -m tbagent list                                  # which problems are runnable
python -m tbagent check Fsm2 examples/fsm2_tb.sv        # smoke-test the simulator harness
python -m tbagent gen Fsm2                              # generate + fix loop
python -m tbagent gen Fsm2 --retries 3 --effort high --model claude-opus-5-5
python -m tbagent gen Fsm2 --show-rtl                   # white-box variant
```

Mutation scoring:

```bash
python -m tbagent mutants Fsm2                          # list the bugs it would inject
python -m tbagent score Fsm2 runs/Fsm2/<ts>/tb_final.sv # score one testbench
python -m tbagent bench                                 # 28 built-in problems: gen + score
python -m tbagent bench Fsm2 Count10 --max-mutants 60   # pick your own
python -m tbagent bench --reuse runs/bench/<ts>         # re-score old testbenches, no API calls
```

`bench` writes `runs/bench/<timestamp>/report.md` (headline score, per-problem and
per-bug-type tables, and every bug the testbenches missed) plus `results.json`.

Each `gen` run writes `runs/<Problem>/<timestamp>/` with every attempt's sources and
simulator log, the final testbench, and `summary.json` (outcome per attempt, token use).

## Tests

`pytest` runs offline: no simulator or API key needed (the loop is tested with a fake
model and a fake simulator).
