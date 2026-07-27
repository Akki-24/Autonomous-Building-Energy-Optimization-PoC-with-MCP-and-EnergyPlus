"""
idf_tools.py
------------
Low-level bridge between Python and EnergyPlus, built for the real DOE
Commercial Reference Building: RefBldgSmallOfficeNew2004.

Building facts (discovered by inspecting the actual IDF, not assumed):
  - 6 zones: Attic (unconditioned) + Core_ZN + Perimeter_ZN_1..4 (conditioned)
  - Each conditioned zone has its own PSZ-AC (packaged single-zone AC) system,
    but ALL FIVE share the same two setpoint schedules:
      HTGSETP_SCH  (heating setpoint, ThermostatSetpoint:DualSetpoint)
      CLGSETP_SCH  (cooling setpoint, ThermostatSetpoint:DualSetpoint)
    -> one schedule edit affects the whole building, which is exactly the
       kind of building-wide control action the LLM should be reasoning
       about.
  - Heating = Coil:Heating:Fuel (natural gas). Cooling = Coil:Cooling:DX:
    SingleSpeed (electric). Metered via Output:Meter "Heating:NaturalGas"
    and "Cooling:Electricity" (already present in the file).

Tool functions exposed to the LLM (via mcp_server.py):
  - run_simulation()        : execute EnergyPlus, return success/errors
  - read_metrics()          : parsed energy (gas+elec, kWh) + comfort stats
  - read_error_log()        : just the warnings/severe errors
  - set_heating_schedule()  : rewrite HTGSETP_SCH
  - set_cooling_schedule()  : rewrite CLGSETP_SCH
  - reset_to_baseline()     : restore the untouched baseline.idf
"""

import csv
import os
import shutil
import subprocess
import time
import pathlib
from eppy.modeleditor import IDF

# ---------------------------------------------------------------------------
PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
ENERGYPLUS_DIR = pathlib.Path(os.environ.get("ENERGYPLUS_DIR", "/usr/local/EnergyPlus-26-1-0"))
_exe_candidates = [ENERGYPLUS_DIR / "energyplus.exe", ENERGYPLUS_DIR / "energyplus"]
ENERGYPLUS_EXE = next((p for p in _exe_candidates if p.exists()), _exe_candidates[0])
IDD_PATH = PROJECT_ROOT / "models" / "Energy+.idd"

BASELINE_IDF = PROJECT_ROOT / "models" / "baseline.idf"
WORKING_IDF = PROJECT_ROOT / "models" / "working.idf"
WEATHER_FILE = PROJECT_ROOT / "weather" / "chicago.epw"

RUNS_DIR = PROJECT_ROOT / "runs"

# The 5 conditioned zones (Attic is unconditioned -- no thermostat -- so it's
# excluded from the comfort calculation).
CONDITIONED_ZONES = ["CORE_ZN", "PERIMETER_ZN_1", "PERIMETER_ZN_2", "PERIMETER_ZN_3", "PERIMETER_ZN_4"]

COMFORT_MIN_C = 20.0  # occupied-hours office comfort band; see docs/ARCHITECTURE.md
COMFORT_MAX_C = 25.0

J_PER_KWH = 3_600_000.0

IDF.setiddname(str(IDD_PATH))


def reset_to_baseline() -> str:
    shutil.copyfile(BASELINE_IDF, WORKING_IDF)
    return f"working.idf reset from baseline ({BASELINE_IDF.name})"


