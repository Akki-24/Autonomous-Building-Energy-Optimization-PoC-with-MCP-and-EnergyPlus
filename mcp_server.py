# """
# mcp_server.py
# --------------
# Exposes the EnergyPlus control functions in tools/idf_tools.py as a proper
# MCP (Model Context Protocol) server, per the hackathon requirement:

#     "Implement an MCP Server or custom agentic tools. The LLM must use
#     these tools to parse files, extract runtime errors, and execute tasks
#     without human code modification."

# Run standalone for debugging:
#     python mcp_server.py

# In production this is launched as a subprocess by agent/agent_loop.py via
# the MCP stdio transport, and the LLM (through Ollama's tool-calling API)
# decides which of these tools to call and with what arguments.
# """

# import asyncio
# import json
# import sys
# from pathlib import Path

# sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
# import idf_tools as t  # noqa: E402

# from mcp.server import Server
# from mcp.server.stdio import stdio_server
# from mcp.types import Tool, TextContent

# server = Server("energyplus-control")

# TOOLS = [
#     Tool(
#         name="reset_to_baseline",
#         description="Reset the working building model back to the untouched baseline (flat 20C setpoint). Call this once at the start of an optimization session.",
#         inputSchema={"type": "object", "properties": {}},
#     ),
#     Tool(
#         name="run_simulation",
#         description="Run EnergyPlus on the current working model and produce output files. Must be called after any setpoint change to see its effect.",
#         inputSchema={
#             "type": "object",
#             "properties": {
#                 "iteration_label": {"type": "string", "description": "Unique label for this run, e.g. 'iteration_1'. Optional -- if omitted, one is auto-generated and returned in the result."}
#             },
#         },
#     ),
#     Tool(
#         name="read_metrics",
#         description="Parse the results of a completed simulation run: total heating energy (kWh), zone temperature stats, and comfort-band violation hours.",
#         inputSchema={
#             "type": "object",
#             "properties": {"iteration_label": {"type": "string"}},
#             "required": ["iteration_label"],
#         },
#     ),
#     Tool(
#         name="read_error_log",
#         description="Extract Warning/Severe/Fatal lines from a run's EnergyPlus error log. Call this if run_simulation reports failure.",
#         inputSchema={
#             "type": "object",
#             "properties": {"iteration_label": {"type": "string"}},
#             "required": ["iteration_label"],
#         },
#     ),
#     Tool(
#         name="set_heating_schedule",
#         description=(
#             "Update the building's hourly HEATING setpoint schedule (HTGSETP_SCH), applied to all 5 conditioned zones "
#             "(Core + 4 Perimeter). Provide a dict mapping hour-of-day (0-23, string keys, must include '0') to a target "
#             "temperature in Celsius. The setpoint holds at that value until the next specified hour. "
#             "Example: {'0': 15.6, '6': 21.0, '22': 15.6} means 15.6C from midnight, 21.0C from 6am, back to 15.6C from 10pm."
#         ),
#         inputSchema={
#             "type": "object",
#             "properties": {"hourly_setpoints_c": {"type": "object", "description": "Map of hour-string -> temperature Celsius"}},
#             "required": ["hourly_setpoints_c"],
#         },
#     ),
#     Tool(
#         name="set_cooling_schedule",
#         description=(
#             "Update the building's hourly COOLING setpoint schedule (CLGSETP_SCH), applied to all 5 conditioned zones. "
#             "Same format as set_heating_schedule but for the cooling setpoint (higher = less AC use). "
#             "Example: {'0': 26.7, '6': 24.0, '22': 26.7}."
#         ),
#         inputSchema={
#             "type": "object",
#             "properties": {"hourly_setpoints_c": {"type": "object", "description": "Map of hour-string -> temperature Celsius"}},
#             "required": ["hourly_setpoints_c"],
#         },
#     ),
#     Tool(
#         name="get_baseline_reference",
#         description="Get the baseline strategy's fixed setpoint, to know what the AI-driven strategy must beat.",
#         inputSchema={"type": "object", "properties": {}},
#     ),
# ]


# @server.list_tools()
# async def list_tools():
#     return TOOLS


# @server.call_tool()
# async def call_tool(name: str, arguments: dict):
#     dispatch = {
#         "reset_to_baseline": lambda: t.reset_to_baseline(),
#         "run_simulation": lambda: t.run_simulation(arguments.get("iteration_label")),
#         "read_metrics": lambda: t.read_metrics(arguments["iteration_label"]),
#         "read_error_log": lambda: t.read_error_log(arguments["iteration_label"]),
#         "set_heating_schedule": lambda: t.set_heating_schedule(arguments["hourly_setpoints_c"]),
#         "set_cooling_schedule": lambda: t.set_cooling_schedule(arguments["hourly_setpoints_c"]),
#         "get_baseline_reference": lambda: t.get_baseline_reference(),
#     }
#     if name not in dispatch:
#         return [TextContent(type="text", text=json.dumps({"error": f"Unknown tool {name}"}))]

#     try:
#         result = dispatch[name]()
#     except Exception as e:  # surfaced back to the LLM as a tool result, not a crash
#         result = {"success": False, "error": str(e)}

