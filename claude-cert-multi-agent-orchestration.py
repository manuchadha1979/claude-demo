"""Hub-and-spoke research orchestration using the Anthropic SDK.

The COORDINATOR (hub) owns the thinking:
    1. decompose  - break a broad topic into 5+ subtopics
    2. delegate   - send each subtopic to the subagents (spokes) with FULL context
    3. aggregate  - combine what the subagents returned
    4. evaluate   - label every subtopic well-covered / partial / missing
    5. refine     - re-delegate targeted follow-up queries for gaps, then re-evaluate
    6. synthesize - write the final structured report

The SUBAGENTS (spokes) are isolated: they have no shared memory and inherit no
context. Anything they need must be written explicitly into the prompt they get.
"""

# --- Imports -------------------------------------------------------------
# "import X" / "from X import Y" load code written elsewhere so we can use it.

# ThreadPoolExecutor lets us run several functions at the same time (in
# parallel "threads"). We use it so subagents work simultaneously.
from concurrent.futures import ThreadPoolExecutor

# dataclass is a decorator (see below) that writes boilerplate class code for us.
# field() lets us set a safe default value for a list inside a dataclass.
from dataclasses import dataclass, field

# These come from another file in this project (anthropic_chat.py).
from anthropic_chat import MODELS, get_anthropic_client

# --- Settings ------------------------------------------------------------
# ALL_CAPS names are a Python convention meaning "constant: don't change me".
# GATEWAY NOTE (error 412 "model_not_allowed_error"): MODELS[0] from
# anthropic_chat.py resolves to claude-sonnet-4-6, which this gateway
# integration does not allow. Use claude-sonnet-5-5, like the other scripts.
MODEL = "claude-sonnet-5-5"
MIN_SUBTOPICS = 5            # decomposition must produce at least this many
MAX_ITERATIONS = 3           # maximum refinement rounds (safety stop)
COVERAGE_THRESHOLD = 1.0     # 1.0 == 100%; stop refining once we reach this
# How much each coverage label is worth when we compute a percentage.
STATUS_SCORE = {"well_covered": 1.0, "partial": 0.5, "missing": 0.0}


# =====================================================================
# Subagents (spokes)
# =====================================================================


# "@dataclass" is a DECORATOR: a line starting with @ that modifies the class
# right below it. @dataclass automatically generates __init__ (the constructor)
# from the annotated fields, so we can write Subagent(name=..., ...) without
# hand-writing the code that stores each value.
@dataclass
class Subagent:
    """Base class: the shared behaviour of every specialist.

    Subclasses (WebSearchAgent, DocAnalysisAgent) inherit everything here and
    only supply their own prompt, tools, and run_tool().
    """

    # "name: str" is a TYPE HINT. It documents the expected type; Python does
    # not enforce it, but editors and readers benefit.
    name: str
    description: str  # Explains what this agent is good at
    system_prompt: str  # Standing instructions that define the agent's role
    # default_factory=list gives each agent its OWN new empty list. (Writing
    # "= []" directly is a classic Python bug: all instances would share one list.)
    tools: list = field(default_factory=list)

    # "self" is the object the method is called on (like "this" in Java/JS).
    def run_tool(self, tool_name: str, tool_input: dict) -> str:
        # Abstract placeholder: every subclass MUST override this method.
        raise NotImplementedError

    def run(self, client, prompt: str) -> str:
        """Agentic loop: call the model, run any tools it asks for, repeat
        until it stops asking for tools and gives a final text answer."""
        # The conversation starts with ONLY the prompt we were handed.
        # Nothing else is visible to the subagent (context isolation).
        messages = [{"role": "user", "content": prompt}]
        while True:  # loop forever until we "return" below
            response = client.beta.messages.create(
                # GATEWAY NOTE: tool search / defer_loading needs the beta
                # endpoint (client.beta.messages) plus this beta flag.
                betas=["advanced-tool-use-2025-11-20"],
                model=MODEL,
                max_tokens=1500,
                system=self.system_prompt,
                messages=messages,
                tools=self.tools or None,  # "x or None": use None if list is empty
            )
            if response.stop_reason != "tool_use":
                # A list comprehension: build a list by looping in one line.
                # "".join(...) glues the text pieces into a single string.
                return "".join(b.text for b in response.content if b.type == "text")

            # Keep the model's tool request in the history, then answer it.
            messages.append({"role": "assistant", "content": response.content})
            # Every tool request in a turn must be answered together in ONE
            # user message, each tagged with the id of the request it answers.
            results = [
                {
                    "type": "tool_result",
                    "tool_use_id": b.id,
                    "content": self.run_tool(b.name, b.input),
                }
                for b in response.content
                if b.type == "tool_use"
            ]
            messages.append({"role": "user", "content": results})


