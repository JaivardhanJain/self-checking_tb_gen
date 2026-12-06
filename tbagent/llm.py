"""Claude calls: prompts and structured output for testbench generation."""
from __future__ import annotations

from dataclasses import dataclass, field

import anthropic
from pydantic import BaseModel, Field

DEFAULT_MODEL = "claude-opus-5-5"


# Structured output: the API returns JSON matching this schema, so there is no regex-scraping
# of ``` fences out of free text.
class TestbenchDraft(BaseModel):
    """A self-checking Verilog testbench and the plan behind it."""
    __test__ = False  # not a pytest class
    plan: str = Field(description="Short test plan: what behaviours are checked and how the "
                                  "expected values are computed. Under 150 words.")
    testbench: str = Field(description="Complete testbench source: a single module named `tb`.")


SYSTEM_PROMPT = """\
You are a senior design-verification engineer. You write self-checking testbenches for small \
Verilog designs, working only from a plain-English spec and the module's port list.

Hard requirements for every testbench you write:
1. One module named `tb`, no ports. Instantiate the design as `top_module dut (...)` with named \
port connections that exactly match the given interface.
2. It must compile with Icarus Verilog using `iverilog -g2012`. Stay inside what Icarus supports: \
no classes, no `randomize()`, no covergroups, no concurrent assertions (`assert property`), no \
`program` blocks. Plain Verilog-2005 plus simple SystemVerilog (logic, always_ff/always_comb, \
int, $urandom) is safe.
3. It must be self-checking. Compute expected outputs with an independent reference model \
written from the spec (a behavioural model, a truth table, or explicit expected values), and \
compare against the DUT with `!==` so an X or Z on a DUT output counts as a mismatch.
4. On each mismatch print a line starting with `ERROR:` that gives sim time, inputs, expected \
and actual values. Cap the number of ERROR lines at 20.
5. At the very end print exactly one verdict line: `TB_PASS` if there were zero mismatches, \
otherwise `TB_FAIL`. Then call `$finish`.
6. Include a watchdog (`initial begin #<large>; $display("ERROR: watchdog timeout"); \
$display("TB_FAIL"); $finish; end`) so the simulation always terminates.

Make the testbench good at catching bugs, not just at passing:
- Combinational designs: test every input combination when there are 16 or fewer input bits \
total; otherwise cover all the corner cases (all-zeros, all-ones, single-bit-set patterns, \
boundaries such as overflow and carry) plus at least 500 random vectors.
- Sequential designs: drive inputs away from the active clock edge (for example on the \
negedge) and check outputs just before the next active edge, so there are no races. Exercise \
reset first, then every state and every transition the spec describes, including holding in a \
state. If the reset is asynchronous, also assert it in the middle of a clock cycle and check \
that outputs respond before the next edge; if it is synchronous, check that it waits for the \
edge. Follow with a few hundred cycles of random stimulus checked against the reference model.
- Wait a small delay (#1) after changing combinational inputs before sampling outputs.
"""


def initial_prompt(name: str, spec: str, interface: str, rtl: str | None) -> str:
    parts = [
        f"Design: HDLBits problem `{name}`.",
        "## Spec\n" + spec,
        "## Interface\n```verilog\n" + interface + "\n```",
    ]
    if rtl is not None:
        parts.append("## Implementation (for reference)\n```verilog\n" + rtl + "\n```")
    else:
        parts.append("You are not shown the implementation. Treat the design as a black box "
                     "and derive every expected value from the spec.")
    parts.append("Write the testbench.")
    return "\n\n".join(parts)


def feedback_prompt(outcome: str, errors: list[str], log: str, max_log_chars: int = 4000) -> str:
    """Turn a failed simulator run into a fix request."""
    log_tail = log[-max_log_chars:]
    if outcome == "compile_error":
        head = ("The testbench did not compile under `iverilog -g2012`. Fix the compile errors. "
                "If a construct isn't supported by Icarus, replace it with a plain Verilog one.")
    elif outcome == "fail":
        head = ("The testbench compiled, but it reported TB_FAIL. The DUT it ran against is a "
                "known-correct reference implementation, so every reported mismatch is a bug in "
                "the testbench: a misread spec, an expected value checked one cycle early or "
                "late, a race between stimulus and the clock, or a wrong reset assumption. "
                "Re-read the spec, find the cause, and fix the testbench. Do not weaken or "
                "delete checks to make it pass.")
    elif outcome == "timeout":
        head = ("The simulation never finished. Make sure every path reaches $finish and that "
                "the watchdog fires.")
    else:  # no_verdict
        head = ("The simulation ended without printing `TB_PASS` or `TB_FAIL` on a line of its "
                "own. Make sure the final verdict is always printed before $finish.")
    err_block = "\n".join(errors[:30]) if errors else "(none extracted)"
    return (f"{head}\n\n## Extracted error lines\n```\n{err_block}\n```\n\n"
            f"## Simulator log (tail)\n```\n{log_tail}\n```\n\nReturn the full corrected testbench.")


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    calls: int = 0

    def add(self, u) -> None:
        self.input_tokens += u.input_tokens or 0
        self.output_tokens += u.output_tokens or 0
        self.cache_read_input_tokens += getattr(u, "cache_read_input_tokens", 0) or 0
        self.calls += 1


class RefusalError(RuntimeError):
    pass


@dataclass
class TestbenchWriter:
    """A multi-turn conversation with Claude that drafts and then repairs one testbench."""
    model: str = DEFAULT_MODEL
    effort: str = "high"
    client: anthropic.Anthropic | None = None
    messages: list = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)

    def __post_init__(self):
        if self.client is None:
            self.client = anthropic.Anthropic()

    def _call(self, user_text: str) -> TestbenchDraft:
        self.messages.append({"role": "user", "content": user_text})
        resp = self.client.beta.messages.parse(
            model=self.model,
            max_tokens=16000,
            system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
            messages=self.messages,
            output_config={"effort": self.effort},
            output_format=TestbenchDraft,
            # If a safety classifier declines, let the API retry on a fallback model in-call.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        self.usage.add(resp.usage)
        if resp.stop_reason == "refusal":
            raise RefusalError(str(getattr(resp, "stop_details", "")))
        if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
            raise RuntimeError(f"no parsable testbench (stop_reason={resp.stop_reason})")
        # Keep the full assistant content (thinking blocks included) so later turns stay valid.
        self.messages.append({"role": "assistant", "content": resp.content})
        return resp.parsed_output

    def draft(self, name: str, spec: str, interface: str, rtl: str | None = None) -> TestbenchDraft:
        return self._call(initial_prompt(name, spec, interface, rtl))

    def fix(self, outcome: str, errors: list[str], log: str) -> TestbenchDraft:
        return self._call(feedback_prompt(outcome, errors, log))
