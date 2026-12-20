"""The three agents: investigator, fixer and task agent.

Each is the generic loop from loop.py with its own prompt, tools and terminal tool. The important
design choice: agents *propose*, the pipeline *verifies*. The fixer saying "tests pass" is not trusted;
the pipeline re-runs the suite itself before anything is committed.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field

from vigil.agent import prompts
from vigil.agent.loop import AgentResult, run_agent
from vigil.config import Settings
from vigil.llm.base import LLMClient
from vigil.models import Diagnosis, Incident, Task
from vigil.tools.base import Tool, ToolRegistry
from vigil.tools.code import Workspace, read_only_code_tools, write_code_tools
from vigil.tools.telemetry import TelemetryBackend, telemetry_tools


# -- terminal tool schemas --------------------------------------------------------------------------
class SubmitFix(BaseModel):
    success: bool
    summary: str = Field(description="What you changed and why, for the PR description.")
    test_added: bool = Field(description="Whether you added a regression test.")
    notes: str = Field("", description="Anything a reviewer should double-check.")


class AskClarification(BaseModel):
    context: str = Field(description="One or two sentences on what you understood so far.")
    questions: list[str] = Field(min_length=1, max_length=3,
                                 description="Specific questions, each with your proposed default.")


class SubmitChange(BaseModel):
    success: bool
    summary: str = Field(description="What you implemented, for the PR description.")
    test_added: bool
    notes: str = ""


Emit = Callable[[str], None]


# -- investigator --------------------------------------------------------------------------------------
def incident_brief(incident: Incident) -> str:
    lines = [
        f"ALERT: {incident.title}",
        f"Status: {incident.status} | Source: {incident.source} | Severity: {incident.severity or 'n/a'}",
        f"Started: {incident.started_at.isoformat() if incident.started_at else 'unknown'}",
        f"Service: {incident.service}",
    ]
    if incident.description:
        lines.append(f"Description: {incident.description}")
    if incident.labels:
        lines.append(f"Labels: {json.dumps(incident.labels)}")
    if incident.annotations:
        lines.append(f"Annotations: {json.dumps(incident.annotations)}")
    if incident.url:
        lines.append(f"Link: {incident.url}")
    return "\n".join(lines)


def investigate(llm: LLMClient, settings: Settings, incident: Incident, telemetry: TelemetryBackend,
                ws: Workspace, emit: Emit | None = None) -> tuple[Diagnosis | None, AgentResult]:
    registry = ToolRegistry(settings.max_tool_output_chars).extend(
        telemetry_tools(telemetry) + read_only_code_tools(ws)
        + [Tool("submit_diagnosis", "Submit your final diagnosis.", Diagnosis)]
    )
    system = prompts.INVESTIGATOR.format(service=ws.service.name, service_path=ws.service.path)
    messages: list[dict[str, Any]] = [{"role": "user", "content": incident_brief(incident)}]
    result = run_agent(llm, system, messages, registry, {"submit_diagnosis"}, settings.max_investigation_steps, emit)
    return (result.terminal_args if result.terminal_tool == "submit_diagnosis" else None), result


# -- fixer -----------------------------------------------------------------------------------------------
def fix(llm: LLMClient, settings: Settings, incident: Incident, diagnosis: Diagnosis, ws: Workspace,
        emit: Emit | None = None) -> tuple[SubmitFix | None, AgentResult, bool, str, int]:
    """Run the fixer, verify with a real test run, and give it max_fix_attempts tries.

    Returns (submission, last agent result, tests_passed, test_output, attempts)."""
    registry = ToolRegistry(settings.max_tool_output_chars).extend(
        read_only_code_tools(ws) + write_code_tools(ws)
        + [Tool("submit_fix", "Submit your fix when the full test suite passes.", SubmitFix)]
    )
    system = prompts.FIXER.format(service=ws.service.name, service_path=ws.service.path,
                                  test_command=ws.service.test_command)
    messages: list[dict[str, Any]] = [{"role": "user", "content": (
        incident_brief(incident) + "\n\nDIAGNOSIS:\n" + diagnosis.model_dump_json(indent=2)
    )}]
    attempts, tests_passed, output, submission, result = 0, False, "", None, None
    while attempts < settings.max_fix_attempts:
        attempts += 1
        result = run_agent(llm, system, messages, registry, {"submit_fix"}, settings.max_fix_steps, emit)
        if result.terminal_tool != "submit_fix":
            break
        submission = result.terminal_args
        if not submission.success:
            break
        if not ws.changed_files():
            messages.append(_tool_reply(result, "REJECTED: there are no changes in the workspace."))
            continue
        tests_passed, output = ws.run_tests()  # verify independently of what the agent claims
        if tests_passed:
            break
        if emit:
            emit(f"verification failed on attempt {attempts}")
        messages.append(_tool_reply(result, "REJECTED: the test suite fails when run independently:\n"
                                    + "\n".join(output.splitlines()[-60:])))
    return submission, result, tests_passed, output, attempts


# -- task agent --------------------------------------------------------------------------------------------
def task_brief(task: Task) -> str:
    parts = [f"TICKET {task.key} ({task.issue_type}): {task.summary}", "", task.description or "(no description)"]
    if task.comments:
        parts.append("\nCOMMENTS:")
        parts += [f"- {c.author}: {c.body}" for c in task.comments[-10:]]
    if task.linked_issues:
        parts.append("\nLINKED ISSUES: " + ", ".join(task.linked_issues))
    return "\n".join(parts)


def task_registry(settings: Settings, ws: Workspace) -> ToolRegistry:
    return ToolRegistry(settings.max_tool_output_chars).extend(
        read_only_code_tools(ws) + write_code_tools(ws) + [
            Tool("ask_clarification", "Ask the team questions in chat and pause until they answer.",
                 AskClarification),
            Tool("submit_change", "Submit your change when the full test suite passes.", SubmitChange),
        ]
    )


def run_task(llm: LLMClient, settings: Settings, task: Task, ws: Workspace, messages: list[dict[str, Any]] | None,
             emit: Emit | None = None) -> AgentResult:
    """Start (messages=None) or resume (messages = saved conversation ending with the answer) a task."""
    registry = task_registry(settings, ws)
    system = prompts.TASK.format(key=task.key, service=ws.service.name, service_path=ws.service.path,
                                 test_command=ws.service.test_command)
    if messages is None:
        messages = [{"role": "user", "content": task_brief(task)}]
    return run_agent(llm, system, messages, registry, {"ask_clarification", "submit_change"},
                     settings.max_fix_steps, emit)


def _tool_reply(result: AgentResult, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": result.terminal_call_id, "name": result.terminal_tool, "content": content}
