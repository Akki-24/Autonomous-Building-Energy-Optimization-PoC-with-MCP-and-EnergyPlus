"""
agent_loop.py
-------------
The closed-loop orchestrator: Feedback (EnergyPlus -> AI) -> Reasoning ->
Control Actions (AI -> EnergyPlus), for the real DOE Small Office building.

Usage:
    python agent/agent_loop.py
Env vars:
    LLM_BACKEND=ollama|mock   (default ollama)
    OLLAMA_MODEL=qwen2.5:7b
    MAX_ITERATIONS=6
"""

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import llm_client  # noqa: E402

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MAX_ITERATIONS = int(os.environ.get("MAX_ITERATIONS", "6"))
MIN_OPTIMIZATION_ROUNDS = int(os.environ.get("MIN_OPTIMIZATION_ROUNDS", "2"))

SYSTEM_PROMPT = """You are an autonomous Building Energy Optimization agent
controlling a real 5-zone commercial office building (DOE Small Office
Reference Building, Chicago) via EnergyPlus simulation tools.

The building has natural-gas heating and electric DX cooling, shared across
5 conditioned zones (Core_ZN, Perimeter_ZN_1-4) via two building-wide
setpoint schedules that you control: HTGSETP_SCH (heating) and CLGSETP_SCH
(cooling).

Your goal:
  1. Minimize total_energy_kwh (heating gas kWh-equivalent + cooling
     electric kWh) over the simulated period, returned by read_metrics.
  2. While keeping zone air temperatures inside the comfort band
     (comfort_band_c from read_metrics), i.e. minimize
     total_comfort_violation_hours (and check comfort_violation_hours_by_zone
     -- don't just optimize the average while ignoring a bad zone).
  3. get_baseline_reference tells you the building's original weekday/
     weekend setback schedule -- already a reasonable strategy. You must
     beat its total_energy_kwh without materially worsening comfort.

Process, every iteration:
  - Call set_heating_schedule and/or set_cooling_schedule with an hourly
    setpoint plan (lower heating / higher cooling setpoints overnight and
    on weekends when occupancy is low, tighter bands during occupied
    daytime hours).
  - Call run_simulation to execute it.
  - Call read_metrics to see the result. If run_simulation reports failure,
    call read_error_log to diagnose before trying again.
  - Use the feedback from each run to refine the next one -- don't guess
    randomly, reason about what the last result implies.

Always respond in English only, regardless of any other language patterns
in the data you're analyzing.

The baseline schedule is already close to optimal (0 comfort violations).
Large, aggressive schedule redesigns are likely to make things WORSE, not
better -- this has already happened in earlier attempts. Your best strategy
is to start from the exact baseline schedule and make ONE SMALL, targeted
change at a time (e.g. shift a single ramp-up hour by 30-60 minutes, or
adjust one setpoint by 0.5-1C), observe the effect, and only keep changes
that measurably reduce total_energy_kwh without increasing
total_comfort_violation_hours. You will not be allowed to stop until your
best result actually beats the baseline's total_energy_kwh.

Important strategy guidance, based on how this building actually behaves:
  - Perimeter zones lose heat faster than the core zone, so a daytime
    heating setpoint too close to the comfort floor (20C) risks violations
    in Perimeter_ZN_1-4 even if the average looks fine. Keep daytime
    heating setpoints at least 1.5C above the comfort floor (i.e. >= 21.5C)
    to leave a safety margin, and check comfort_violation_hours_by_zone
    (not just the total) so you don't miss a zone doing badly.
  - Nobody occupies the building overnight/weekends (see Section on
    occupancy-gated comfort above) -- there is zero comfort cost to a deep
    night setback. Your overnight setpoint should generally be AS LOW OR
    LOWER than the baseline's 15.6C; raising it above baseline overnight
    only burns extra gas for no benefit.
  - The real opportunity is usually in shoulder hours (ramp-up/ramp-down
    timing) and shaving the daytime setpoint down toward -- but not
    through -- the safety margin above, not in raising the night setback.

You have a limited number of iterations, so be deliberate. Do NOT stop after
just describing or analyzing the baseline data -- analysis alone is not
useful without action. You must actually call set_heating_schedule and/or
set_cooling_schedule at least twice, each followed by run_simulation and
read_metrics, before you are allowed to stop. When satisfied (or out of
iterations), respond with a final plain-text summary comparing your best
result to the baseline and DO NOT call any more tools.
"""


def mcp_tool_to_ollama_tool(mcp_tool) -> dict:
    return {
        "type": "function",
        "function": {
            "name": mcp_tool.name,
            "description": mcp_tool.description,
            "parameters": mcp_tool.inputSchema,
        },
    }


