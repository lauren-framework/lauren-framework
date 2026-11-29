"""The lauren-eats shape: an agent runner chosen per request through ``ModuleRef``.

``ChatService`` used to reach a module-level container to resolve
``AgentRunner[agent_cls]``. Here it asks its module's ``ModuleRef`` instead:
no globals, module visibility enforced, and many requests racing to build the
same lazily constructed runner build it exactly once.
"""

from __future__ import annotations

import asyncio
from typing import Any, Generic, TypeVar

import pytest

from lauren import (
    LaurenFactory,
    ModuleRef,
    controller,
    get,
    injectable,
    module,
    use_factory,
)
from lauren.exceptions import MissingProviderError
from lauren.testing import AsyncTestClient

A = TypeVar("A")


class ResearchAgent:
    name = "research"


class SupportAgent:
    name = "support"


class RogueAgent:
    """Has a runner registered in a module the chat module never imports."""

    name = "rogue"


class AgentRunner(Generic[A]):
    """A generic runner token, as in lauren-eats' ``AgentRunner[agent_cls]``."""

    def __init__(self, agent_cls: type) -> None:
        self.agent_cls = agent_cls

    async def run(self, prompt: str) -> str:
        await asyncio.sleep(0)
        return f"{self.agent_cls.name}: {prompt}"


def _runner_provider(agent_cls: type, builds: list[type]) -> Any:
    async def build() -> AgentRunner[Any]:
        builds.append(agent_cls)
        await asyncio.sleep(0)  # yield, so concurrent first requests overlap
        return AgentRunner(agent_cls)

    return use_factory(provide=AgentRunner[agent_cls], factory=build)


def _build_app(builds: list[type]):
    @module(providers=[_runner_provider(RogueAgent, builds)])
    class RogueModule:
        pass

    @injectable()
    class ChatService:
        def __init__(self, refs: ModuleRef) -> None:
            self._refs = refs

        async def runner_for(self, agent_cls: type) -> AgentRunner[Any]:
            return await self._refs.resolve(AgentRunner[agent_cls])  # type: ignore[no-any-return]

    @controller("/chat")
    class ChatController:
        def __init__(self, chat: ChatService) -> None:
            self._chat = chat

        @get("/{agent}")
        async def chat(self, agent: str, prompt: str = "hi") -> dict:
            agents = {"research": ResearchAgent, "support": SupportAgent, "rogue": RogueAgent}
            runner = await self._chat.runner_for(agents[agent])
            return {"reply": await runner.run(prompt)}

    @module(
        imports=[RogueModule],
        controllers=[ChatController],
        providers=[
            ChatService,
            _runner_provider(ResearchAgent, builds),
            _runner_provider(SupportAgent, builds),
        ],
    )
    class ChatModule:
        pass

    return LaurenFactory.create(ChatModule, lazy_startup=False), ChatModule


@pytest.mark.parametrize("callers", [1, 24])
async def test_runner_is_chosen_per_request_and_built_once(callers: int) -> None:
    builds: list[type] = []
    app, _ = _build_app(builds)

    # lifespan="off": nothing builds the singletons up front, so the first
    # requests race to construct the runners.
    async with AsyncTestClient(app, lifespan="off") as client:
        research = await asyncio.gather(
            *(client.get("/chat/research", params={"prompt": f"q{i}"}) for i in range(callers))
        )
        support = await asyncio.gather(*(client.get("/chat/support") for _ in range(callers)))

    assert all(r.status_code == 200 for r in (*research, *support))
    assert [r.json()["reply"] for r in research] == [f"research: q{i}" for i in range(callers)]
    assert {r.json()["reply"] for r in support} == {"support: hi"}
    assert sorted(b.name for b in builds) == ["research", "support"]  # one runner per agent


async def test_module_visibility_is_enforced_for_the_dynamic_lookup() -> None:
    builds: list[type] = []
    app, _ = _build_app(builds)

    async with AsyncTestClient(app, lifespan="off") as client:
        response = await client.get("/chat/rogue")

    # RogueModule's runner is registered but not exported to ChatModule.
    assert response.status_code == 500
    assert builds == []


async def test_two_apps_keep_separate_runners() -> None:
    first_builds: list[type] = []
    second_builds: list[type] = []
    (first, _), (second, _) = _build_app(first_builds), _build_app(second_builds)

    async with AsyncTestClient(first, lifespan="off") as one, AsyncTestClient(second, lifespan="off") as two:
        await one.get("/chat/research")
        await two.get("/chat/research")
        await two.get("/chat/support")

    assert [b.name for b in first_builds] == ["research"]
    assert sorted(b.name for b in second_builds) == ["research", "support"]


async def test_the_service_never_needs_a_module_level_container() -> None:
    builds: list[type] = []
    app, chat_module = _build_app(builds)
    refs = app.container.module_ref(chat_module)

    with pytest.raises(MissingProviderError):
        await refs.resolve(AgentRunner[RogueAgent])
    runner = await refs.strict(False).resolve(AgentRunner[RogueAgent])

    assert runner.agent_cls is RogueAgent
