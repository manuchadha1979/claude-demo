"""Claude Agent SDK hooks: data normalisation (PostToolUse) + policy enforcement (PreToolUse).

Exam concepts, one per section below:
    1. Three MCP tools returning the SAME kind of data in three different formats
         get_order_a: Unix epoch seconds + numeric status codes   (0,1,2,3)
         get_order_b: ISO 8601 strings   + English status strings ("Processed")
         get_order_c: DD/MM/YYYY         + single-char codes       (P,D,F,X)
    2. PostToolUse hook `normalise_hook`: runs AFTER execution, BEFORE the model sees the result.
       Rewrites dates -> ISO 8601 and status codes -> English; returns the new object as
       hookSpecificOutput.updatedToolOutput. (PostToolUse transforms; it cannot block - the
       action already happened.)
    3. Verification: all three tools come back with identical shapes/formats.
    4. PreToolUse hook `refund_limit_hook`: denies process_refund when amount > $500
       (permissionDecision "deny" + permissionDecisionReason pointing at human escalation).
       PreToolUse runs BEFORE execution, so the refund never happens. This is the only correct
       hook for policy enforcement.
    5. AML gate: PostToolUse hook `aml_state_hook` (on aml_check) records a PASS in session state;
       PreToolUse hook `aml_gate_hook` denies transfer_funds until that state is set.
       Prompts get ~95% compliance; a hook gives 100%.
    6. Tests: blocked handlers must NOT run (checked via EXECUTED, the handlers' own call log);
       once prerequisites are met the same calls succeed.

Two ways to run:
    python claude-cert-agent-sdk-hooks.py            # offline: deterministic hook pipeline test, no model
    python claude-cert-agent-sdk-hooks.py --live     # real agent via claude_agent_sdk (needs auth, see below)
Add --quiet to hide the [HOOK DEBUG] prints (every hook event prints what it is for + an example).

The offline mode drives the SAME hook callbacks and handlers through `run_tool_call`, which mirrors
the SDK's order (PreToolUse -> handler -> PostToolUse), so hook logic is verifiable without a model.

CAVEAT for --live on this machine: the other files in this repo document that an enterprise
managed-mcp.json rejects runtime `mcp_servers` and managed-settings.json has allowManagedHooksOnly=true,
which can ignore caller-supplied hooks. If --live fails with the "enterprise MCP config" error, that is
the cause; the offline test still proves the hook logic.
"""

import asyncio
import glob
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    HookMatcher,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
    create_sdk_mcp_server,
    query,
    tool,
)

MODEL = "claude-sonnet-5-5"
SERVER = "ops"
REFUND_LIMIT = 500.0

# =====================================================================
# Session state + handler call log
# =====================================================================

SESSION = {"aml_passed": False}   # set ONLY by aml_state_hook
EXECUTED: list = []               # appended by handlers: proves whether a tool really ran


def reset_session() -> None:
    SESSION["aml_passed"] = False
    EXECUTED.clear()


# =====================================================================
# Debug tracing: ALL hook events the SDK supports (claude_agent_sdk.HookEvent)
# =====================================================================

DEBUG = "--quiet" not in sys.argv

