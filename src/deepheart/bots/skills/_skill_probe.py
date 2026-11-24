"""Fixed read-only framework probe run inside the skill validation sandbox."""

import hashlib
import sys
from pathlib import Path

SKILL_ROOT = "/reviewed-skills/"
READ_ONLY_FILESYSTEM = ["ls", "read_file", "glob", "grep"]
SMOKE_RECEIPT = "deepheart-skill-smoke-ok"


def probe(name: str, text: str) -> None:
    from deepagents.backends import StateBackend
    from deepagents.backends.utils import create_file_data
    from deepagents.middleware.filesystem import FilesystemMiddleware
    from deepagents.middleware.skills import SkillsMiddleware
    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage, ToolMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langsmith import tracing_context

    class Probe(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            if {tool.name for tool in tools} != set(READ_ONLY_FILESYSTEM):
                raise PermissionError("Skill smoke exposed a tool beyond read-only file operations")
            return self

    path = f"{SKILL_ROOT}{name}/SKILL.md"
    model = Probe(responses=[
        AIMessage(content="", tool_calls=[{
            "name": "read_file", "args": {"file_path": path}, "id": "read-approved-document",
        }]),
        AIMessage(content="Smoke completed"),
    ])
    backend = StateBackend()
    agent = create_agent(
        model=model, middleware=[
            FilesystemMiddleware(backend=backend, tools=READ_ONLY_FILESYSTEM),
            SkillsMiddleware(backend=backend, sources=[SKILL_ROOT]),
        ],
        checkpointer=InMemorySaver(),
    )
    config = {"recursion_limit": 8, "configurable": {"thread_id": "read-only-skill-smoke"}}
    with tracing_context(enabled=False):
        result = agent.invoke(
            {"messages": [{"role": "user", "content": "Read the approved documentation."}],
             "files": {path: create_file_data(text)}},
            config,
        )
    discovered = agent.get_state(config).values.get("skills_metadata", [])
    reads = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    if not any(item["name"] == name for item in discovered) or len(reads) != 1 or reads[0].status != "success":
        raise PermissionError("Documentation skill failed the read-only framework probe")


if __name__ == "__main__":
    version, name, digest, *dependencies = sys.argv[1:]
    if version != f"{sys.version_info.major}.{sys.version_info.minor}":
        raise SystemExit(78)
    content = Path("/inputs/SKILL.md").read_bytes()
    if hashlib.sha256(content).hexdigest() != digest:
        raise SystemExit("Documentation skill digest changed before isolated validation")
    sys.path[:0] = dependencies
    probe(name, content.decode("utf-8"))
    print(SMOKE_RECEIPT)