def run_simulation(iteration_label: str = None) -> dict:
    if not iteration_label:
        # Small models sometimes forget to pass this argument -- auto-generate
        # a unique label instead of crashing, and report it back so the LLM
        # can refer to it in the next read_metrics call.
        iteration_label = f"run_{int(time.time() * 1000)}"

    out_dir = RUNS_DIR / iteration_label
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if not WORKING_IDF.exists():
        reset_to_baseline()
    for stale_ext in (".rvi", ".mvi"):
        stale_file = WORKING_IDF.with_suffix(stale_ext)
        if stale_file.exists():
            stale_file.unlink()
    cmd = [str(ENERGYPLUS_EXE), "-w", str(WEATHER_FILE), "-d", str(out_dir), "-r", str(WORKING_IDF)]
    stdout_log = out_dir / "_stdout.log"

    with open(stdout_log, "w") as logf:
        subprocess.run(cmd,  stdin=subprocess.DEVNULL, stdout=logf,
                        stderr=subprocess.STDOUT, timeout=1800)

    stdout_text = stdout_log.read_text(errors="ignore") if stdout_log.exists() else ""
    csv_path = out_dir / "eplusout.csv"

    # Authoritative success signal: EnergyPlus's own completion line, not the
    # process return code (which can be unreliable across its helper
    # subprocesses on Windows) and not bare CSV existence (which can lag
    # slightly behind process exit due to antivirus/filesystem scanning).
    completed_ok = "energyplus completed successfully" in stdout_text.lower()
    has_fatal = "**fatal**" in stdout_text.lower()

    # Give the filesystem a brief moment to catch up if EnergyPlus reported
    # success but the CSV isn't visible yet.
    if completed_ok and not has_fatal:
        for _ in range(10):
            if csv_path.exists():
                break
            time.sleep(0.5)

    success = completed_ok and not has_fatal and csv_path.exists()

    if completed_ok and not has_fatal and not csv_path.exists():
        message = "EnergyPlus completed successfully but eplusout.csv was not found (possible filesystem/antivirus delay) -- try read_metrics again in a moment, or rerun this iteration."
    elif not success:
        message = "Simulation failed"
    else:
        message = "Simulation completed"

    return {
        "success": success,
        "iteration_label": iteration_label,
        "run_dir": str(out_dir),
        "message": message,
        "stdout_tail": stdout_text[-800:],
    }


def read_error_log(iteration_label: str) -> dict:
    err_path = RUNS_DIR / iteration_label / "eplusout.err"
    if not err_path.exists():
        return {"found": False, "issues": []}
    issues = []
    with open(err_path, "r", errors="ignore") as f:
        for line in f:
            if "** Warning **" in line or "** Severe **" in line or "**Fatal**" in line:
                issues.append(line.strip())
    return {"found": True, "issue_count": len(issues), "issues": issues[:30]}


def read_metrics(iteration_label: str) -> dict:
    """Parse eplusout.csv: total heating (gas) + cooling (electric) energy in
    kWh, plus per-zone and aggregate comfort-band violation hours across the
    5 conditioned zones."""
    csv_path = RUNS_DIR / iteration_label / "eplusout.csv"
    if not csv_path.exists():
        return {"success": False, "message": "No output CSV found for this iteration"}

    heating_j, cooling_j = [], []
    zone_temp_cols = {}
    zone_violation_hours = {z: 0 for z in CONDITIONED_ZONES}
    total_rows = 0
    hourly_profile = []

    with open(csv_path, "r") as f:
        reader = csv.DictReader(f)
        cols = reader.fieldnames
        heat_col = next((c for c in cols if c.startswith("Heating:NaturalGas")), None)
        cool_col = next((c for c in cols if c.startswith("Cooling:Electricity")), None)
        for z in CONDITIONED_ZONES:
            match = next((c for c in cols if c.upper().startswith(z + ":ZONE MEAN AIR TEMPERATURE")), None)
            zone_temp_cols[z] = match
        outdoor_col = next((c for c in cols if "Site Outdoor Air Drybulb" in c), None)
        occ_col = next((c for c in cols if "BLDG_OCC_SCH" in c and "Schedule Value" in c), None)

        for i, row in enumerate(reader):
            try:
                h = float(row[heat_col]) if heat_col and row[heat_col] not in ("", None) else 0.0
                c = float(row[cool_col]) if cool_col and row[cool_col] not in ("", None) else 0.0
                o = float(row[outdoor_col]) if outdoor_col else None
            except (ValueError, TypeError, KeyError):
                continue
            heating_j.append(h)
            cooling_j.append(c)
            total_rows += 1

            # Only occupied hours count toward the comfort constraint --
            # nighttime/weekend setback with nobody in the building is
            # correct energy-saving behavior, not a comfort violation.
            is_occupied = True
            if occ_col:
                try:
                    is_occupied = float(row[occ_col]) > 0.05
                except (ValueError, TypeError):
                    is_occupied = True

            row_zone_temps = {}
            for z, col in zone_temp_cols.items():
                if col is None:
                    continue
                try:
                    t = float(row[col])
                except (ValueError, TypeError):
                    continue
                row_zone_temps[z] = round(t, 2)
                if is_occupied and (t < COMFORT_MIN_C or t > COMFORT_MAX_C):
                    zone_violation_hours[z] += 1

            if i % 6 == 0:  # downsample for the LLM's context budget
                hourly_profile.append({"hour": i, "outdoor_c": o, "heating_j": round(h, 0),
                                        "cooling_j": round(c, 0), **{f"{z.lower()}_c": row_zone_temps.get(z) for z in CONDITIONED_ZONES}})

    if total_rows == 0:
        return {"success": False, "message": "CSV had no usable rows"}

    heating_kwh = sum(heating_j) / J_PER_KWH
    cooling_kwh = sum(cooling_j) / J_PER_KWH

    return {
        "success": True,
        "total_heating_kwh": round(heating_kwh, 2),
        "total_cooling_kwh": round(cooling_kwh, 2),
        "total_energy_kwh": round(heating_kwh + cooling_kwh, 2),
        "comfort_band_c": [COMFORT_MIN_C, COMFORT_MAX_C],
        "comfort_violation_hours_by_zone": zone_violation_hours,
        "total_comfort_violation_hours": sum(zone_violation_hours.values()),
        "total_hours_simulated": total_rows,
        "sample_hourly_profile": hourly_profile,
    }


