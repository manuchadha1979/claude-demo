"""Coordinator + subagents with the Claude Agent SDK: invocation and context passing.

What this demonstrates (one numbered note per exam requirement):
    1. The coordinator is a query() call whose options list "Agent" in
       allowed_tools and declare the subagents under options.agents.
    2. Two scoped subagents (AgentDefinition): web_search (search tools only)
       and doc_analysis (file-reading tools only), plus a synthesizer with NO tools.
    3. A Finding schema that separates content (claim, analysis) from metadata
       (source_url, document_name, page_number, confidence, retrieved_by).
    4. The coordinator passes the COMPLETE findings JSON, metadata intact, into
       the synthesizer's prompt.
    5. verify_attribution() checks, in code, that every claim in the report is
       cited, and that the metadata really reached the synthesizer.
    6. The coordinator is told to emit BOTH research Agent calls in ONE response;
       the script checks that they really arrived in the same assistant message.

GATEWAY LESSONS carried over from claude-cert-multi-agent-orchestration.py:
    - Model: only claude-sonnet-5-5 is allowed (412 model_not_allowed_error for
      MODELS[0]). It is pinned for the coordinator AND the subagents.
    - Auth: the gateway wants an Okta JWT as a Bearer token, not an API key.
      We reuse get_anthropic_client() and hand its credential to the Claude Code
      subprocess via env (ANTHROPIC_AUTH_TOKEN); ANTHROPIC_BASE_URL is inherited.
    - 446 guardrail: the SDK's BUNDLED Claude Code CLI (2.1.177 in
      claude_agent_sdk 0.2.101) is too old for the gateway's tool-search check.
      We point the SDK at a newer installed CLI via cli_path (see find_cli()).
      The guide recommends >= 2.1.293.
    - Managed policy denies WebFetch, so the web agent uses WebSearch only.
    - Forced tool_choice (400) and bare tools (446 guardrail) are raw-API issues;
      the Agent SDK drives the tool loop itself, so we never set tool_choice and
      ask for structure through prompts + code-side validation instead.
    - Truncation returns empty/partial output, so every parse is validated and
      failures are reported loudly instead of surfacing as a KeyError.
"""

import asyncio
import glob
import json
import os
import re
import shutil
import sys
from pathlib import Path

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    query,
)

from anthropic_chat import get_anthropic_client

MODEL = "claude-sonnet-5-5"
HERE = Path(__file__).resolve().parent
DOCS_DIR = HERE / "sample_docs"

# =====================================================================
# 3. Structured output format: content separated from metadata
# =====================================================================

FINDING_SCHEMA = {
    "type": "object",
    "properties": {
        # --- content ---
        "claim": {"type": "string", "description": "One factual statement."},
        "analysis": {"type": "string", "description": "Short supporting explanation."},
        # --- metadata ---
        "source_url": {"type": ["string", "null"], "description": "URL (web findings)."},
        "source_title": {"type": ["string", "null"], "description": "Page title (web findings)."},
        "document_name": {"type": ["string", "null"], "description": "File name (document findings)."},
        "page_number": {"type": ["integer", "null"], "description": "Page in the document."},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "retrieved_by": {"type": "string", "enum": ["web_search", "doc_analysis"]},
    },
    "required": ["claim", "analysis", "confidence", "retrieved_by"],
}
CONTENT_FIELDS = ("claim", "analysis")
METADATA_FIELDS = ("source_url", "source_title", "document_name", "page_number", "confidence", "retrieved_by")

FINDING_INSTRUCTIONS = (
    "Return your result as ONE fenced ```json block containing a JSON array of "
    "Finding objects and nothing else. Each Finding follows this JSON schema:\n"
    f"{json.dumps(FINDING_SCHEMA, indent=2)}\n"
    "Never invent a source. If you cannot attribute a claim, leave it out."
)

# =====================================================================
# 2. Subagent definitions (description + prompt + restricted tools)
# =====================================================================