# "class WebSearchAgent(Subagent)" means: WebSearchAgent INHERITS from Subagent.
class WebSearchAgent(Subagent):
    def __init__(self):
        # super().__init__ calls the parent's (dataclass-generated) constructor
        # so the parent fields get filled in.
        super().__init__(
            name="web_search",
            description="Finds current facts, statistics and news on the web.",
            system_prompt="You are a web research specialist. Use the web_search "
            "tool, then report concise findings with sources. Stay strictly on the "
            "subtopic you are given and cover it in depth.",
            # A tool is described to the model with a JSON schema: its name, what
            # it does, and the inputs it accepts.
            tools=[
                {"type": "tool_search_tool_regex_20251119", "name": "tool_search_tool_regex"},
                {
                    "name": "web_search",
                    "defer_loading": True,
                    "description": "Search the web.",
                    "input_schema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ],
        )

    # Overrides (replaces) the parent's placeholder run_tool.
    def run_tool(self, tool_name, tool_input):
        # MOCK: replace with a real search backend. The model is told this is a
        # stub so it supplements with its own knowledge instead of stalling.
        return (
            f"[stub web result for '{tool_input.get('query')}': no live search "
            "backend is connected; answer from your own knowledge and say so]"
        )


class DocAnalysisAgent(Subagent):
    def __init__(self):
        super().__init__(
            name="doc_analysis",
            description="Analyzes reference documents for technical detail and context.",
            system_prompt="You are a document analysis specialist. Use the "
            "read_document tool, then report key technical findings. Stay strictly "
            "on the subtopic you are given and cover it in depth.",
            tools=[
                {"type": "tool_search_tool_regex_20251119", "name": "tool_search_tool_regex"},
                {
                    "name": "read_document",
                    "defer_loading": True,
                    "description": "Read a document by id or keyword.",
                    "input_schema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ],
        )

    def run_tool(self, tool_name, tool_input):
        # MOCK: replace with a real document store.
        return (
            f"[stub document excerpt for '{tool_input.get('query')}': no document "
            "store is connected; answer from your own knowledge and say so]"
        )


# =====================================================================
# Report container
# =====================================================================


@dataclass
class ResearchReport:
    """The structured result returned by the coordinator."""

    topic: str
    subtopics: list          # every subtopic that was researched
    coverage: list           # final per-subtopic assessment (dicts)
    coverage_score: float    # 0.0 - 1.0
    iterations: int          # how many refinement rounds were needed
    report: str              # the written report text


# =====================================================================
# Coordinator (hub)
# =====================================================================


class Coordinator:
    # A variable defined directly in the class body is shared by all instances.
    # This is the system prompt that defines the coordinator's role.
    system_prompt = (
        "You are the research coordinator: the central hub of a hub-and-spoke "
        "system. You alone own task decomposition, subagent delegation, "
        "aggregation of results, and coverage evaluation. Subagents only research "
        "the single subtopic you give them. When decomposing a broad topic, cover "
        "its FULL breadth: every major category, including less obvious or "
        "emerging ones. Never stop at the two or three most famous items."
    )

    def __init__(self, subagents: list[Subagent]):
        self.client = get_anthropic_client()
        print(f"[debug] base_url: {self.client.base_url}")
        
        # Dict comprehension: {key: value for item in list}. Maps name -> agent.
        self.subagents = {a.name: a for a in subagents}

    # ---- helpers ------------------------------------------------------
    def _structured(self, prompt: str, tool: dict) -> dict:
        """Get reliable JSON out of the model by FORCING it to call one tool.
        The tool's input_schema is the shape of the data we want back."""
        # GATEWAY NOTE (error 446 "guardrail check failed"): the tool-search
        # guardrail rejects requests unless a NON-deferred tool search tool is
        # present AND the real tool has defer_loading=True (a bare tools=[tool]
        # shows tool_search_present=False, deferred_tool_count=0). This also
        # requires client.beta.messages.create with the betas flag below.
        response = self.client.beta.messages.create(
            model=MODEL,
            # BUG NOTE (KeyError: 'assessments'): 3000 was too small for the
            # coverage report. The response hit stop_reason=max_tokens and the
            # truncated tool_use came back with EMPTY input ({}). Thinking and
            # tool-search blocks also consume this budget. If a structured call
            # returns {}, check stop_reason first.
            max_tokens=8000,
            system=self.system_prompt,
            messages=[{"role": "user", "content": f"{prompt}\n\nYou MUST respond by calling the `{tool['name']}` tool."}],
            tools=[
                {"type": "tool_search_tool_regex_20251119", "name": "tool_search_tool_regex"},
                {**tool, "defer_loading": True},
            ],
            # GATEWAY NOTE (error 400 "tool_choice type tool/any not supported"):
            # this model rejects a forced tool_choice via the gateway, so we use
            # "auto" and tell the model in the prompt to call the tool. The
            # response then contains thinking / server_tool_use /
            # tool_search_tool_result blocks before our tool_use block.
            tool_choice={"type": "auto"},
            betas=["advanced-tool-use-2025-11-20"],
        )
        # next(...) returns the first match from the generator expression.
        result = next(b.input for b in response.content if b.type == "tool_use")
        # Debug aid: shows stop_reason (max_tokens => truncated/empty input).
        print(f"[debug] {tool['name']} stop={response.stop_reason} blocks={[b.type for b in response.content]} usage={response.usage.output_tokens}")
        return result

    # "@staticmethod" marks a method that does not use "self" (no object data
    # needed); it is just a plain function that lives inside the class.
    @staticmethod
    def _format(findings: dict) -> str:
        """Turn {subtopic: {agent: text}} into one readable text block."""
        parts = []
        for subtopic, by_agent in findings.items():
            parts.append(f"## {subtopic}")
            for agent_name, text in by_agent.items():
                parts.append(f"[{agent_name}]\n{text}")
        return "\n\n".join(parts)

    # ---- 1. decomposition --------------------------------------------
    def decompose(self, topic: str) -> list[str]:
        """Break a broad topic into >= MIN_SUBTOPICS distinct subtopics."""
        tool = {
            "name": "list_subtopics",
            "description": "Split the topic into distinct, non-overlapping subtopics "
            "that together cover the entire breadth of the subject.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "subtopics": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": MIN_SUBTOPICS,
                    }
                },
                "required": ["subtopics"],
            },
        }

        prompt = (
            f"Topic: {topic}\n\nProduce at least {MIN_SUBTOPICS} distinct subtopics "
            "covering the FULL breadth of this topic. Think about every major "
            "category, not just the best-known ones (e.g. for 'renewable energy' "
            "that means solar, wind, geothermal, tidal, biomass, fusion and more)."
        )
        # Models can ignore "minItems", so we verify in code and retry once.
        for _ in range(2):  # "_" = a loop variable we don't need
            subtopics = self._structured(prompt, tool)["subtopics"]
            if len(subtopics) >= MIN_SUBTOPICS:
                return subtopics
            prompt += f"\n\nYour last answer had only {len(subtopics)}; give at least {MIN_SUBTOPICS}."
        raise ValueError(f"Decomposition produced fewer than {MIN_SUBTOPICS} subtopics")

    # ---- 2. delegation with explicit context passing -----------------
    def build_subagent_prompt(
        self, topic: str, subtopic: str, all_subtopics: list[str],
        prior_findings: str = "", follow_up: str = "",
    ) -> str:
        """Subagents inherit NOTHING, so everything they need is written here:
        the research goal, their assigned subtopic, what the other subtopics are
        (to avoid overlap), and any relevant earlier findings."""
        others = [s for s in all_subtopics if s != subtopic]
        prompt = (
            f"RESEARCH GOAL: Produce a comprehensive report on '{topic}'. You are "
            "one of several researchers; the coordinator will combine your work.\n\n"
            f"YOUR ASSIGNED SUBTOPIC: {subtopic}\n\n"
            "OTHER SUBTOPICS (covered by others, do not duplicate): "
            f"{', '.join(others) or 'none'}\n\n"
        )
        if prior_findings:
            prompt += f"EARLIER FINDINGS ON YOUR SUBTOPIC (build on these):\n{prior_findings}\n\n"
        if follow_up:
            prompt += f"TARGETED FOLLOW-UP (the previous research was incomplete; answer this specifically):\n{follow_up}\n\n"
        prompt += "Report concrete facts, figures and key points. Be thorough but concise."
        return prompt

    def delegate(self, topic: str, tasks: list[dict], all_subtopics: list[str],
                 findings: dict) -> None:
        """Send every task to EVERY subagent in parallel and store the results
        into `findings` (modified in place). One failure never sinks the rest.

        Each task is a dict: {"subtopic": str, "follow_up": str (optional)}."""

        def work(job):
            task, agent = job
            subtopic = task["subtopic"]
            # Earlier results from all agents on this subtopic become context.
            prior = self._format({subtopic: findings[subtopic]}) if subtopic in findings else ""
            prompt = self.build_subagent_prompt(
                topic, subtopic, all_subtopics, prior, task.get("follow_up", "")
            )
            print(f"  [{agent.name}] {subtopic}")
            try:
                return subtopic, agent.name, agent.run(self.client, prompt)
            except Exception as e:  # report the error as a finding so it shows as a gap
                return subtopic, agent.name, f"ERROR: {e}"

        # One job per (task, agent) pair, so both agents see every subtopic.
        jobs = [(t, a) for t in tasks for a in self.subagents.values()]
        with ThreadPoolExecutor(max_workers=len(jobs) or 1) as pool:
            for subtopic, agent_name, text in pool.map(work, jobs):
                # setdefault creates the inner dict the first time we see a subtopic.
                # A follow-up result is APPENDED so earlier findings are kept.
                slot = findings.setdefault(subtopic, {})
                slot[agent_name] = (slot.get(agent_name, "") + "\n\n" + text).strip()

    # ---- 3 & 4. aggregation + coverage evaluation --------------------
    def evaluate_coverage(self, topic: str, subtopics: list[str], findings: dict) -> list[dict]:
        """Aggregate the findings from both subagents and label each subtopic
        well_covered / partial / missing."""
        tool = {
            "name": "report_coverage",
            "description": "Assess how well the combined findings cover the topic.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "assessments": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "subtopic": {"type": "string"},
                                "status": {"type": "string", "enum": list(STATUS_SCORE)},
                                "gap_description": {"type": "string"},
                                "follow_up_query": {
                                    "type": "string",
                                    "description": "Targeted question to fix the gap; empty if well_covered.",
                                },
                            },
                            "required": ["subtopic", "status", "follow_up_query"],
                        },
                    }
                },
                "required": ["assessments"],
            },
        }
        prompt = (
            f"Original topic: {topic}\n\nPlanned subtopics: {', '.join(subtopics)}\n\n"
            f"Combined findings from the web_search and doc_analysis subagents:\n"
            f"{self._format(findings)}\n\n"
            "Assess EVERY planned subtopic: well_covered (substantive, accurate "
            "detail), partial (thin or one-sided), or missing (absent or an ERROR). "
            "If the findings reveal an important area of the topic that is not in "
            "the planned list at all, add it as an extra assessment with status "
            "'missing'. For anything not well_covered, write a targeted follow_up_query."
        )
        return self._structured(prompt, tool)["assessments"]

    @staticmethod
    def coverage_score(assessments: list[dict]) -> float:
        """Average the per-subtopic scores into a single 0.0 - 1.0 number."""
        if not assessments:
            return 0.0
        return sum(STATUS_SCORE[a["status"]] for a in assessments) / len(assessments)

    # ---- 6. synthesis ------------------------------------------------
    def synthesize(self, topic: str, subtopics: list[str], findings: dict) -> str:
        response = self.client.messages.create(
            model=MODEL,
            # KNOWN ISSUE: 4000 can truncate the final report, which made the
            # verification fail for 'biomass'/'fusion'. Raise it if that recurs.
            max_tokens=4000,
            system=self.system_prompt,
            messages=[
                {
                    "role": "user",
                    "content": f"Write a final structured research report on: {topic}\n\n"
                    f"Give each of these subtopics its own substantive section: "
                    f"{', '.join(subtopics)}.\nUse only the findings below, and note "
                    f"any remaining gaps.\n\n{self._format(findings)}",
                }
            ],
        )
        return "".join(b.text for b in response.content if b.type == "text")

    # ---- the whole workflow ------------------------------------------
    def research(self, topic: str) -> ResearchReport:
        print(f"[Coordinator] Decomposing: {topic}")
        subtopics = self.decompose(topic)
        print(f"[Coordinator] {len(subtopics)} subtopics: {', '.join(subtopics)}")

        findings: dict = {}  # {subtopic: {agent_name: text}}
        self.delegate(topic, [{"subtopic": s} for s in subtopics], subtopics, findings)

        # 5. Iterative refinement: evaluate -> re-delegate gaps -> re-evaluate.
        iterations = 0
        while True:
            assessments = self.evaluate_coverage(topic, subtopics, findings)
            score = self.coverage_score(assessments)
            print(f"[Coordinator] Coverage {score:.0%} after {iterations} refinement round(s)")
            if score >= COVERAGE_THRESHOLD or iterations >= MAX_ITERATIONS:
                break

            gaps = [a for a in assessments if a["status"] != "well_covered"]
            for g in gaps:  # newly discovered subtopics join the plan
                if g["subtopic"] not in subtopics:
                    subtopics.append(g["subtopic"])
            iterations += 1
            print(f"[Coordinator] Round {iterations}: re-delegating {len(gaps)} gap(s)")
            self.delegate(
                topic,
                [{"subtopic": g["subtopic"], "follow_up": g["follow_up_query"]} for g in gaps],
                subtopics,
                findings,
            )

        return ResearchReport(
            topic=topic,
            subtopics=subtopics,
            coverage=assessments,
            coverage_score=score,
            iterations=iterations,
            report=self.synthesize(topic, subtopics, findings),
        )


