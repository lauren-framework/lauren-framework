"""Property: what the handler receives equals what the caller passed to ``api.call``.

The client's encoding is the exact inverse of the server's extraction for path, query
list, header, cookie and body parameters — the comma-versus-repeated-key class of
drift cannot happen through the client.
"""

from __future__ import annotations

import datetime
import string
from collections.abc import Iterator

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from lauren.client import ApiClient, SyncApiClient  # noqa: E402
from tests.integration.client_app import CreateUser, MiscController, UserController, build_app  # noqa: E402

#: Text a path segment can carry intact: no "/", no whitespace or control characters.
_SEGMENT = st.text(
    st.characters(blacklist_categories=("Cs", "Cc", "Zs", "Zl", "Zp"), blacklist_characters="/\\"),
    min_size=1,
    max_size=16,
).filter(lambda text: text not in (".", ".."))
#: Header values travel as latin-1 without surrounding whitespace.
_HEADER = st.text(string.ascii_letters + string.digits + "-_.~:;=+@!$'*&", min_size=1, max_size=24)
#: RFC 6265 cookie-octets: a cookie value the client can send without escaping.
_COOKIE = st.text(
    string.ascii_letters + string.digits + "!#$%&'()*+-./:<=>?@[]^_`{|}~", min_size=1, max_size=24
)
#: Any text, commas included, for list items and bodies (no lone surrogates).
_TEXT = st.text(st.characters(blacklist_categories=("Cs", "Cc")), max_size=16)
_SETTINGS = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


@pytest.fixture(scope="module")
def api() -> Iterator[SyncApiClient]:
    with ApiClient.sync_in_process(build_app()) as client:
        yield client


@_SETTINGS
@given(
    name=_SEGMENT,
    count=st.integers(min_value=0, max_value=10**9),
    tags=st.lists(st.integers(min_value=-(10**6), max_value=10**6), max_size=6),
    token=_HEADER,
    session=_COOKIE,
    flag=st.booleans(),
    when=st.datetimes(
        min_value=datetime.datetime(1971, 1, 1),
        max_value=datetime.datetime(2999, 12, 31),
        timezones=st.none(),
    ),
)
def test_path_query_header_and_cookie_values_arrive_unchanged(
    api: SyncApiClient,
    name: str,
    count: int,
    tags: list[int],
    token: str,
    session: str,
    flag: bool,
    when: datetime.datetime,
) -> None:
    echoed = api.call(
        MiscController.echo,
        name=name,
        count=count,
        tags=tags,
        x_token=token,
        session=session,
        flag=flag,
        when=when,
    )
    assert echoed["name"] == name
    assert echoed["count"] == count
    assert echoed["tags"] == tags
    assert echoed["x_token"] == token
    assert echoed["session"] == session
    assert echoed["flag"] is flag
    assert datetime.datetime.fromisoformat(echoed["when"]) == when


@_SETTINGS
@given(items=st.lists(_TEXT.filter(bool), max_size=6), ok=st.booleans())
def test_list_items_keep_their_commas_and_boundaries(api: SyncApiClient, items: list[str], ok: bool) -> None:
    echoed = api.call(MiscController.echo_list, items=items, ok=ok)
    assert echoed == {"items": items, "ok": ok}


@_SETTINGS
@given(name=_TEXT.filter(bool), tags=st.lists(_TEXT, max_size=5))
def test_body_values_arrive_unchanged(api: SyncApiClient, name: str, tags: list[str]) -> None:
    body = CreateUser(name=name, tags=tags)
    assert api.call(MiscController.echo_body, body=body) == body


@_SETTINGS
@given(path=st.lists(_SEGMENT, min_size=1, max_size=4).map("/".join))
def test_wildcard_paths_arrive_unchanged(api: SyncApiClient, path: str) -> None:
    from tests.integration.client_app import FileController

    assert api.call(FileController.tree, path=path) == {"path": path}


@_SETTINGS
@given(ident=st.integers(min_value=1, max_value=10**9))
def test_ids_round_trip_through_the_decoded_model(api: SyncApiClient, ident: int) -> None:
    assert api.call(UserController.get_user, id=ident).id == ident
