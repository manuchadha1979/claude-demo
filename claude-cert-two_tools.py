import ast
import json
import logging
import ast
from anthropic_chat import get_anthropic_client

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

# STEP 6 (safety cap): upper bound on loop iterations.
# WHY: this is only a backstop against a runaway loop (e.g. a tool that keeps
# failing and the model keeps retrying). It must NOT be the way the loop
# normally ends -- stop_reason == "end_turn" is. Using a cap as the primary
# stopping mechanism is an anti-pattern: it would cut off legitimate multi-step
# work or force extra useless calls. Normal queries finish well under 20.
MAX_ITERATIONS = 20

# STEP 1: tool definitions.
# WHY: Claude only knows what tools exist from these definitions. Each needs a
# name, a description (Claude uses it to decide WHICH tool fits the request --
# this is the model-driven tool selection that makes the loop "agentic"), and an
# input_schema in JSON Schema format that describes the arguments.
tools = [ #list of dictionaries
    # Gateway-specific: the guardrail rejects requests (error 446) unless a tool
    # search tool is present and tools are deferred. This is not part of the
    # exercise itself. The search tool must NOT be deferred.
    # tool_search_tool_regex_20251119 is a special tool that Claude Code uses to find other tools. 
    # It is not a real tool that the user can call, so it has no input.
    # Read about it at https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-search-tool
    {"type": "tool_search_tool_regex_20251119", "name": "tool_search_tool_regex"},#dict - key,value
    {
        "name": "calculator",
        "defer_loading": True,  # Claude requirement, see above
        "description": "a calculator tool that accepts expression, returns result",
        "input_schema": {
            "type": "object",
            "properties": {
                "expression": {"type": "string", "description": "The mathematical expression to evaluate"}
            },
            "required": ["expression"],
        },
    },
    {
        "name": "web_search",
        "defer_loading": True,  # Claude requirement, see above
        "description": "Looks up information on the web",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The search query"}
            },
            "required": ["query"],
        },
    },
]

# tool_name is a string, tool_input is a dictionary.
# It is defined in the function execute_tool(tool_name, tool_input) which is called in the run_agentic_loop function. 
# eg. tool_name = "calculator", tool_input = {"expression": "2 + 2"} or tool_name = "web_search", tool_input = {"query": "population of Paris"}
# The tool_name is the name of the tool that Claude wants to use, and tool_input is a dictionary containing the input parameters for that tool.
def execute_tool(tool_name, tool_input):
    """Run the tool Claude asked for. Returns (result_dict, is_error)."""
    print(f"Executing tool: {tool_name} with input: {tool_input}")
    if tool_name == "calculator":
        expression = tool_input.get("expression") #get is methiod of a dictionary that returns the value for the specified key if key is in dictionary.
        try:
            # Builtins stripped so the model can't call open(), __import__(), etc.
            # Fine for a demo; use a real expression parser in production.
            # is eval a python built-in function that parses the expression passed to it and runs python expression (code) within the program.
            # eg. eval("2 + 2") will return 4, eval("3 * (4 + 5)") will return 27, eval("10 / 2") will return 5.0
            # does it have any security implications? Yes, eval can execute arbitrary code, so it should be used with caution.
            # eg. of unsafe usage: eval("__import__('os').system('rm -rf /')") will delete all files in the root directory.
            # In this case, the builtins are stripped to prevent access to dangerous functions, but in a production environment, a safer expression parser should be used.
            # eg. of a safer expression parser is the ast module in python, which can parse expressions without executing them.
            # use that instead of eval in here. 
            # For example, you can use ast.literal_eval() to safely evaluate strings containing Python literals (like numbers, strings, tuples, lists, dicts, booleans, and None).
            
            return {"result": ast.literal_eval(expression)}, False #false indicates that the tool executed successfully without errors.
        #example of failed tool execution: if the expression is invalid, ast.literal_eval() will raise a ValueError or SyntaxError, which will be caught by the except block and return an error message.
        # will False be returned in that case? Yes, the second value in the tuple will be True, indicating that an error occurred during tool execution.
        #what's the syntax of a tuple in python? A tuple is a collection of ordered, immutable elements. It is defined by enclosing the elements in parentheses, separated by commas. For example, (1, 2, 3) is a tuple containing three integers. In this case, the function returns a tuple containing a dictionary with the result and a boolean indicating whether an error occurred.
        #why above return statement is tuple without parentheses? In Python, parentheses are optional when defining a tuple, as long as there is at least one comma. So the return statement is returning a tuple with two elements: a dictionary and a boolean. The parentheses can be added for clarity, but they are not required.

            # return {"result": eval(expression, {"__builtins__": {}}, {})}, False
        except Exception as e:
            return {"error": str(e)}, True #tuple of dictionary and boolean indicating an error occurred because the tool execution failed.
    elif tool_name == "web_search":
        query = tool_input.get("query", "")
        # STEP 1 (web search stub): returns mock results.
        # WHY it contains a concrete number: the multi-step test (STEP 5) needs
        # Claude to search FIRST, then feed the found value into the calculator.
        # An echo-only stub gives it nothing to calculate with.
        return {
            "results": [ #list of dicts
                {
                    "title": f"Mock result for: {query}",
                    "snippet": "The population of Paris is about 2,100,000 and "
                               "the population of Berlin is about 3,700,000.",
                }
            ]
        }, False #false indicates that the tool executed successfully without errors.
    # Unknown tool: report it back instead of returning None / crashing, so
    # Claude can see the failure and recover.
    return {"error": f"Unknown tool: {tool_name}"}, True # tuple of dictionary and boolean indicating an error occurred because the tool is unknown.