"""
With the Anthropic SDK (claude-cert-multi-agent-orchestration file), you build the API request, so you add the search tool and the defer_loading flags. With claude_agent_sdk, the SDK starts the bundled Claude Code binary, and Claude Code builds the request. It adds the tool_search_tool_regex_20251119 entry and the defer_loading: true flags itself.
tools=["Read", "Grep", "Glob"] is an allowlist for the subagent. It says which tools this subagent may use. It isn't an API tool definition like the tools=[...] list in the Anthropic SDK. You're choosing from tools Claude Code already has, and you aren't writing schemas.

"""
WEB_SEARCH_AGENT = AgentDefinition(
    description="Searches the web and returns findings with source URLs and page titles.",
    prompt=(
        "You are a web research specialist. Use ONLY your search tools. For every "
        "claim record the exact source_url and the page title (source_title); set "
        "document_name and page_number to null and retrieved_by to 'web_search'.\n\n"
        + FINDING_INSTRUCTIONS
    ),
    tools=["WebSearch"],  # search tools only (WebFetch is denied by managed policy)
    model="inherit",
)

"""
With the Anthropic SDK (claude-cert-multi-agent-orchestration file), you build the API request, so you add the search tool and the defer_loading flags. With claude_agent_sdk, the SDK starts the bundled Claude Code binary, and Claude Code builds the request. It adds the tool_search_tool_regex_20251119 entry and the defer_loading: true flags itself.
tool
tools=["Read", "Grep", "Glob"] is an allowlist for the subagent. It says which tools this subagent may use. It isn't an API tool definition like the tools=[...] list in the Anthropic SDK. You're choosing from tools Claude Code already has, and you aren't writing schemas.
"""
DOC_ANALYSIS_AGENT = AgentDefinition(
    description="Reads local documents and returns analysis with document names and page references.",
    prompt=(
        f"You are a document analysis specialist. Documents live in {DOCS_DIR}. Use "
        "ONLY your file-reading tools. Pages are marked '--- Page N ---' in the text. "
        "For every claim record document_name and page_number; set source_url and "
        "source_title to null and retrieved_by to 'doc_analysis'.\n\n"
        + FINDING_INSTRUCTIONS
    ),
    tools=["Read", "Grep", "Glob"],  # file reading only
    model="inherit",
)

SYNTHESIZER_AGENT = AgentDefinition(
    description="Merges structured findings from the research agents into one cited report.",
    prompt=(
        "You are a synthesis specialist. You receive a JSON array of Findings with "
        "full metadata. Write a concise report using ONLY those findings. Rules:\n"
        "- Every factual statement is its own bullet ('- ...').\n"
        "- Every bullet ends with a citation copied from that finding's metadata:\n"
        "  web finding:      [Source: <source_url>]\n"
        "  document finding: [Source: <document_name>, p.<page_number>]\n"
        "- Group bullets under '## ' headings. Headings and an intro line are the "
        "only uncited lines.\n"
        "- If a finding has no usable metadata, say so instead of citing it.\n"
        "- Process notes (missing sources, coverage gaps) go under a final "
        "'## Limitations' heading as plain prose, NEVER as bullets."
    ),
    tools=[],  # pure reasoning over the supplied findings
    model="inherit",
)

# =====================================================================
# 1 & 6. Coordinator
# =====================================================================

COORDINATOR_PROMPT = """You are the research coordinator. You delegate; you do not research yourself.

Subagents (use these exact names as subagent_type with the Agent tool):
- web_search: web research, returns Findings with source URLs
- doc_analysis: document analysis, returns Findings with page numbers
- synthesizer: writes the final cited report

WORKFLOW
1. PARALLEL RESEARCH: in a SINGLE response, make BOTH Agent tool calls
   (web_search and doc_analysis) together, in the foreground (never set
   run_in_background). They are independent, so never wait
   for one before starting the other. Give each the research topic and tell it
   to return Findings JSON.
2. Wait for both results. Combine the two JSON arrays into ONE array. Do NOT
   edit, shorten or drop any field of any finding.
3. Call the synthesizer once. Its prompt must contain the COMPLETE combined JSON
   array verbatim (all metadata fields), because the synthesizer has no other
   context.
4. Output the synthesizer's report exactly as returned, with no additions.
Never use WebSearch, Read, Grep or Glob yourself."""


