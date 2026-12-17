"""
One-off connectivity check for Splunk Agent Observability, following the
official "Log your first trace" quickstart. Run before wiring observability
into the real bot — if this fails, the problem is account/token/realm
config, not app code.

Usage: venv/bin/python scripts/smoke_test_splunk_ao.py
"""
from datetime import datetime
from anthropic import Anthropic
from dotenv import load_dotenv

from splunk_ao import splunk_ao_context

load_dotenv()

print("Connecting to Splunk Agent Observability...")
splunk_ao_context.init(project="it-assistant", agent_stream="dev")
print("Splunk-AO logging initialized.\n")

logger = splunk_ao_context.get_logger_instance()
logger.start_session()

client = Anthropic()

system_prompt = (
    "You are a helpful assistant that wants to provide a user as much "
    "information as possible. Avoid saying I don't know."
)
user_prompt = "Plan a trip for me"
model_name = "claude-sonnet-5"

logger.start_trace(name="Conversation step", input=user_prompt)

messages = [{"role": "user", "content": user_prompt}]
start_time_ns = datetime.now().timestamp() * 1_000_000_000

print(f"Asking {model_name}...")
response = client.messages.create(
    max_tokens=1024,
    messages=messages,
    system=system_prompt,
    model=model_name,
)
print("Response received.\n")

response_text = response.content[0].text
logged_messages = [{"role": "system", "content": system_prompt}] + messages

logger.add_llm_span(
    input=logged_messages,
    output=response.content[0].text,
    model=model_name,
    num_input_tokens=response.usage.input_tokens,
    num_output_tokens=response.usage.output_tokens,
    total_tokens=response.usage.input_tokens + response.usage.output_tokens,
    duration_ns=(datetime.now().timestamp() * 1_000_000_000) - start_time_ns,
)

logger.conclude(output=response.content[0].text)

print(response_text)
print("\nSPLUNK-AO INFORMATION:")
print(f"Project: {logger.project_name}")
print(f"Agent Stream: {logger.agent_stream_name}")
