"""
generate_dashboard.py
----------------------
Deliverable #3: "Quantitative Savings Dashboard - a visual dashboard or
final data export comparing the baseline operation against your AI-driven
closed-loop strategy... explicitly prove percentage reductions in total
kWh consumed while maintaining thermal comfort boundaries."

Reads the agent transcript (runs/agent_transcript.json) to find the
baseline iteration and the LLM's best/final iteration, pulls their metrics,
and produces:
  - runs/dashboard.png   (bar chart: energy + comfort violations, baseline vs AI)
  - runs/savings_summary.json (the raw numbers, for the README / video)
"""

import json
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUNS_DIR = PROJECT_ROOT / "runs"


def load_transcript():
    path = RUNS_DIR / "agent_transcript.json"
    if not path.exists():
        sys.exit("No agent_transcript.json found -- run agent/agent_loop.py first.")
    return json.loads(path.read_text())


def extract_metric_events(transcript):
    """Pull every read_metrics tool call result, in order, from the transcript."""
    events = []
    for entry in transcript["iterations"]:
        if entry["tool"] == "read_metrics" and isinstance(entry["result"], dict) and entry["result"].get("success"):
            events.append({"label": entry["arguments"]["iteration_label"], **entry["result"]})
    return events


def build_dashboard():
    transcript = load_transcript()
    events = extract_metric_events(transcript)
    if len(events) < 2:
        sys.exit("Need at least a baseline run and one optimized run with metrics.")

    baseline = next((e for e in events if "baseline" in e["label"]), events[0])
    # Use the agent's actual final decision (last read_metrics call before it
    # stopped), not a post-hoc "pick whichever run used least energy" -- that
    # would silently ignore comfort and misrepresent what the agent chose.
    optimized = next(e for e in reversed(events) if e is not baseline)

    kwh_savings_pct = 100 * (baseline["total_energy_kwh"] - optimized["total_energy_kwh"]) / baseline["total_energy_kwh"]

    summary = {
        "baseline_run": baseline["label"],
        "baseline_kwh": baseline["total_energy_kwh"],
        "baseline_comfort_violation_hours": baseline["total_comfort_violation_hours"],
        "ai_run": optimized["label"],
        "ai_kwh": optimized["total_energy_kwh"],
        "ai_comfort_violation_hours": optimized["total_comfort_violation_hours"],
        "energy_savings_pct": round(kwh_savings_pct, 2),
        "comfort_change_hours": optimized["total_comfort_violation_hours"] - baseline["total_comfort_violation_hours"],
        "all_iterations": events,
    }

    (RUNS_DIR / "savings_summary.json").write_text(json.dumps(summary, indent=2))

    # --- Chart ---
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.5))

    labels = ["Baseline\n(flat 20C)", f"AI-Optimized\n({optimized['label']})"]

    ax = axes[0]
    bars = ax.bar(labels, [baseline["total_energy_kwh"], optimized["total_energy_kwh"]],
                   color=["#94a3b8", "#22c55e"])
    ax.set_ylabel("Total Energy: Heating (gas) + Cooling (elec), kWh")
    ax.set_title(f"Energy Use\n{kwh_savings_pct:.1f}% reduction")
    for b in bars:
        ax.text(b.get_x() + b.get_width() / 2, b.get_height(), f"{b.get_height():.0f}",
                 ha="center", va="bottom", fontsize=10)

    ax = axes[1]
    bars = ax.bar(labels, [baseline["total_comfort_violation_hours"], optimized["total_comfort_violation_hours"]],
                   color=["#94a3b8", "#3b82f6"])
    ax.set_ylabel("Occupied Zone-Hours Outside Comfort Band (20-25C)")
    ax.set_title("Thermal Comfort Violations")
    for b in bars:
        ax.text(b.get_x() + b.get_width() / 2, b.get_height(), f"{int(b.get_height())}",
                 ha="center", va="bottom", fontsize=10)

    fig.suptitle("Autonomous Building Control: Baseline vs AI Closed-Loop", fontsize=13, fontweight="bold")
    fig.tight_layout()
    out_png = RUNS_DIR / "dashboard.png"
    fig.savefig(out_png, dpi=150)

    print(json.dumps(summary, indent=2))
    print(f"\nSaved chart to {out_png}")
    return summary


if __name__ == "__main__":
    build_dashboard()