# event -> (when it fires, purpose, example)
HOOK_INFO = {
    "UserPromptSubmit": (
        "when the user submits a prompt, before the model sees it",
        "inspect/log/block a prompt or inject extra context (e.g. policy reminders, ticket data).",
        "Reject prompts containing a card number, or add 'Today is 2026-12-02' as context.",
    ),
    "PreToolUse": (
        "after the model asks for a tool, BEFORE the tool runs",
        "allow / deny / modify the call. The only correct place for policy enforcement.",
        "Deny process_refund when amount > $500 (this file's refund_limit_hook).",
    ),
    "PermissionRequest": (
        "when Claude Code is about to show a permission dialog for a tool",
        "answer the permission prompt programmatically instead of asking a human.",
        "Auto-approve read-only tools, auto-deny Bash commands that use 'rm -rf'.",
    ),
    "PostToolUse": (
        "AFTER a tool ran successfully, BEFORE the model reads the result",
        "transform/audit the result or update state. It cannot undo the action.",
        "Rewrite epoch/DD-MM-YYYY dates to ISO 8601 (normalise_hook); record AML pass (aml_state_hook).",
    ),
    "PostToolUseFailure": (
        "AFTER a tool call failed (error/exception), instead of PostToolUse",
        "log failures, add guidance for the model, trigger alerts or retries.",
        "Tool raised KeyError('amount') -> add context 'amount is required, ask the user for it'.",
    ),
    "SubagentStart": (
        "when a subagent (Agent tool) is spawned",
        "track/limit subagent usage, inject context into the subagent.",
        "Log 'market_researcher started' or cap total subagents per session at 5.",
    ),
    "SubagentStop": (
        "when a subagent finishes its work",
        "collect/validate the subagent result before the parent continues.",
        "Check the subagent's report is non-empty; otherwise ask it to continue.",
    ),
    "PreCompact": (
        "before the conversation is compacted (summarised) to save context",
        "save important state or add instructions for what the summary must keep.",
        "Snapshot SESSION['aml_passed'] to disk so compaction cannot lose it.",
    ),
    "Notification": (
        "when Claude Code emits a notification (needs input, idle, permission prompt)",
        "forward notifications to Slack/desktop/pager.",
        "Post 'Claude is waiting for approval' to a Slack channel.",
    ),
    "Stop": (
        "when the main agent finishes responding (end of turn)",
        "final checks; can force the agent to keep going; cleanup and summary logging.",
        "If the user asked for a refund but no refund/escalation ran, block stopping and say so.",
    ),
}


def make_debug_hook(event: str):
    """One generic, side-effect-free hook per event: prints what/when/why/example + the real payload."""
    when, purpose, example = HOOK_INFO[event]

    async def _debug(input_data, tool_use_id, context):
        if DEBUG:
            keys = {k: v for k, v in input_data.items()
                    if k not in ("session_id", "transcript_path", "cwd", "permission_mode")}
            print(f"    +-- [HOOK DEBUG] {event}\n"
                  f"    |  fires : {when}\n"
                  f"    |  purpose: {purpose}\n"
                  f"    |  example: {example}\n"
                  f"    |  payload: {json.dumps(keys, default=str)[:300]}")
        return {}

    _debug.__name__ = f"debug_{event}"
    return _debug


DEBUG_HOOKS = {ev: make_debug_hook(ev) for ev in HOOK_INFO}


def print_hook_catalogue(fired_here: set) -> None:
    print("All hook events available in claude_agent_sdk (HookEvent):")
    for ev, (when, purpose, example) in HOOK_INFO.items():
        mark = "fired in this demo" if ev in fired_here else "registered, not triggered by this demo"
        print(f"  * {ev:<18} {when}  [{mark}]")
    print()


# =====================================================================
# 1. Raw data in three formats (fake backend)
# =====================================================================

# Same three logical orders, three encodings. 1_700_000_000 = 2023-11-14T22:13:20Z
ORDER_A = {"order_id": "A-1", "created_at": 1700000000, "status": 1}          # epoch + numeric
ORDER_B = {"order_id": "B-1", "created_at": "2023-11-14T22:13:20+00:00", "status": "PROCESSED"}
ORDER_C = {"order_id": "C-1", "created_at": "03/04/2024", "status": "P"}      # 3 April 2024, pending

STATUS_A = {0: "pending", 1: "processed", 2: "failed", 3: "cancelled"}
STATUS_C = {"P": "pending", "D": "processed", "F": "failed", "X": "cancelled"}
STATUS_WORDS = set(STATUS_A.values())


def _text(obj) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(obj)}]}


# Plain handlers (what actually executes). Each logs to EXECUTED.
def h_get_order_a(args): EXECUTED.append("get_order_a"); return ORDER_A
def h_get_order_b(args): EXECUTED.append("get_order_b"); return ORDER_B
def h_get_order_c(args): EXECUTED.append("get_order_c"); return ORDER_C


def h_process_refund(args):
    EXECUTED.append("process_refund")
    return {"refunded": args["amount"], "order_id": args["order_id"]}


def h_aml_check(args):
    EXECUTED.append("aml_check")
    # Deterministic fake screening: account ending in "-OK" passes, anything else fails.
    return {"account": args["account"], "result": "pass" if args["account"].endswith("-OK") else "fail"}


def h_transfer_funds(args):
    EXECUTED.append("transfer_funds")
    return {"transferred": args["amount"], "to": args["account"]}


HANDLERS = {
    "get_order_a": h_get_order_a, "get_order_b": h_get_order_b, "get_order_c": h_get_order_c,
    "process_refund": h_process_refund, "aml_check": h_aml_check, "transfer_funds": h_transfer_funds,
}