def find_cli() -> str | None:
    """Newest installed Claude Code CLI, or None to fall back to the SDK's bundled one.
    Override with CLAUDE_CLI_PATH."""
    if os.environ.get("CLAUDE_CLI_PATH"):
        return os.environ["CLAUDE_CLI_PATH"]
    candidates = [shutil.which("claude"), os.environ.get("CLAUDE_CODE_EXECPATH")]
    candidates += sorted(glob.glob(os.path.expanduser(
        "~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude")))[::-1]
    return next((c for c in candidates if c and os.path.exists(c)), None)


def build_options(auth_env: dict) -> ClaudeAgentOptions:
    return ClaudeAgentOptions(
        cli_path=find_cli(),
        model=MODEL,
        system_prompt=COORDINATOR_PROMPT,
        # REQUIREMENT 1: "Agent" (alias "Task") must be present or no subagent
        # can be invoked. The research tools are listed only so the subagents'
        # calls are pre-approved in this non-interactive session; the coordinator
        # prompt forbids using them directly.
        allowed_tools=["Agent", "WebSearch", "Read", "Grep", "Glob"],
        disallowed_tools=["Bash", "Write", "Edit"],
        agents={
            "web_search": WEB_SEARCH_AGENT,
            "doc_analysis": DOC_ANALYSIS_AGENT,
            "synthesizer": SYNTHESIZER_AGENT,
        },
        cwd=str(HERE),
        env={
            **auth_env,
            "ANTHROPIC_MODEL": MODEL,
            "CLAUDE_CODE_SUBAGENT_MODEL": MODEL,  # gateway rejects other models
            # Newer CLIs launch Agent calls in the background and return only a
            # "launched" stub; we need the real result as the tool result.
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        },
        max_turns=15,
    )


def get_auth_env() -> dict:
    """Reuse anthropic_chat's auth: Okta JWT via gateway, else Key Vault API key."""
    client = get_anthropic_client()
    if getattr(client, "auth_token", None):
        return {"ANTHROPIC_AUTH_TOKEN": client.auth_token}
    return {"ANTHROPIC_API_KEY": client.api_key}


# =====================================================================
# Sample documents (so doc_analysis has real files with page markers)
# =====================================================================


def ensure_sample_docs() -> None:
    DOCS_DIR.mkdir(exist_ok=True)
    path = DOCS_DIR / "renewable_energy_overview.txt"
    if path.exists():
        return
    path.write_text(
        "--- Page 1 ---\n"
        "Solar photovoltaic capacity grew faster than any other power source in the "
        "2020s, driven by falling module prices.\n\n"
        "--- Page 2 ---\n"
        "Onshore wind is typically the lowest-cost new generation in many regions; "
        "offshore wind offers higher capacity factors at higher capital cost.\n\n"
        "--- Page 3 ---\n"
        "Geothermal provides firm baseload power but is limited to geologically "
        "suitable sites. Enhanced geothermal systems aim to widen that footprint.\n"
    )


# =====================================================================
# 5. Verification (code-side, so failures are traced to the real cause)
# =====================================================================


def parse_findings(text: str) -> list[dict]:
    """Pull the JSON array out of a subagent reply and validate its shape."""
    match = re.search(r"```json\s*(.*?)```", text, re.S) or re.search(r"(\[.*\])", text, re.S)
    if not match:
        raise ValueError("no JSON findings array in subagent output")
    findings = json.loads(match.group(1))
    if not isinstance(findings, list):
        raise ValueError("findings JSON is not an array")
    for f in findings:
        missing = [k for k in FINDING_SCHEMA["required"] if k not in f]
        if missing:
            raise ValueError(f"finding missing required fields {missing}: {f}")
    return findings


def citation_for(f: dict) -> str | None:
    """The exact citation text a finding should produce, or None if unattributable."""
    if f.get("source_url"):
        return f["source_url"]
    if f.get("document_name") and f.get("page_number") is not None:
        return f"{f['document_name']}, p.{f['page_number']}"
    return None


