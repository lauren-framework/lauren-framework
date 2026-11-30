"""Property tests for effective path composition (F08).

* **Differential** — with no prefixes, composition is the pre-F08 controller
  prefix + route path join (a frozen copy of the old helper below), trailing
  slash rule included, for arbitrary slash-laden inputs.
* **Shape** — a composed path never holds ``//``, always starts with ``/``, and
  composing a composed path again changes nothing.
* **Associativity** — joining ``a, b, c, d`` equals joining any grouping of them.
* **Trees** — for random routing trees, every routed module's prefix is the
  concatenation of its ancestors' paths in order, and so is every compiled route.
"""

from __future__ import annotations

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from lauren import LaurenFactory, Route, RouterModule, controller, get, module  # noqa: E402
from lauren._asgi import _normalize_path  # noqa: E402
from lauren._modules import ModuleGraph  # noqa: E402
from lauren._routing._compose import compose_route_path  # noqa: E402

# ---------------------------------------------------------------------------
# A frozen copy of the pre-F08 helper (``lauren/_asgi/__init__.py::_route_path`` on dev)
# ---------------------------------------------------------------------------


def _old_route_path(prefix: str, path: str) -> str:
    full = _normalize_path(prefix, path)
    declared = path if path.strip("/") else prefix
    if full != "/" and declared.endswith("/") and declared.strip("/"):
        full += "/"
    return full


#: Arbitrary slash-laden text, doubled interior slashes included (the differential only).
raw_paths = st.text(alphabet="/ab1{}", max_size=10)
segments = st.sampled_from(["a", "b", "users", "v1", "{id}", "x-y"])
#: Well-formed path-ish text: any number of leading and trailing slashes around single-slash segments.
paths = st.builds(
    lambda lead, parts, trail: "/" * lead + "/".join(parts) + "/" * trail,
    st.integers(min_value=0, max_value=2),
    st.lists(segments, max_size=3),
    st.integers(min_value=0, max_value=2),
)
prefix_paths = st.lists(segments, max_size=3).map(lambda parts: "".join("/" + part for part in parts))


@given(prefix=raw_paths, path=raw_paths)
def test_without_prefixes_composition_is_the_old_controller_join(prefix: str, path: str) -> None:
    assert compose_route_path((), prefix, path) == _old_route_path(prefix, path)


@given(prefixes=st.lists(paths, max_size=3), prefix=paths, path=paths)
def test_a_composed_path_is_well_formed_and_stable(prefixes: list[str], prefix: str, path: str) -> None:
    composed = compose_route_path(tuple(prefixes), prefix, path)

    assert composed.startswith("/")
    assert "//" not in composed
    # Composing the composed path again (no further pieces) changes nothing.
    assert compose_route_path((composed,), "", "") == composed
    assert compose_route_path((), composed, "") == composed
    assert compose_route_path((), "", composed) == composed


@given(a=paths, b=paths, c=paths, d=paths)
def test_normalising_is_associative_over_any_grouping(a: str, b: str, c: str, d: str) -> None:
    flat = _normalize_path(a, b, c, d)

    assert _normalize_path(_normalize_path(a, b), c, d) == flat
    assert _normalize_path(a, _normalize_path(b, c), d) == flat
    assert _normalize_path(a, b, _normalize_path(c, d)) == flat
    assert _normalize_path(_normalize_path(a, b), _normalize_path(c, d)) == flat
    assert _normalize_path(flat) == flat
    assert flat.startswith("/") and "//" not in flat


@given(
    prefixes=st.lists(prefix_paths, min_size=1, max_size=3), controller_prefix=prefix_paths, path=prefix_paths
)
def test_every_prefix_comes_first_in_order(prefixes: list[str], controller_prefix: str, path: str) -> None:
    composed = compose_route_path(tuple(prefixes), controller_prefix, path)
    leading = _normalize_path(*prefixes).rstrip("/")

    assert composed == leading or composed.startswith(leading + "/") or leading == ""
    assert composed == _normalize_path(*prefixes, controller_prefix, path)


# ---------------------------------------------------------------------------
# Random routing trees
# ---------------------------------------------------------------------------


@st.composite
def tree_shapes(draw: st.DrawFn) -> list[tuple[int, str, str]]:
    """``(parent index or -1, route path, module prefix)`` per node; a parent precedes its children."""
    size = draw(st.integers(min_value=1, max_value=7))
    nodes: list[tuple[int, str, str]] = []
    for index in range(size):
        parent = draw(st.integers(min_value=-1, max_value=index - 1))
        # Parameter names carry the node index: one name twice in a path is a router error.
        route_path = draw(st.sampled_from(["", "/r", "/s/t", f"/{{tenant{index}}}", f"/n{index}"]))
        module_prefix = draw(st.sampled_from(["", "/p", f"/q/{{org{index}}}"]))
        nodes.append((parent, route_path, module_prefix))
    return nodes


def _join(*parts: str) -> str:
    pieces = [part.strip("/") for part in parts if part.strip("/")]
    return "/" + "/".join(pieces) if pieces else ""


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(shape=tree_shapes(), global_prefix=st.sampled_from(["", "/api", "/api/v1"]))
def test_every_routed_modules_path_starts_with_its_ancestors_paths_in_order(
    shape: list[tuple[int, str, str]], global_prefix: str
) -> None:
    modules: list[type] = []
    children: dict[int, list[int]] = {}
    for index, (parent, _, module_prefix) in enumerate(shape):

        @controller(f"/c{index}")
        class Ctrl:
            @get("/")
            async def index(self) -> dict:
                return {}

        modules.append(module(controllers=[Ctrl], prefix=module_prefix)(type(f"M{index}", (), {})))
        children.setdefault(parent, []).append(index)

    def build(parent: int) -> list[Route]:
        return [Route(shape[i][1], modules[i], children=build(i)) for i in children.get(parent, [])]

    root = module(imports=[RouterModule.register(build(-1))])(type("Root", (), {}))

    # Expected tree path of every node: the concatenation of Route.path from the root down.
    expected_tree: dict[int, str] = {}
    for index, (parent, route_path, _) in enumerate(shape):
        expected_tree[index] = _join(expected_tree[parent] if parent >= 0 else "", route_path)

    graph = ModuleGraph()
    graph.compile(root)
    for index, (_, _, module_prefix) in enumerate(shape):
        assert graph.route_prefix(modules[index]) == _join(expected_tree[index], module_prefix)

    app = LaurenFactory.create(root, global_prefix=global_prefix or None)
    paths = {r.path_template for r in app.routes()}
    for index, (_, _, module_prefix) in enumerate(shape):
        expected = _join(global_prefix, expected_tree[index], module_prefix, f"/c{index}") or "/"
        assert expected in paths