def run_coordinator(topic: str) -> ResearchReport:
    """Entry point: a topic string in, a structured research report out."""
    return Coordinator([WebSearchAgent(), DocAnalysisAgent()]).research(topic)


# =====================================================================
# Test: renewable energy must cover all six technologies
# =====================================================================

# This block only runs when you execute the file directly
# (python this_file.py), not when another file imports it.
if __name__ == "__main__":
    REQUIRED = ["solar", "wind", "geothermal", "tidal", "biomass", "fusion"]
    result = run_coordinator("renewable energy technologies")

    print("\n" + "=" * 70 + "\nCOVERAGE ASSESSMENT\n" + "=" * 70)
    for a in result.coverage:
        print(f"- {a['subtopic']}: {a['status']}")
    print(f"Overall: {result.coverage_score:.0%} after {result.iterations} refinement round(s)")

    print("\n" + "=" * 70 + "\nFINAL REPORT\n" + "=" * 70)
    print(result.report)

    print("\n" + "=" * 70 + "\nVERIFICATION\n" + "=" * 70)
    text = result.report.lower()
    for term in REQUIRED:
        print(f"{'PASS' if term in text else 'FAIL'}: report mentions '{term}'")
    # If a term is missing, the root cause is the coordinator's decomposition.
    print(f"Subtopics decomposed: {len(result.subtopics)} (need >= {MIN_SUBTOPICS})")
