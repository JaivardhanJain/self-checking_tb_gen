# self-checking_tb_gen

An LLM testbench generator that checks its own work. Give it a Verilog module's spec and
port list; it writes a self-checking testbench, runs it in Icarus Verilog, reads the log,
fixes the testbench, and repeats (up to 3 retries) until it compiles and passes against a
known-correct implementation.

The test set is [hdlbits_solns](https://github.com/JaivardhanJain/hdlbits_solns): each
problem folder has a plain-English spec (the README's *Problem summary*) and a solution
that passes the HDLBits grader.

Planned next (Weekend 2): inject bugs into each solution (flipped operators, dropped FSM
transitions, blocking/non-blocking swaps) and score each testbench by the share of
mutants it catches.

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

Each `gen` run writes `runs/<Problem>/<timestamp>/` with every attempt's sources and
simulator log, the final testbench, and `summary.json` (outcome per attempt, token use).

## Tests

`pytest` runs offline: no simulator or API key needed (the loop is tested with a fake
model and a fake simulator).