# def _set_named_schedule(schedule_name: str, hourly_setpoints_c: dict) -> dict:
#     """Rewrite a Schedule:Compact object (identified by name) with a new
#     hour-by-hour value profile applied to every day (simplification vs. the
#     original's weekday/Saturday/holiday structure -- documented trade-off,
#     see docs/ARCHITECTURE.md)."""
#     if not WORKING_IDF.exists():
#         reset_to_baseline()

#     idf = IDF(str(WORKING_IDF))
#     sched = idf.getobject("SCHEDULE:COMPACT", schedule_name)
#     if sched is None:
#         return {"success": False, "message": f"Schedule '{schedule_name}' not found in working.idf"}

#     hours = sorted(int(h) for h in hourly_setpoints_c.keys())
#     if not hours or hours[0] != 0:
#         return {"success": False, "message": "hourly_setpoints_c must include a value starting at hour 0"}

#     new_fields = ["Through: 12/31", "For: AllDays"]
#     for idx, h in enumerate(hours):
#         end_hour = hours[idx + 1] if idx + 1 < len(hours) else 24
#         value = hourly_setpoints_c[str(h)]
#         new_fields.append(f"Until: {end_hour:02d}:00")
#         new_fields.append(round(float(value), 2))

#     header_len = 3  # [objtype, Name, Schedule Type Limits Name]
#     while len(sched.fieldvalues) > header_len:
#         sched.fieldvalues.pop()
#     for val in new_fields:
#         sched.fieldvalues.append(val)