#example of request as dictionary: request = {"model": "claude-sonnet-5", "max_tokens": 4096, "tools": tools, "messages": messages, "betas": ["advanced-tool-use-2025-11-20"]}
#example of output of json.dumps for above request will look like this:
#{
#  "model": "claude-sonnet-5",
#  "max_tokens": 4096,
#  "tools": [
#    {
#      "type": "tool_search_tool_regex_20251119",
#      "name": "tool_search_tool_regex"
#    },
#    {
#      "name": "calculator",
#      "defer_loading": true,
#      "description": "a calculator tool that accepts expression, returns result",
#      "input_schema": {
#        "type": "object",
#        "properties": {
#          "expression": {
#            "type": "string",
#            "description": "The mathematical expression to evaluate"
#          }
#        },
#        "required": ["expression"]
#      }
#    },
#    {
#      "name": "web_search",
#      "defer_loading": true,
#      "description": "Looks up information on the web",
#      "input_schema": {
#        "type": "object",
#        "properties": {
#          "query": {
#            "type": "string",
#            "description": "The search query"
#          }
#        },
#        "required": ["query"]
#      }
#    }
#  ],
#  "messages": [
#    {
#      "role": "user",
#      "content": "Search for the populations of Paris and Berlin, then calculate how many times bigger Berlin is."
#    }
#  ],
#  "betas": ["advanced-tool-use-2025-11-20"]
#}

# The request is a dictionary that contains the parameters for the API call, while the response is an instance of a class that represents the API response. The response object may contain additional metadata or methods that are not part of the actual response data, which is why we use the model_dump() method to extract the relevant data as a dictionary for logging or printing.
def log_request_response(request, response):
    print(f"Request: {json.dumps(request, indent=2)}") #json.dumps() is a method that converts a Python object into a JSON string. The indent parameter specifies the number of spaces to use for indentation in the output JSON string. In this case, it is set to 2, which means that the output JSON string will be pretty-printed with an indentation of 2 spaces.
    #model_dump() is a method that returns a dictionary representation of the response object. It is used to convert the response object into a JSON-serializable format so that it can be printed or logged. The json.dumps() method is then used to convert the dictionary into a JSON string for pretty-printing.
    #why model_dump() is not used in request? Because the request is already a dictionary, so it can be directly passed to json.dumps() for pretty-printing. The model_dump() method is only needed for the response object, which is an instance of a class and needs to be converted into a dictionary before it can be serialized to JSON.
    #but you said above that response is a dict. Why do we need model_dump()? The response is an instance of a class that represents the API response, and it may contain additional metadata or methods that are not part of the actual response data. The model_dump() method extracts the relevant data from the response object and returns it as a dictionary, which can then be serialized to JSON for logging or printing.
    
    print(f"Response: {json.dumps(response.model_dump(), indent=2)}")


