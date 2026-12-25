# Partial Updates with JSON Merge Patch

`PATCH` changes part of a resource. A model with every field optional cannot
say whether the client left a field out or sent `null`, and nothing validates
the result as a whole. `MergePatch[Model]` does both. It implements JSON Merge
Patch ([RFC 7396](https://www.rfc-editor.org/rfc/rfc7396)):

- a member that is left out keeps its value;
- `null` removes the member;
- an object is merged member by member;
- anything else, arrays included, replaces the old value.

<!-- docs-contract: run -->
```python
from dataclasses import dataclass, field
from typing import Annotated

from lauren import LaurenFactory, MergePatch, controller, module, patch
from lauren.testing import TestClient
from lauren.validation import MinLen


@dataclass
class Address:
    city: str
    zip: str | None = None


@dataclass
class User:
    name: Annotated[str, MinLen(1)]
    nickname: str | None = None
    address: Address | None = None
    tags: list[str] = field(default_factory=list)


USERS = {1: User("Ada", "ada", Address("Turin", "10100"), ["admin"])}


@controller("/users")
class UserController:
    @patch("/{id}")
    async def update(self, id: int, changes: MergePatch[User]) -> User:
        user = changes.apply(USERS[id])     # a new, validated User; USERS[id] is untouched
        if "name" in changes.fields_set:    # sent by the client, null or not
            print("renamed to", user.name)
        USERS[id] = user
        return user


@module(controllers=[UserController])
class AppModule: ...


client = TestClient(LaurenFactory.create(AppModule))
merge = {"content-type": "application/merge-patch+json"}

updated = client.patch(
    "/users/1",
    content=b'{"nickname": null, "address": {"zip": "10121"}, "tags": ["staff"]}',
    headers=merge,
)
assert updated.json() == {
    "name": "Ada",
    "nickname": None,
    "address": {"city": "Turin", "zip": "10121"},
    "tags": ["staff"],
}

refused = client.patch("/users/1", content=b'{"name": null}', headers=merge)
assert refused.status_code == 422
assert refused.json()["error"]["detail"]["issues"][0]["loc"] == ["body", "name"]
assert USERS[1].name == "Ada"
```

## The patch object

| Member | What it is |
|---|---|
| `apply(current)` | Returns a new instance: `current` with the patch merged in, validated by the model. `current` is not changed. |
| `fields_set` | Python names of the top-level fields the client sent, `null` ones included. |
| `fields_removed` | Python names of the top-level fields the client sent as `null`. |

`apply` raises `ExtractorError`, the same 422 an invalid `Json[Model]` body
gets, when the merged result is invalid. The whole result is checked, so a
rule that spans two fields also runs when the patch changes only one of them.

`null` *removes* a field. The field then has its default, and a field without
a default is reported as `missing`. Give a nullable field a default
(`nickname: str | None = None`) if clients may clear it.

Fields the patch does not mention keep their Python values: they are never
written to JSON and read back, so a `SecretStr` or a field excluded from
responses survives. The new instance can share such a value with the old one.

## Models

`MergePatch` takes one model class: a Pydantic model or dataclass, a
`msgspec.Struct`, a dataclass, a `TypedDict` or a `NamedTuple`. The result is
always the declared model, even when `current` is an instance of a subclass.
Models are always validated, whatever `ValidationPolicy(stdlib_models=...)`
says.

These fail at startup with `UnresolvableParameterError`:

- a union (`MergePatch[A | B]`, `MergePatch[Discriminated[...]]`), a list, a
  dict or a scalar. Unions *inside* a model work: an object is merged into the
  variant the field currently holds;
- a `msgspec.Struct` with `array_like=True`, a Pydantic `RootModel`: their JSON form
  is not an object with members;
- a Pydantic field that is read only through an `AliasPath`, which has no
  member name of its own. Add a plain name with `AliasChoices`;
- a dataclass with a required `InitVar`, because an instance does not keep it.

**Names.** A patch uses the names a `Json[Model]` body uses: validation
aliases in Pydantic, `rename=` in msgspec, `Alias` and `rename="camel"` in
stdlib models. The Python name works only where the model accepts it too
(`populate_by_name`). `fields_set` always holds Python names.

**Unknown members** follow the model: ignored by default, a 422 with
`extra="forbid"` or `forbid_unknown_fields=True`, kept with Pydantic's
`extra="allow"`. They are not in `fields_set`.

## Media types and limits

A route with a `MergePatch` parameter accepts `application/merge-patch+json`
and `application/json`. Everything else gets a 415 that lists both in
`Accept-Patch`, also without `strict_content_type`. To insist on the RFC's
type, declare it:

<!-- docs-contract: fragment -->
```python
@patch("/{id}", consumes=["application/merge-patch+json"])
async def update(self, id: int, changes: MergePatch[User]) -> User: ...
```

`max_body_size` applies as for any body. A patch that nests deeper than 64
levels, or that is not a JSON object, is a 422 at `["body"]`.

The OpenAPI document describes the body as `<Model>Patch`: every member is
optional and nullable, at every level, and array items keep their full schema.
The typed clients take the patch as a plain `dict`, so that `None` reaches the
server as `null`.

To stop two clients from overwriting each other, combine it with
[`If-Match`](conditional-requests.md).