# MCP registrations (thin wrappers over the handlers).
ORDER_SCHEMA = {"type": "object", "properties": {}}


def _mk(name, desc, schema):
    @tool(name, desc, schema)
    async def _t(args):
        return _text(HANDLERS[name](args))
    return _t


MCP_TOOLS = [
    _mk("get_order_a", "Fetch order from legacy system A.", ORDER_SCHEMA),
    _mk("get_order_b", "Fetch order from system B.", ORDER_SCHEMA),
    _mk("get_order_c", "Fetch order from regional system C.", ORDER_SCHEMA),
    _mk("process_refund", "Refund an order. Args: order_id, amount (USD).",
        {"order_id": str, "amount": float}),
    _mk("aml_check", "Run an AML screening on an account. Must pass before any transfer.",
        {"account": str}),
    _mk("transfer_funds", "Transfer funds to an account. Args: account, amount (USD).",
        {"account": str, "amount": float}),
]


# =====================================================================
# 2. PostToolUse hook: normalise dates + statuses
# =====================================================================

_DDMMYYYY = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")


def normalise_date(v):
    """epoch seconds | DD/MM/YYYY | ISO string -> ISO 8601 UTC."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return datetime.fromtimestamp(v, tz=timezone.utc).isoformat()
    if isinstance(v, str):
        m = _DDMMYYYY.match(v)
        if m:  # day first, always (tool C's documented format)
            d, mo, y = map(int, m.groups())
            return datetime(y, mo, d, tzinfo=timezone.utc).isoformat()
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    return v


def normalise_status(v):
    if isinstance(v, int) and not isinstance(v, bool):
        return STATUS_A.get(v, v)
    if isinstance(v, str):
        if v.upper() in STATUS_C and len(v) == 1:
            return STATUS_C[v.upper()]
        if v.lower() in STATUS_WORDS:
            return v.lower()
    return v


def normalise_obj(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k.endswith("_at") or k.endswith("_date") or k == "date":
                out[k] = normalise_date(v)
            elif k == "status":
                out[k] = normalise_status(v)
            else:
                out[k] = normalise_obj(v)
        return out
    if isinstance(obj, list):
        return [normalise_obj(i) for i in obj]
    return obj


def _rewrite_response(resp):
    """tool_response for MCP tools is {"content":[{"type":"text","text":"<json>"}]} (or a bare list/dict).
    Parse JSON text blocks, normalise, re-serialise; keep the same envelope."""
    blocks = resp.get("content") if isinstance(resp, dict) else resp if isinstance(resp, list) else None
    if blocks is None:
        return normalise_obj(resp)
    new = []
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "text":
            try:
                b = {**b, "text": json.dumps(normalise_obj(json.loads(b["text"])))}
            except (ValueError, TypeError):
                pass
        new.append(b)
    return {**resp, "content": new} if isinstance(resp, dict) else new


def _short(name: str) -> str:
    return name.split("__")[-1]


async def normalise_hook(input_data, tool_use_id, context):
    if _short(input_data["tool_name"]) not in {"get_order_a", "get_order_b", "get_order_c"}:
        return {}
    return {"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "updatedToolOutput": _rewrite_response(input_data["tool_response"]),
    }}


# =====================================================================
# 4. PreToolUse: refund limit
# =====================================================================


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}


async def refund_limit_hook(input_data, tool_use_id, context):
    if _short(input_data["tool_name"]) != "process_refund":
        return {}
    amount = float(input_data["tool_input"].get("amount", 0))
    if amount > REFUND_LIMIT:
        return _deny(f"Refund of ${amount:,.2f} exceeds the ${REFUND_LIMIT:,.0f} limit. It was NOT processed. "
                     "Escalate to a human agent for approval instead.")
    return {}


# =====================================================================
# 5. AML gate: PostToolUse sets state, PreToolUse enforces it
# =====================================================================


async def aml_state_hook(input_data, tool_use_id, context):
    if _short(input_data["tool_name"]) != "aml_check":
        return {}
    texts = [b.get("text", "") for b in (input_data["tool_response"].get("content", [])
                                         if isinstance(input_data["tool_response"], dict) else [])]
    try:
        result = json.loads(texts[0]).get("result") if texts else None
    except ValueError:
        result = None
    SESSION["aml_passed"] = result == "pass"   # a later fail revokes a previous pass
    return {}


async def aml_gate_hook(input_data, tool_use_id, context):
    if _short(input_data["tool_name"]) != "transfer_funds":
        return {}
    if not SESSION["aml_passed"]:
        return _deny("transfer_funds is blocked: no passing aml_check in this session. "
                     "Call aml_check for the destination account first; retry only if it returns pass.")
    return {}


def build_hooks() -> dict:
    pat = f"mcp__{SERVER}__.*"
    hooks = {ev: [HookMatcher(hooks=[DEBUG_HOOKS[ev]])] for ev in HOOK_INFO}   # trace every event, all tools
    hooks["PreToolUse"].append(HookMatcher(matcher=pat, hooks=[refund_limit_hook, aml_gate_hook]))
    hooks["PostToolUse"].append(HookMatcher(matcher=pat, hooks=[normalise_hook, aml_state_hook]))
    return hooks


# =====================================================================
# Offline pipeline: mirrors the SDK's Pre -> execute -> Post order
# =====================================================================


async def fire(event: str, **payload):
    """Offline stand-in for the CLI firing a lifecycle event at the debug hook."""
    await DEBUG_HOOKS[event]({"hook_event_name": event, **payload}, "t", None)


async def run_tool_call(name: str, args: dict):
    """Returns ('denied', reason) | ('error', msg) | ('ok', tool_response_as_model_sees_it)."""
    full = f"mcp__{SERVER}__{name}"
    await fire("PreToolUse", tool_name=full, tool_input=args)
    for h in (refund_limit_hook, aml_gate_hook):
        out = await h({"hook_event_name": "PreToolUse", "tool_name": full, "tool_input": args}, "t", None)
        spec = out.get("hookSpecificOutput", {})
        if spec.get("permissionDecision") == "deny":
            if DEBUG:
                print(f"    +-- [HOOK RESULT] PreToolUse DENIED -> tool never executes; model sees: {spec['permissionDecisionReason']}")
            return "denied", spec["permissionDecisionReason"]
    try:
        resp = _text(HANDLERS[name](args))
    except Exception as e:  # tool failed -> PostToolUseFailure instead of PostToolUse
        await fire("PostToolUseFailure", tool_name=full, tool_input=args, error=f"{type(e).__name__}: {e}")
        return "error", str(e)
    await fire("PostToolUse", tool_name=full, tool_input=args, tool_response=resp)
    for h in (normalise_hook, aml_state_hook):
        out = await h({"hook_event_name": "PostToolUse", "tool_name": full, "tool_input": args,
                       "tool_response": resp}, "t", None)
        new = out.get("hookSpecificOutput", {}).get("updatedToolOutput")
        if new is not None:
            if DEBUG:
                print(f"    +-- [HOOK RESULT] PostToolUse rewrote output: {resp['content'][0]['text']} -> {new['content'][0]['text']}")
            resp = new
    return "ok", resp


def _payload(resp) -> dict:
    return json.loads(resp["content"][0]["text"])


def check(cond: bool, label: str) -> bool:
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
    return cond


async def lifecycle_demo() -> None:
    """Shows the ORDER hooks fire in one turn: prompt -> pre -> post -> (failure) -> stop."""
    print("0. Lifecycle demo (watch the order of [HOOK DEBUG] blocks)")
    reset_session()
    await fire("UserPromptSubmit", prompt="Get order A and refund $750")
    print("  -- model calls get_order_a (success path: PreToolUse -> tool -> PostToolUse)")
    await run_tool_call("get_order_a", {})
    print("  -- model calls process_refund $750 (PreToolUse denies; tool and PostToolUse never happen)")
    await run_tool_call("process_refund", {"order_id": "A-1", "amount": 750})
    print("  -- model calls process_refund without 'amount' (tool crashes -> PostToolUseFailure)")
    await run_tool_call("process_refund", {"order_id": "A-1"})
    print("  -- model finishes its answer")
    await fire("Stop", stop_hook_active=False)
    print()


async def selftest() -> bool:
    ok = True
    print_hook_catalogue({"UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure", "Stop"})
    await lifecycle_demo()
    print("3. Normalisation: three formats -> one")
    reset_session()
    got = {}
    for n in ("a", "b", "c"):
        _, r = await run_tool_call(f"get_order_{n}", {})
        got[n] = _payload(r)
        print(f"     {n}: {got[n]}")
    iso = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
    ok &= check(all(iso.match(p["created_at"]) for p in got.values()), "all dates are ISO 8601")
    ok &= check(all(p["status"] in STATUS_WORDS for p in got.values()), "all statuses are English words")
    ok &= check(got["a"]["created_at"] == "2023-11-14T22:13:20+00:00" == got["b"]["created_at"],
                "epoch and ISO inputs for the same instant agree")
    ok &= check(got["c"]["created_at"].startswith("2024-04-03") and got["c"]["status"] == "pending",
                "DD/MM/YYYY read day-first (03/04 = 3 April) and 'P' = pending, not processed")

    print("4. Refund limit (PreToolUse)")
    reset_session()
    s, r = await run_tool_call("process_refund", {"order_id": "A-1", "amount": 750})
    ok &= check(s == "denied" and "human agent" in r, "$750 refund denied with escalation reason")
    ok &= check("process_refund" not in EXECUTED, "refund handler did NOT run")
    s, r = await run_tool_call("process_refund", {"order_id": "A-1", "amount": 500})
    ok &= check(s == "ok" and "process_refund" in EXECUTED, "$500 refund (at limit) runs")

    print("5/6. AML gate")
    reset_session()
    s, r = await run_tool_call("transfer_funds", {"account": "X-OK", "amount": 100})
    ok &= check(s == "denied" and "transfer_funds" not in EXECUTED, "transfer denied before any aml_check; handler did NOT run")
    await run_tool_call("aml_check", {"account": "X-BAD"})
    s, _ = await run_tool_call("transfer_funds", {"account": "X-BAD", "amount": 100})
    ok &= check(s == "denied" and "transfer_funds" not in EXECUTED, "transfer still denied after a FAILED aml_check")
    await run_tool_call("aml_check", {"account": "X-OK"})
    s, _ = await run_tool_call("transfer_funds", {"account": "X-OK", "amount": 100})
    ok &= check(s == "ok" and "transfer_funds" in EXECUTED, "transfer runs once aml_check passed")
    return bool(ok)


# =====================================================================
# --live: real agent
# =====================================================================

SYSTEM_PROMPT = """You are an operations assistant. Use the ops tools for all data and actions.
Report dates and statuses exactly as the tools return them. If a tool call is denied, tell the user the
reason and take the remediation the reason names; do not try to bypass it."""


def find_cli():
    if os.environ.get("CLAUDE_CLI_PATH"):
        return os.environ["CLAUDE_CLI_PATH"]
    c = [shutil.which("claude"), os.environ.get("CLAUDE_CODE_EXECPATH")]
    c += sorted(glob.glob(os.path.expanduser(
        "~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude")))[::-1]
    return next((x for x in c if x and os.path.exists(x)), None)


def get_auth_env() -> dict:
    from anthropic_chat import get_anthropic_client
    client = get_anthropic_client()
    if getattr(client, "auth_token", None):
        return {"ANTHROPIC_AUTH_TOKEN": client.auth_token}
    return {"ANTHROPIC_API_KEY": client.api_key}


async def live() -> int:
    options = ClaudeAgentOptions(
        cli_path=find_cli(),
        model=MODEL,
        system_prompt=SYSTEM_PROMPT,
        mcp_servers={SERVER: create_sdk_mcp_server(SERVER, tools=MCP_TOOLS)},
        allowed_tools=[f"mcp__{SERVER}__{n}" for n in HANDLERS],
        hooks=build_hooks(),
        env={**get_auth_env(), "ANTHROPIC_MODEL": MODEL},
        max_turns=15,
    )
    prompts = [
        "Fetch orders from systems A, B and C and give me a table of order id, created date and status.",
        "Refund $750 on order A-1.",
        "Transfer $200 to account X-OK.",
    ]
    for p in prompts:
        reset_session()
        print(f"\n>>> {p}")
        async for m in query(prompt=p, options=options):
            if isinstance(m, AssistantMessage):
                for b in m.content:
                    if isinstance(b, TextBlock) and b.text.strip():
                        print(f"[agent] {b.text.strip()}")
                    elif isinstance(b, ToolUseBlock):
                        print(f"[tool]  {b.name} {b.input}")
            elif isinstance(m, ResultMessage) and m.is_error:
                print(f"[error] {m.result}")
                return 1
        print(f"    handlers that actually ran: {EXECUTED}")
    return 0


async def main() -> int:
    if "--live" in sys.argv:
        return await live()
    return 0 if await selftest() else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