def run_agentic_loop(user_input):
    """
    Do not build own client from anthropic.Client(). That client authenticates with an API key, and your gateway
    has API keys turned off. It will return 401: x-api-key auth disabled; authenticate via Okta JWT.
    Instead, use get_anthropic_client() from anthropic_chat.py. It uses ANTHROPIC_BASE_URL which is pointed to the gateway

    Returns the final text answer (or None if the loop stopped abnormally).
    """

    client = get_anthropic_client()
    print(f"[debug] base_url: {client.base_url}")

    # The conversation history. The API is stateless: Claude only "remembers"
    # earlier turns and tool results because we resend this whole list each call.
    # the structure of messages is a list of dictionaries, where each dictionary represents a message in the conversation. Each message has a "role" (either "user" or "assistant") and "content" (the text of the message). When Claude requests a tool, the content will be a list of tool_use blocks, which are also dictionaries that contain information about the requested tool and its input.
    # so the only two keys in disctionaries in messages are "role" and "content". The "role" key indicates whether the message is from the user or the assistant (Claude), and the "content" key contains the text of the message or a list of tool_use blocks if Claude is requesting a tool.
    # is there a structure for content key or is it just a string? 
    # The content key can either be a string (for regular messages) or a list of tool_use blocks (for tool requests). When Claude is requesting a tool, the content will be a list of dictionaries, where each dictionary represents a tool_use block. Each tool_use block contains information about the requested tool, including its name, input parameters, and any other relevant metadata. When the content is a string, it represents the text of the message from either the user or the assistant.
    messages = [{"role": "user", "content": user_input}]

    # STEP 2: the agentic loop.
    # WHY a loop: one request/response is not enough when Claude needs tools. It
    # asks for a tool, we run it, we send the result back, and Claude may then
    # ask for another tool or finish. We repeat until Claude says it is done.
    # The iteration counter feeds the STEP 6 safety cap.
    for iteration in range(1, MAX_ITERATIONS + 1):
        # (The exercise says client.messages.create; the gateway needs the beta
        # endpoint because of the tool search / defer_loading feature.)
        #In the Anthropic SDK, client.messages.create calls the standard, generally available Messages API, while client.beta.messages.create calls the beta namespace to access experimental features and pass betas / anthropic-beta headers.
        # advanced-tool-use-2025-11-20 solves three big headaches when giving Claude lots of tools or complex data tasks: running out of memory (context), slow back-and-forth loops, and Claude getting confused about how to fill out tool inputs.
        
        # example of using beta is client.beta.messages.create(... , betas=["advanced-tool-use-2025-11-20"]) which enables the advanced tool use feature in the API request.
        # 1. Tool Search Tool ("Look up tools only when needed")
        # • The problem: Normally, if your app has 500 tools (like Slack, Jira, GitHub, and Google Drive actions), you have to hand Claude the entire 500-page instruction manual on every single message. That wastes money, slows things down, and confuses the model.
        # How it works: You mark most tools as "hidden" (defer_loading: true) and give Claude a search bar. Claude searches for and loads only the 2 or 3 tools it actually needs for the current question.
        # Real-world example: A customer support bot connects to dozens of company apps. When a user asks, "Where is my refund?", Claude searches its tool catalog for "refund", loads only the get_stripe_refund_status tool, and ignores the other 499 tools.
        # 2. Tool Use examples
        #• The problem: Technical schemas tell Claude what type of data a tool expects (like "text" or "number"), but they don't show real-world formatting quirks or conventions.'
        #'How it works: You attach 2 or 3 real examples (input_examples) directly to a tool's definition so Claude can copy the exact pattern.
        #• Real-world example: You have a create_support_ticket tool. A basic schema just says priority: string and due_date: string. By adding an example showing {"priority": "P1-URGENT", "due_date": "2026-12-10"}, Claude immediately learns your company's exact naming style instead of guessing "high" or "tomorrow".
        # 3. Programatic Tool calling - • The problem: Normally, if Claude needs to check 50 items, it calls a tool once, reads the result, calls the tool a second time, reads the result, and repeats 50 times. Every step requires a full AI round-trip and dumps huge piles of raw data into Claude's memory.
        #• How it works: Claude writes a quick Python script inside a secure sandbox that calls your tools inside a loop, filters the data, and only shows Claude the final answer.
        #• Real-world example: You ask, "Which of our 200 sales reps went over their travel budget last month?" Instead of making 200 separate back-and-forth calls and reading thousands of raw receipts, Claude writes a tiny Python loop to fetch each rep's expenses, adds them up in code, and only sends you the 3 names that went over budget.
        #1. The Normal Way (Chatting back and forth)
        # 1. Claude says: "Please run get_expenses(rep_id=1)."
        # 2. Your app runs your Python/JS function, queries your database, and sends 500 lines of raw JSON receipts back to Claude.
        # 3. Claude reads all 500 lines, does the math in its head, and says: "Okay, now run get_expenses(rep_id=2)."
        # 4. This repeats 200 times. Claude has to read every single receipt and think between every single call.
        # 2. Programmatic Tool Calling (Pause-and-resume script)
        # 1. Claude writes a small Python script inside Anthropic's sandbox that looks like this:python
        #over_budget = []
        #for rep in get_sales_reps():  # <-- Calls your tool name like a normal function
        #  expenses = get_expenses(rep["id"])  # <-- Calls your tool inside a loop
        #  total = sum(item["amount"] for item in expenses)
        # if total > 5000:
        # over_budget.append(rep["name"])
        # print(over_budget)
        #in summary. "Instead of asking the user application to repeatedly run a tool (with different parameters) and adding every raw result into the context window, Claude writes a Python script to orchestrate the calls and process the outputs. Each time the script needs a tool, it pauses so the user application can run it on the user side and pass the result back into the script. Instead of dumping all those raw results into the context window, Claude only adds the final, filtered output from the script—saving context and tokens."

        #client.messages.create() is a method that sends a message to the Claude model and receives a response. It takes several parameters, including the model name, maximum tokens, tools, messages, and optional beta features. The method returns a response object that contains the model's output, including any tool use requests or final answers.
        response = client.messages.create(
            model="claude-sonnet-5",
            max_tokens=4096,
            tools=tools,
            messages=messages,
            #betas=["advanced-tool-use-2025-11-20"],
        )
        #type of response is anthropic_sdk.models.response.Response
        #which looks like this:
        #Response(
        #  content=[
        #    ToolUseBlock(
        #      id='tool_use_1',
        #      type='tool_use',
        #      name='web_search',
        #      input={'query': 'population of Paris'},
        #      input_schema={'type': 'object', 'properties': {'query': {'type: 'string', 'description': 'The search query'}}, 'required': ['query']},
        #      input_examples=[{'query': 'population of Paris'}, {'query': 'population of Berlin'}]
        #    )
        #  ],
        #  stop_reason='tool_use',
        #  model='claude-sonnet-5',
        #  model_version='2025-11-20',
        #  model_type='chat',
        #  model_id='claude-sonnet-5',
        #  model_family='claude-sonnet',...
        #content is a list of blocks, where each block can be a text block or a tool_use block. The stop_reason indicates why the model stopped generating output, which can be "end_turn" if the model has finished its response, or "tool_use" if the model is requesting a tool to be executed.
        # can content have both text and tool_use blocks in the same response? Yes, the content can have both text and tool_use blocks in the same response. For example, Claude may provide some text output explaining its reasoning or asking for clarification, followed by a tool_use block requesting a specific tool to be executed. The API requires that each tool_use block in the response is accompanied by a corresponding tool_result block in the next user message, so that Claude can continue its reasoning based on the results of the tool execution.
        #can there be only one tool_use_block and one text block in the same response? Yes, there can be only one tool_use block and one text block in the same response. However, Claude can also request multiple tools in a single turn, which would result in multiple tool_use blocks in the content. The API requires that each tool_use block is accompanied by a corresponding tool_result block in the next user message, so that Claude can continue its reasoning based on the results of the tool execution.
        #should text_block be ignored if tool_use_block is present in the same response? No, the text block should not be ignored if a tool_use block is present in the same response. The text block may contain important information or context that Claude is providing alongside its tool request. The API requires that each tool_use block is accompanied by a corresponding tool_result block in the next user message, but the text block can still be included in the response and should be processed accordingly.
        #what's teh way to map tool_use_block to tool_result_block? The mapping between a tool_use block and its corresponding tool_result block is done using the "tool_use_id" field. Each tool_use block has a unique "id" that identifies it, and when sending the results back to Claude, the tool_result block must include the same "tool_use_id" to indicate which tool_use block it is responding to. This ensures that Claude can correctly associate the results with the specific tool request it made.
        print(f"[iteration {iteration}] stop_reason={response.stop_reason}")
        #model_dump() is a method that returns a dictionary representation of the response object. It is used to convert the response object into a JSON-serializable format so that it can be printed or logged. The json.dumps() method is then used to convert the dictionary into a JSON string for pretty-printing.
        print(f"response: {json.dumps(response.model_dump(), indent=2)}")

        # STEP 2: branch on stop_reason.
        # WHY stop_reason: it is the API's own, deterministic signal of why
        # generation stopped. Alternatives are unreliable: checking whether the
        # content "looks like" a final answer, parsing the text for phrases like
        # "I'm done", or checking only for text blocks (Claude often writes text
        # AND requests a tool in the same turn).

        # STEP 4: end_turn = Claude finished the task.
        # WHY: this is the normal exit. Extract all text blocks (content is a
        # list of blocks; it may not start with text) and return the answer.
        if response.stop_reason == "end_turn":
            # WHY join: the content may have multiple text blocks, and we want to return them as a single string. The join() method concatenates the text from all text blocks into one string.
            # as stop_reason is end_turn, we can assume that the content contains only text blocks and no tool_use blocks. Therefore, we can safely extract the text from each block and join them together to form the final answer.
            final_text = "".join(b.text for b in response.content if b.type == "text")
            print("Final response:", final_text)
            return final_text

        # STEP 3: tool_use = Claude wants us to run one or more tools.
        if response.stop_reason == "tool_use":
            # WHY a for loop: Claude can request several tools in ONE turn
            # (parallel tool calls). The API requires a tool_result for EVERY
            # tool_use block in the next user message, or it returns a 400
            # ("tool_use ids were found without tool_result blocks").
            tool_results = []
            for tool_block in (b for b in response.content if b.type == "tool_use"):
                print(f"Claude wants to call: {tool_block.name} with {tool_block.input}")
                #map tuple returned by execute_tool to result and is_error variables. result is a dictionary containing the output of the tool execution, and is_error is a boolean indicating whether an error occurred during tool execution.
                result, is_error = execute_tool(tool_block.name, tool_block.input)
                print(f"Tool returned: {json.dumps(result, indent=2, default=str)}")
                #is there a defined structure for tool_results? Yes, tool_results is a list of dictionaries, where each dictionary represents the result of a tool execution. Each dictionary contains the following keys:
                # - "type": A string indicating the type of the block, which is always "tool_result" for tool results.
                # - "tool_use_id": A string that ties the result to the exact tool_use block it answers, which is important for parallel calls.
                # - "content": A JSON-encoded string containing the result of the tool execution. The result is a dictionary that may contain either the output of the tool or an error message.
                # - "is_error": A boolean indicating whether an error occurred during tool execution. If True, it tells Claude that the tool failed so it can fix its input or try another approach.

                tool_results.append(
                    {
                        "type": "tool_result",
                        # WHY the id: ties this result to the exact tool_use
                        # block it answers, which matters with parallel calls.
                        "tool_use_id": tool_block.id,
                        "content": json.dumps(result, default=str),
                        # WHY is_error: tells Claude the tool failed so it can
                        # fix its input or try another approach.
                        "is_error": is_error,
                    }
                )

            # WHY both appends, in this order: Claude's turn (including its
            # tool_use blocks) must be in the history before the results that
            # answer it, and tool results are sent with role "user". Without the
            # assistant message, the results would reference ids Claude never
            # issued. Without the results, Claude can't continue reasoning.
            messages.append({"role": "assistant", "content": response.content})
            
            messages.append({"role": "user", "content": tool_results})
            continue  # STEP 5: go around again so Claude can use the results.

        # Any other stop reason (max_tokens, refusal, ...): not something we can
        # fix by looping, so stop instead of resending the same request.
        # what are the different stop reasons that can be returned by the API? The different stop reasons that can be returned by the API include:
        # - "end_turn": The model has finished its response and does not require any further input or tool calls.
        # - "tool_use": The model is requesting the execution of one or more tools and expects the results to continue its reasoning.
        # - "max_tokens": The model has reached the maximum token limit for the response, and cannot generate any more output.
        # - "refusal": The model has refused to generate a response, possibly due to content policy restrictions or other reasons.
        # - "error": An error occurred during the model's processing, which could be due to various issues such as invalid input or internal server errors.
        # - "timeout": The model's response generation timed out, and it was unable to complete the request in the allotted time.
        # - "unknown": An unknown stop reason was encountered, which may require further investigation
        logger.warning("Stopped with unexpected stop_reason=%s", response.stop_reason)
        return None

    # STEP 6: only reached if the for loop used all iterations without
    # returning, i.e. the safety cap triggered. Should never happen normally.
    logger.warning(
        "Safety cap hit: agentic loop reached MAX_ITERATIONS=%d without end_turn. "
        "Stopping to avoid a runaway loop.",
        MAX_ITERATIONS,
    )
    return None


def start_program():
    # Reads requests from stdin and runs the agentic loop until each is complete.
    #
    # STEP 5 (test): try a prompt that needs sequential tool calls, e.g.
    #   "Search for the populations of Paris and Berlin, then calculate how many
    #    times bigger Berlin is."
    # Expect: iteration 1 -> web_search (stop_reason=tool_use), iteration 2 ->
    # calculator (tool_use), iteration 3 -> final answer (end_turn). That is at
    # least two tool-call iterations before end_turn, well under MAX_ITERATIONS.
    print("Welcome to the agentic loop program. You can either calculate expressions or do web search.")
    while True:
        user_input = input("I can either calcualte expressions or do web search. Enter your request (or 'exit' to quit): ")
        if user_input.lower() == 'exit':
            break
        run_agentic_loop(user_input)

"""
Try this prompt: "Search for the populations of Paris and Berlin, 
then calculate how many times bigger Berlin is." 
You should see iteration 1 and iteration 2 end with stop_reason=tool_use, 
then a final end_turn. Claude may batch both searches into a single turn, 
which is fine. The calculator call still has to come in a later iteration, 
because it needs the search results.
"""

if __name__ == "__main__":
    start_program()
