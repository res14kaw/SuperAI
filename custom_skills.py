"""Validated, local custom-agent profiles stored in SQLite settings."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
)

SETTING = "custom_agents"
MAX_AGENTS = 50
ToolName = Literal["workspace_list", "workspace_read", "workspace_write", "get_repo_map", "search_symbols", "mcp_docs"]
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
TOOLS = {
    "workspace_list": "List workspace files",
    "workspace_read": "Read workspace files",
    "workspace_write": "Edit workspace files",
    "get_repo_map": "Read a repository symbol map",
    "search_symbols": "Search repository symbols",
    "mcp_docs": "Look up public documentation with approval",
}


class AgentFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=60)
    instructions: str = Field(min_length=1, max_length=6000)
    keywords: list[Keyword] = Field(min_length=1, max_length=12)
    tools: list[ToolName] = Field(default_factory=list, max_length=len(TOOLS))
    enabled: StrictBool = True

    @field_validator("keywords", "tools")
    @classmethod
    def unique_items(cls, values):
        return list({value.casefold(): value for value in values}.values())


class AgentChanges(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=1, max_length=60)
    instructions: str | None = Field(default=None, min_length=1, max_length=6000)
    keywords: list[Keyword] | None = Field(default=None, min_length=1, max_length=12)
    tools: list[ToolName] | None = Field(default=None, max_length=len(TOOLS))
    enabled: StrictBool | None = None


class AgentProfile(AgentFields):
    id: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    starter: StrictBool = False


def profile_actions(profile: AgentProfile) -> frozenset[str]:
    options = {"workspace_list": "list", "workspace_read": "read", "workspace_write": "write",
               "get_repo_map": "get_repo_map", "search_symbols": "search_symbols", "mcp_docs": "extension"}
    return frozenset({"respond", *(options[name] for name in profile.tools)})


_STARTERS = (
    AgentProfile(id="starter-code-reviewer", name="Code Reviewer & Refactorer",
                 instructions="Review code for correctness, maintainability and regressions. Start with concrete findings. Use the symbol index to locate relevant definitions and propose small changes.",
                 keywords=["code review", "review my code", "refactorer"],
                 tools=["workspace_list", "workspace_read", "get_repo_map", "search_symbols"], starter=True),
    AgentProfile(id="starter-email-writer", name="Executive Email & Memo Writer",
                 instructions="Draft clear executive emails and memos. Match the intended audience, use the supplied facts and lead with the requested decision or action.",
                 keywords=["draft an email", "executive memo", "write a memo"], starter=True),
    AgentProfile(id="starter-root-cause", name="Troubleshooting & Root-Cause Analyst",
                 instructions="Separate observations from hypotheses. Give the most likely cause and a short sequence of safe verification steps.",
                 keywords=["root cause analysis", "root-cause analysis", "troubleshooting analysis"],
                 tools=["workspace_list", "workspace_read", "get_repo_map", "search_symbols"], starter=True),
)


def validate_profiles(value) -> list[AgentProfile]:
    if not isinstance(value, list) or len(value) > MAX_AGENTS:
        raise ValueError("The custom agent list is invalid.")
    profiles = [AgentProfile.model_validate(item) for item in value]
    if len({profile.id for profile in profiles}) != len(profiles) or len({profile.name.casefold() for profile in profiles}) != len(profiles):
        raise ValueError("Custom agent IDs and names must be unique.")
    return profiles


class CustomAgents:
    def __init__(self, database, redact):
        self.database = database
        self.redact = redact

    def seed(self):
        self.database.change_setting(SETTING, lambda current: current if current is not None else
                                     [agent.model_dump() for agent in _STARTERS])

    def list(self) -> list[AgentProfile]:
        return validate_profiles([self._scrub(item) for item in self.database.get_setting(SETTING, [])])

    def _scrub(self, fields):
        return {key: self.redact(value) if key in {"name", "instructions", "keywords"} else value
                for key, value in fields.items()}

    def create(self, body: AgentFields) -> AgentProfile:
        fields = self._scrub(body.model_dump())
        profile = AgentProfile.model_validate({**fields, "id": uuid4().hex})

        def insert(value):
            profiles = [*(value or []), profile.model_dump()]
            validate_profiles(profiles)
            return profiles

        self.database.change_setting(SETTING, insert)
        return profile

    def update(self, identifier: str, body: AgentChanges) -> AgentProfile:
        fields = self._scrub(body.model_dump(exclude_none=True))

        def update(value):
            profiles = list(value or [])
            for index, record in enumerate(profiles):
                if record["id"] == identifier:
                    saved = AgentProfile.model_validate(self._scrub({**record, **fields}))
                    profiles[index] = saved.model_dump()
                    validate_profiles(profiles)
                    return profiles
            raise KeyError(identifier)

        profiles = self.database.change_setting(SETTING, update)
        return AgentProfile.model_validate(next(item for item in profiles if item["id"] == identifier))