def verify_attribution(report: str, findings: list[dict], synth_prompt: str) -> bool:
    ok = True

    # Step A: did the metadata actually reach the synthesizer? (trace this FIRST;
    # a missing citation is a context-passing bug, not a synthesizer-prompt bug.)
    print("\n[verify] A. metadata passed to synthesizer")
    for f in findings:
        cite = citation_for(f)
        passed = cite is not None and cite.split(", p.")[0] in synth_prompt
        if f.get("page_number") is not None:
            passed = passed and str(f["page_number"]) in synth_prompt
        if not passed:
            ok = False
        print(f"  {'PASS' if passed else 'FAIL'}  {f['retrieved_by']}: {f['claim'][:60]}")

    # Step B: is every factual bullet in the report cited?
    print("[verify] B. every bullet in the report is cited")
    bullets = [l.strip() for l in report.splitlines() if l.strip().startswith(("- ", "* "))]
    uncited = [b for b in bullets if not re.search(r"\[Source:[^\]]+\]", b)]
    for b in uncited:
        print(f"  FAIL  uncited: {b[:80]}")
    if not bullets:
        print("  FAIL  report has no bullets")
    ok = ok and bool(bullets) and not uncited
    print(f"  {len(bullets) - len(uncited)}/{len(bullets)} bullets cited")

    # Step C: do cited sources exist in the findings (no invented sources)?
    print("[verify] C. citations match real findings")
    known = [citation_for(f) for f in findings if citation_for(f)]
    cited = re.findall(r"\[Source:\s*([^\]]+)\]", report)
    bogus = [c for c in cited if not any(k.split(", p.")[0] in c for k in known)]
    for c in bogus:
        print(f"  FAIL  unknown source: {c}")
    ok = ok and not bogus
    print(f"  {len(cited) - len(bogus)}/{len(cited)} citations traceable")
    return ok


# =====================================================================
# Run
# =====================================================================


async def run(topic: str) -> int:
    ensure_sample_docs()
    options = build_options(get_auth_env())

    agent_calls = {}        # tool_use_id -> subagent_type
    spawn_messages = {}     # subagent_type -> id of the assistant message that spawned it
    results = {}            # subagent_type -> raw text result
    synth_prompt = ""
    final_text = ""

    prompt = (
        f"Research topic: {topic}\n"
        f"Documents are in {DOCS_DIR}. Follow your workflow."
    )
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolUseBlock) and block.name in ("Agent", "Task"):
                    sub = block.input.get("subagent_type", "?")
                    agent_calls[block.id] = sub
                    spawn_messages[sub] = message.message_id or id(message)
                    print(f"[coordinator -> {sub}] spawned")
                    if sub == "synthesizer":
                        synth_prompt = block.input.get("prompt", "")
        elif isinstance(message, UserMessage) and isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, ToolResultBlock) and block.tool_use_id in agent_calls:
                    content = block.content
                    if isinstance(content, list):
                        content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
                    results[agent_calls[block.tool_use_id]] = content or ""
                    if os.environ.get("DEBUG_RESULTS"):
                        print(f"[debug] raw {agent_calls[block.tool_use_id]} result: {content!r}"[:1500])
                    print(f"[{agent_calls[block.tool_use_id]} -> coordinator] returned {len(content or '')} chars")
        elif isinstance(message, ResultMessage):
            if message.is_error:
                print(f"[error] {message.result}")
                return 1
            final_text = message.result or ""

    # ---- Requirement 6: were the research agents spawned in parallel? ----
    print("\n[verify] parallel spawn")
    same_msg = (
        "web_search" in spawn_messages
        and "doc_analysis" in spawn_messages
        and spawn_messages["web_search"] == spawn_messages["doc_analysis"]
    )
    print(f"  {'PASS' if same_msg else 'FAIL'}  both research agents spawned in one coordinator response")

    # ---- Requirements 3/4: collect structured findings from both agents ----
    findings: list[dict] = []
    for name in ("web_search", "doc_analysis"):
        try:
            findings += parse_findings(results.get(name, ""))
        except Exception as e:
            print(f"[verify] {name}: could not parse findings: {e}")
    print(f"[coordinator] {len(findings)} structured findings collected")

    print("\n" + "=" * 70 + "\nFINAL REPORT\n" + "=" * 70)
    print(final_text)

    if not synth_prompt:
        print("[verify] FAIL  synthesizer was never invoked")
        return 1
    attributed = verify_attribution(final_text, findings, synth_prompt)
    print(f"\nOVERALL: {'PASS' if attributed and same_msg else 'FAIL'}")
    return 0 if attributed and same_msg else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run("renewable energy technologies: solar, wind and geothermal")))
