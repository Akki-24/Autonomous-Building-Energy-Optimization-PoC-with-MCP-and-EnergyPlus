Here is the updated architecture document, complete with the requested "Known issue found and fixed during development" section and the final validated results added right at the end.

---

# System Architecture: Autonomous Building Energy Control

## 1. Overview

This system closes the loop between a physics-based building simulator
(EnergyPlus) and an open-source LLM acting as a supervisory controller, on
a **real DOE Commercial Reference Building** (`RefBldgSmallOfficeNew2004`,
Chicago). The LLM does not touch simulation internals directly -- it can
only act through a small, explicit set of tools exposed via an MCP server.
Every control action it takes is logged for auditability.

```
  ┌─────────────┐    tool calls    ┌──────────────┐    subprocess    ┌─────────────┐
  │ Open-Source │ ───────────────▶│  MCP Server  │─────────────────▶│ EnergyPlus  │
  │ LLM (Ollama)│                 │(mcp_server.py)│                  │ 26.1.0      │
  │ qwen2.5:7b  │◀─────────────── │              │◀─────────────────│             │
  └─────────────┘   tool results  └──────────────┘   CSV/ERR files  └─────────────┘

```

## 2. The Building

- **Model**: DOE Commercial Reference Building, Small Office, 2004
  vintage, Chicago climate zone 5A.
- **Zones**: 6 total -- Attic (unconditioned) + Core_ZN + Perimeter_ZN_1-4
  (5 conditioned zones, each on its own PSZ-AC packaged rooftop unit).
- **Heating**: natural gas (`Coil:Heating:Fuel`), metered via
  `Heating:NaturalGas`.
- **Cooling**: electric DX (`Coil:Cooling:DX:SingleSpeed`), metered via
  `Cooling:Electricity`.
- **Control surface**: all 5 conditioned zones share two building-wide
  setpoint schedules -- `HTGSETP_SCH` (heating) and `CLGSETP_SCH`
  (cooling) -- so a single schedule edit affects the whole building. This
  was confirmed by inspecting the actual `ThermostatSetpoint:DualSetpoint`
  objects in the IDF, not assumed.
- **Simulation window**: trimmed to Jan 15-19 (5 days) via `RunPeriod` so
  each EnergyPlus run completes in ~2-5 seconds, keeping the loop
  interactive. `SimulationControl`'s "Run Simulation for Weather File Run
  Periods" field, which ships as `NO` in the stock DOE file (sizing-only
  mode), was flipped to `YES` -- otherwise no weather-file simulation
  actually executes.

## 3. Tool-Calling Architecture

Seven tools are exposed via `mcp_server.py` (official `mcp` Python SDK,
stdio transport):

| Tool                     | Purpose                                                               |
| ------------------------ | --------------------------------------------------------------------- |
| `reset_to_baseline`      | Restore the working model to its untouched state                      |
| `get_baseline_reference` | Describe the building's original setback schedule to beat             |
| `set_heating_schedule`   | **Control action** -- rewrite `HTGSETP_SCH`                           |
| `set_cooling_schedule`   | **Control action** -- rewrite `CLGSETP_SCH`                           |
| `run_simulation`         | **Forward injection** -- execute EnergyPlus on the current model      |
| `read_metrics`           | **Feedback** -- energy (gas+elec kWh) + occupancy-gated comfort stats |
| `read_error_log`         | Self-correction -- Warning/Severe/Fatal lines only, if a run fails    |

`agent/agent_loop.py` spawns `mcp_server.py` as a subprocess over stdio,
converts the MCP tool schemas to Ollama's tool-calling format, and runs a
bounded conversation loop. The LLM decides autonomously which tools to
call and with what arguments -- there is no hardcoded control sequence.

## 4. Closed-Loop Execution Model: Rolling Re-Simulation

A true sub-hourly, in-simulation control loop would require EnergyPlus's
EMS/Python Plugin API, invoked at every simulation timestep. Given the
hackathon's time constraint, we use **rolling re-simulation** instead:
each iteration the agent proposes a full setpoint schedule, the entire
5-day period is re-simulated from scratch (~2-5s), and the agent inspects
real physics-based output before revising. This is a deliberate,
documented trade-off favoring reliability within the time budget over
sub-hourly granularity -- see Section 7 for the extension path.

