"""Property tests for the global middleware order produced by plugins (F25).

The documented order is
``[plugin "outermost"] + [session engine] + [plugin "outer"] + [user list] + [plugin "inner"]``.
For *any* plugin list, positions and user list the final order must be a stable
function of (plugin order, positions, user list) that contains every
contribution exactly once.
"""

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from lauren import AppBuilder, LaurenFactory, LaurenPlugin, controller, get, middleware, module  # noqa: E402
from lauren.sessions import SessionConfig  # noqa: E402

POSITIONS = ("outermost", "outer", "inner")


def make_middleware(name: str) -> type:
    @middleware()
    class Mw:
        async def dispatch(self, request, call_next):
            return await call_next(request)

    Mw.__name__ = Mw.__qualname__ = name
    return Mw


@controller("/")
class _Ctl:
    @get("/ping")
    async def ping(self) -> dict:
        return {}


@module(controllers=[_Ctl])
class _Root: ...


class _Recorder(LaurenPlugin):
    def __init__(self, name: str, contributions: list[tuple[str, type]]) -> None:
        self.name = name
        self._contributions = contributions

    def on_app_init(self, app: AppBuilder) -> None:
        for position, cls in self._contributions:
            app.add_global_middleware(cls, position=position)  # type: ignore[arg-type]


#: One plugin = the positions of the middlewares it contributes (each becomes a unique class).
plugin_specs = st.lists(
    st.lists(st.sampled_from(POSITIONS), max_size=4),
    max_size=5,
)


@given(specs=plugin_specs, user_count=st.integers(min_value=0, max_value=3), sessions=st.booleans())
@settings(max_examples=25, deadline=None)
def test_the_final_order_is_the_documented_stable_function(specs, user_count, sessions):
    serial = 0
    plugins = []
    expected: dict[str, list[type]] = {position: [] for position in POSITIONS}
    for index, positions in enumerate(specs):
        contributions = []
        for position in positions:
            cls = make_middleware(f"M{serial}")
            serial += 1
            contributions.append((position, cls))
            expected[position].append(cls)
        plugins.append(_Recorder(f"plugin-{index}", contributions))
    user = [make_middleware(f"U{n}") for n in range(user_count)]

    app = LaurenFactory.create(
        _Root,
        global_middlewares=user,
        sessions=SessionConfig(secret="s" * 32) if sessions else None,
        plugins=plugins,
    )

    actual = list(app._global_middlewares)
    engine = [cls for cls in actual if cls not in {*user, *sum(expected.values(), [])}]
    assert len(engine) == (1 if sessions else 0)
    assert actual == [*expected["outermost"], *engine, *expected["outer"], *user, *expected["inner"]]
    # Every contribution exactly once.
    assert len(actual) == len(set(actual)) == len(user) + len(engine) + sum(map(len, expected.values()))


@given(specs=plugin_specs)
@settings(max_examples=12, deadline=None)
def test_building_twice_gives_the_same_order(specs):
    classes = [
        [make_middleware(f"M{i}_{j}") for j, _ in enumerate(positions)] for i, positions in enumerate(specs)
    ]

    def build():
        plugins = [
            _Recorder(f"plugin-{i}", list(zip(positions, classes[i]))) for i, positions in enumerate(specs)
        ]
        return [cls.__name__ for cls in LaurenFactory.create(_Root, plugins=plugins)._global_middlewares]

    assert build() == build()