#     idf.save()
#     return {"success": True, "message": f"{schedule_name} updated with {len(hours)} setpoint changes",
#             "applied_schedule": hourly_setpoints_c}
def _set_named_schedule(schedule_name: str, hourly_setpoints_c: dict, day_type_match: str = "weekdays") -> dict:
    """Rewrite ONLY the day-type block matching `day_type_match` (default:
    the 'Weekdays' block) inside a Schedule:Compact object, leaving every
    other block (Saturday, WinterDesignDay, AllOtherDays/Sunday, etc.)
    byte-for-byte untouched. This is the fix for the earlier bug where
    'For: AllDays' silently overwrote the weekend/holiday setback too."""
    if not WORKING_IDF.exists():
        reset_to_baseline()

    idf = IDF(str(WORKING_IDF))
    sched = idf.getobject("SCHEDULE:COMPACT", schedule_name)
    if sched is None:
        return {"success": False, "message": f"Schedule '{schedule_name}' not found in working.idf"}

    fields = list(sched.fieldvalues)
    header_len = 3            # [objtype, Name, Schedule Type Limits Name]
    body = fields[header_len + 1:]   # skip "Through: 12/31" too (index header_len)

    block_starts = [i for i, v in enumerate(body)
                    if isinstance(v, str) and v.strip().startswith("For:")]
    block_starts.append(len(body))

    target = next((i for i in range(len(block_starts) - 1)
                    if day_type_match.lower() in body[block_starts[i]].lower()), None)
    if target is None:
        available = [body[block_starts[i]] for i in range(len(block_starts) - 1)]
        return {"success": False,
                "message": f"No '{day_type_match}' block found in {schedule_name}. Available day-types: {available}"}

    original_label = body[block_starts[target]]  # e.g. "For: Weekdays SummerDesignDay" - keep verbatim

    hours = sorted(int(h) for h in hourly_setpoints_c.keys())
    if not hours or hours[0] != 0:
        return {"success": False, "message": "hourly_setpoints_c must include a value starting at hour 0"}

    new_segment = [original_label]
    for idx, h in enumerate(hours):
        end_hour = hours[idx + 1] if idx + 1 < len(hours) else 24
        new_segment.append(f"Until: {end_hour:02d}:00")
        new_segment.append(round(float(hourly_setpoints_c[str(h)]), 2))

    new_body = body[:block_starts[target]] + new_segment + body[block_starts[target + 1]:]
    new_fields = fields[:header_len + 1] + new_body

    while len(sched.fieldvalues) > 0:
        sched.fieldvalues.pop()
    for v in new_fields:
        sched.fieldvalues.append(v)

    idf.save()
    return {
        "success": True,
        "message": f"{schedule_name}: '{original_label.strip()}' block updated with {len(hours)} setpoint "
                   f"changes. All other day-types (Saturday/weekend/holiday setback) left untouched.",
        "applied_schedule": hourly_setpoints_c,
        "day_type_updated": original_label.strip(),
    }


def set_heating_schedule(hourly_setpoints_c: dict) -> dict:
    """Update HTGSETP_SCH's Weekdays block only (applies to all 5 conditioned zones)."""
    return _set_named_schedule("HTGSETP_SCH", hourly_setpoints_c, day_type_match="weekdays")


def set_cooling_schedule(hourly_setpoints_c: dict) -> dict:
    """Update CLGSETP_SCH's Weekdays block only (applies to all 5 conditioned zones)."""
    return _set_named_schedule("CLGSETP_SCH", hourly_setpoints_c, day_type_match="weekdays")

# def set_heating_schedule(hourly_setpoints_c: dict) -> dict:
#     """Update HTGSETP_SCH (applies to all 5 conditioned zones)."""
#     return _set_named_schedule("HTGSETP_SCH", hourly_setpoints_c)


# def set_cooling_schedule(hourly_setpoints_c: dict) -> dict:
#     """Update CLGSETP_SCH (applies to all 5 conditioned zones)."""
#     return _set_named_schedule("CLGSETP_SCH", hourly_setpoints_c)


def get_baseline_reference() -> dict:
    """The building's original, un-optimized weekday/weekend setback
    schedule, for context on what the AI strategy is trying to beat."""
    return {
        "heating_schedule_original": "Weekdays: 15.6C nights -> 21.0C 06:00-22:00 -> 15.6C. Sat: 15.6C -> 21.0C 06:00-18:00 -> 15.6C. Sun/holidays: flat 15.6C.",
        "cooling_schedule_original": "Weekdays: 26.7C nights -> 24.0C 06:00-22:00 -> 26.7C. Sat: 26.7C -> 24.0C 06:00-18:00 -> 26.7C. Sun/holidays: flat 26.7C.",
        "note": "This is already a reasonably good setback schedule (DOE reference default). Your goal is to beat its total_energy_kwh from read_metrics without increasing total_comfort_violation_hours much. IMPORTANT: comfort is only checked during OCCUPIED hours (per the building's real occupancy schedule) -- nighttime/weekend setback with nobody in the building is not a violation, so don't be afraid of low setback temperatures overnight.",
    }