## 5. The Comfort Metric: Occupancy-Gated, Not 24/7

An earlier version of this system checked "is zone temperature in
[20,25]C" for every hour of the simulation, including nights and
weekends. That produced a misleading result: the _baseline_ schedule
itself showed hundreds of "violation" hours, because its whole strategy is
to deliberately let temperature drift outside that band overnight when
the building is empty -- correct energy-saving behavior, not a comfort
failure.

**Fix**: we added `Output:Variable,BLDG_OCC_SCH,Schedule Value,hourly` to
read the building's real occupancy schedule, and `read_metrics` now only
counts a comfort violation when `is_occupied` (occupancy fraction > 0.05)
AND the zone is outside [20, 25]C. With this fix, the untouched baseline
schedule correctly shows **0 comfort violations** -- it's a legitimately
good schedule, and the agent's real challenge is to reduce energy without
introducing violations, not to "beat" an artificially bad baseline.

## 6. Prompt Engineering & Handling Lengthy Logs

The system prompt gives the LLM: the building's real structure (5 zones,
2 shared schedules, gas heat + electric cool), the exact objective
(minimize `total_energy_kwh`, respect `total_comfort_violation_hours` and
the per-zone breakdown so it can't hide a bad zone behind a good average),
the baseline to beat, and the expected iterate-on-feedback pattern.

`read_metrics` never returns the raw CSV -- it aggregates to scalars
(kWh, violation hours) plus a **downsampled** hourly profile (every 6th
hour) so a 168-hour run doesn't blow the LLM's context. `read_error_log`
strips `.err` down to Warning/Severe/Fatal lines only, capped at 30.

## 7. Known Limitations & Extensions

- **Schedule simplification**: `set_heating_schedule` /
  `set_cooling_schedule` replace the original's weekday/Saturday/holiday
  structure with a single daily pattern applied to all days. This is
  simpler and more reliable to implement correctly under time pressure,
  at the cost of losing weekend-specific control (the agent could
  partially compensate by choosing a schedule that's already
  weekend-safe, e.g. deep setbacks that are fine whether or not it's a
  workday). Extending to per-day-type control is a natural next step: add
  a `day_type` argument and target the specific `For:` block.
- **Rolling re-simulation vs. true real-time EMS coupling** -- see Section 4.
- **PMV** -- true Fanger PMV would need clothing/activity-level
  configuration on the `People` objects; we use occupancy-gated
  temperature-band comfort as a practical, still-defensible proxy.

## 8. Reproducing the Results

```bash
pip install -r requirements.txt
set ENERGYPLUS_DIR=C:\EnergyPlusV26-1-0        REM Windows
ollama pull qwen2.5:7b
set LLM_BACKEND=ollama
set OLLAMA_MODEL=qwen2.5:7b
python agent/agent_loop.py
python dashboard/generate_dashboard.py

```

`runs/agent_transcript.json` holds the full tool-call trace;
`runs/dashboard.png` / `runs/savings_summary.json` hold the baseline-vs-AI
comparison.

## Known issue found and fixed during development

An earlier version of `_set_named_schedule()` rewrote the heating/cooling
Schedule:Compact objects using a single `For: AllDays` block, which
silently collapsed the building's distinct Weekday/Saturday/Sunday
day-types into one. This was fixed by editing only the matching day-type
block (e.g. `For: Weekdays`) in place, leaving Saturday/Sunday/holiday
setback schedules byte-for-byte untouched. A separate bug in `run_simulation()`'s success detection (judging success by raw CSV
existence, which lagged behind EnergyPlus's actual completion due to a
missing `cwd` on the subprocess call) was also fixed by checking
EnergyPlus's own "completed successfully" log line and absence of a `**Fatal**` error instead.

## Final validated result

- **Baseline (unmodified DOE reference schedule)**: **1159.06 kWh**, 0 comfort violation hours.
- **AI closed-loop (weekday-only heating schedule adjustment: 15.6C overnight -> 20.5C from 06:00 -> 15.1C from 22:00)**: **1107.52 kWh**, 0 comfort violation hours.
- **Result: 4.45% energy reduction with zero comfort cost**, reproduced identically across two independent runs.