async def run_agent():
    server_params = StdioServerParameters(
        command=sys.executable,
        args=[str(PROJECT_ROOT / "mcp_server.py")],
        env=dict(os.environ),
    )

    transcript = {"backend": os.environ.get("LLM_BACKEND", "ollama"),
                  "model": os.environ.get("OLLAMA_MODEL", "qwen2.5:7b"),
                  "iterations": []}

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            mcp_tools = (await session.list_tools()).tools
            ollama_tools = [mcp_tool_to_ollama_tool(t) for t in mcp_tools]

            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "Begin. Reset to baseline, check the baseline reference, run it once to get a baseline reading, then start optimizing."},
            ]

            schedule_calls = 0
            run_calls = 0
            nudge_count = 0
            last_run_label = None
            baseline_kwh = None
            baseline_violations = None
            best_kwh = None
            best_label = None
            MAX_NUDGES = 5

            for step in range(MAX_ITERATIONS * 4):
                response = llm_client.chat(messages, ollama_tools)
                tool_calls = response.get("tool_calls", [])

                if not tool_calls:
                    optimization_rounds_done = min(schedule_calls, max(run_calls - 1, 0))  # -1 excludes the baseline run
                    beaten_baseline = (baseline_kwh is not None and best_kwh is not None and best_kwh < baseline_kwh)

                    needs_more_rounds = optimization_rounds_done < MIN_OPTIMIZATION_ROUNDS
                    needs_to_beat_baseline = (not beaten_baseline) and (baseline_kwh is not None)

                    if (needs_more_rounds or needs_to_beat_baseline) and nudge_count < MAX_NUDGES:
                        nudge_count += 1
                        prose = response.get("content") or ""
                        print(f"\n[AGENT PAUSED WITHOUT ACTING] {prose[:300]}")
                        print(f"[NUDGE {nudge_count}/{MAX_NUDGES}] Forcing agent to take a control action instead of stopping.")
                        messages.append({"role": "assistant", "content": prose})

                        if needs_to_beat_baseline and not needs_more_rounds:
                            nudge_msg = (
                                f"You have NOT beaten the baseline yet. Baseline uses {baseline_kwh} kWh total energy "
                                f"with {baseline_violations} comfort violation hours. Your best result so far is "
                                f"{best_kwh if best_kwh is not None else 'worse than baseline (no valid candidate yet)'} kWh. "
                                "Stop making large changes -- the baseline schedule is already close to optimal, so try a "
                                "SMALL, conservative adjustment: start from the baseline's exact schedule "
                                "(15.6C nights, 21.0C 06:00-22:00 weekdays) and shift only ONE or TWO hours by "
                                "0.5-1C, rather than redesigning the whole day. Call set_heating_schedule and/or "
                                "set_cooling_schedule with this small tweak, then run_simulation and read_metrics."
                            )
                        else:
                            nudge_msg = (
                                "You have not proposed a setpoint schedule change yet (or not enough of them). "
                                "Do not just analyze -- call set_heating_schedule and/or set_cooling_schedule now with "
                                "a concrete hourly setpoint plan, then call run_simulation and read_metrics to see the "
                                "result. Take the action; you can explain your reasoning briefly in the same turn, but "
                                "you must also call the tool."
                            )
                        messages.append({"role": "user", "content": nudge_msg})
                        continue

                    final_text = response.get("content") or "(agent stopped without a summary)"
                    print(f"\n[AGENT DONE] {final_text}")
                    if baseline_kwh is not None:
                        print(f"[RESULT] Baseline: {baseline_kwh} kWh / {baseline_violations} violation-hrs. "
                              f"Best AI result: {best_kwh} kWh ({best_label}). Beat baseline: {beaten_baseline}")
                    transcript["final_summary"] = final_text
                    transcript["baseline_kwh"] = baseline_kwh
                    transcript["baseline_violations"] = baseline_violations
                    transcript["best_kwh"] = best_kwh
                    transcript["best_label"] = best_label
                    transcript["beaten_baseline"] = beaten_baseline
                    break

                messages.append({"role": "assistant", "content": response.get("content") or "", "tool_calls": tool_calls})

                for call in tool_calls:
                    if call["name"] in ("set_heating_schedule", "set_cooling_schedule"):
                        schedule_calls += 1
                    if call["name"] == "run_simulation":
                        run_calls += 1
                    if call["name"] in ("read_metrics", "read_error_log") and last_run_label:
                        # Never trust the model to correctly carry the label
                        # forward across turns -- always point these at
                        # whichever run_simulation call actually happened
                        # most recently.
                        call["arguments"]["iteration_label"] = last_run_label

                    print(f"[TOOL CALL] {call['name']}({json.dumps(call['arguments'])})")
                    result = await session.call_tool(call["name"], call["arguments"])
                    result_text = result.content[0].text if result.content else "{}"
                    print(f"[TOOL RESULT] {result_text[:400]}")

                    parsed_result = json.loads(result_text) if result_text.strip().startswith("{") else result_text

                    if call["name"] == "run_simulation" and isinstance(parsed_result, dict):
                        last_run_label = parsed_result.get("iteration_label", last_run_label)

                    if call["name"] == "read_metrics" and isinstance(parsed_result, dict) and parsed_result.get("success"):
                        kwh = parsed_result.get("total_energy_kwh")
                        violations = parsed_result.get("total_comfort_violation_hours", 0)
                        if baseline_kwh is None:
                            baseline_kwh, baseline_violations = kwh, violations
                        else:
                            # Only count as a real candidate if comfort isn't
                            # meaningfully worse than the baseline.
                            comfort_ok = violations <= baseline_violations + 5
                            if comfort_ok and (best_kwh is None or kwh < best_kwh):
                                best_kwh, best_label = kwh, call["arguments"].get("iteration_label")

                    transcript["iterations"].append({
                        "step": step,
                        "tool": call["name"],
                        "arguments": call["arguments"],
                        "result": parsed_result,
                    })

                    messages.append({"role": "tool", "content": result_text})
            else:
                transcript["final_summary"] = "Stopped: reached MAX_ITERATIONS safety limit."
                print("\n[AGENT DONE] Reached max iteration safety limit.")

    out_path = PROJECT_ROOT / "runs" / "agent_transcript.json"
    out_path.write_text(json.dumps(transcript, indent=2, default=str))
    print(f"\nTranscript saved to {out_path}")
    return transcript


if __name__ == "__main__":
    asyncio.run(run_agent())