#     return [TextContent(type="text", text=json.dumps(result, default=str))]


# async def main():
#     async with stdio_server() as (read_stream, write_stream):
#         await server.run(read_stream, write_stream, server.create_initialization_options())


# if __name__ == "__main__":
#     asyncio.run(main())




"""
mcp_server.py
--------------
Exposes the EnergyPlus control functions in tools/idf_tools.py as a proper
MCP (Model Context Protocol) server, per the hackathon requirement:

    "Implement an MCP Server or custom agentic tools. The LLM must use
    these tools to parse files, extract runtime errors, and execute tasks
    without human code modification."

Run standalone for debugging:
    python mcp_server.py

In production this is launched as a subprocess by agent/agent_loop.py via
the MCP stdio transport, and the LLM (through Ollama's tool-calling API)
decides which of these tools to call and with what arguments.
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
import idf_tools as t  # noqa: E402

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

server = Server("energyplus-control")

TOOLS = [
    Tool(
        name="reset_to_baseline",
        description="Reset the working building model back to the untouched baseline (original weekday/Saturday/Sunday setback schedule). Call this once at the start of an optimization session.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="run_simulation",
        description="Run EnergyPlus on the current working model and produce output files. Must be called after any setpoint change to see its effect.",
        inputSchema={
            "type": "object",
            "properties": {
                "iteration_label": {"type": "string", "description": "Unique label for this run, e.g. 'iteration_1'. Optional -- if omitted, one is auto-generated and returned in the result."}
            },
        },
    ),
    Tool(
        name="read_metrics",
        description="Parse the results of a completed simulation run: total heating energy (kWh), zone temperature stats, and comfort-band violation hours.",
        inputSchema={
            "type": "object",
            "properties": {"iteration_label": {"type": "string"}},
            "required": ["iteration_label"],
        },
    ),
    Tool(
        name="read_error_log",
        description="Extract Warning/Severe/Fatal lines from a run's EnergyPlus error log. Call this if run_simulation reports failure.",
        inputSchema={
            "type": "object",
            "properties": {"iteration_label": {"type": "string"}},
            "required": ["iteration_label"],
        },
    ),
    Tool(
        name="set_heating_schedule",
        description=(
            "Update the building's WEEKDAY heating setpoint schedule (HTGSETP_SCH), applied to all 5 "
            "conditioned zones (Core + 4 Perimeter). Only the 'Weekdays' day-type block is changed -- "
            "Saturday, Sunday/holiday, and design-day setback blocks are left exactly as in the baseline, "
            "since there is no comfort reason to touch them (nobody occupies the building then). Provide a "
            "dict mapping hour-of-day (0-23, string keys, must include '0') to a target temperature in "
            "Celsius. The setpoint holds at that value until the next specified hour. "
            "Example: {'0': 15.6, '6': 21.0, '22': 15.6} means 15.6C from midnight, 21.0C from 6am, back to "
            "15.6C from 10pm -- but only on weekdays."
        ),
        inputSchema={
            "type": "object",
            "properties": {"hourly_setpoints_c": {"type": "object", "description": "Map of hour-string -> temperature Celsius"}},
            "required": ["hourly_setpoints_c"],
        },
    ),
    Tool(
        name="set_cooling_schedule",
        description=(
            "Update the building's WEEKDAY cooling setpoint schedule (CLGSETP_SCH), applied to all 5 "
            "conditioned zones. Same format and same weekday-only scope as set_heating_schedule (higher "
            "value = less AC use). Saturday/Sunday/holiday cooling setback is left untouched. "
            "Example: {'0': 26.7, '6': 24.0, '22': 26.7}."
        ),
        inputSchema={
            "type": "object",
            "properties": {"hourly_setpoints_c": {"type": "object", "description": "Map of hour-string -> temperature Celsius"}},
            "required": ["hourly_setpoints_c"],
        },
    ),
    Tool(
        name="get_baseline_reference",
        description="Get the baseline strategy's fixed setpoint, to know what the AI-driven strategy must beat.",
        inputSchema={"type": "object", "properties": {}},
    ),
]


@server.list_tools()
async def list_tools():
    return TOOLS


@server.call_tool()
async def call_tool(name: str, arguments: dict):
    dispatch = {
        "reset_to_baseline": lambda: t.reset_to_baseline(),
        "run_simulation": lambda: t.run_simulation(arguments.get("iteration_label")),
        "read_metrics": lambda: t.read_metrics(arguments["iteration_label"]),
        "read_error_log": lambda: t.read_error_log(arguments["iteration_label"]),
        "set_heating_schedule": lambda: t.set_heating_schedule(arguments["hourly_setpoints_c"]),
        "set_cooling_schedule": lambda: t.set_cooling_schedule(arguments["hourly_setpoints_c"]),
        "get_baseline_reference": lambda: t.get_baseline_reference(),
    }
    if name not in dispatch:
        return [TextContent(type="text", text=json.dumps({"error": f"Unknown tool {name}"}))]

    try:
        result = dispatch[name]()
    except Exception as e:  # surfaced back to the LLM as a tool result, not a crash
        result = {"success": False, "error": str(e)}

    return [TextContent(type="text", text=json.dumps(result, default=str))]


async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())