"""Unit tests for the revocation store (no ASGI app)."""

from __future__ import annotations

import logging
import time

from lauren import InMemoryRevocationStore, RevocationStore
from lauren._sessions._config import resolve_session_config
from lauren.sessions import SessionConfig


class TestTokenDenyList:
    async def test_revoke_and_check(self):
        store = InMemoryRevocationStore()
        assert await store.is_token_revoked("t1") is False
        await store.revoke_token("t1")
        assert await store.is_token_revoked("t1") is True

    async def test_unrevoked_token_is_false(self):
        store = InMemoryRevocationStore()
        await store.revoke_token("t1")
        assert await store.is_token_revoked("other") is False

    async def test_ttl_expiry_prunes(self):
        now = [0.0]
        store = InMemoryRevocationStore(clock=lambda: now[0])
        await store.revoke_token("t1", ttl=1)
        assert await store.is_token_revoked("t1") is True
        # Move the injected clock past the entry; the next check prunes and reports False.
        now[0] = 1.0
        assert await store.is_token_revoked("t1") is False
        assert store._token_count() == 0


class TestUserCutoff:
    async def test_no_cutoff_by_default(self):
        store = InMemoryRevocationStore()
        assert await store.user_cutoff("u1") is None

    async def test_revoke_user_sets_cutoff(self):
        store = InMemoryRevocationStore()
        await store.revoke_user("u1", cutoff=1000.0)
        assert await store.user_cutoff("u1") == 1000.0

    async def test_revoke_user_defaults_cutoff_to_now(self):
        store = InMemoryRevocationStore()
        before = time.time()
        await store.revoke_user("u1")
        cutoff = await store.user_cutoff("u1")
        assert cutoff is not None and cutoff >= before

    async def test_a_cutoff_never_gets_lower_nor_ends_sooner(self):
        now = [0.0]
        store = InMemoryRevocationStore(clock=lambda: now[0])
        await store.revoke_user("u1", cutoff=1000.0, ttl=10)
        await store.revoke_user("u1", cutoff=5.0, ttl=1)
        assert await store.user_cutoff("u1") == 1000.0
        now[0] = 9.0
        assert await store.user_cutoff("u1") == 1000.0
        await store.revoke_user("u1", cutoff=2000.0, ttl=5)
        now[0] = 13.0
        assert await store.user_cutoff("u1") == 2000.0
        now[0] = 14.0
        assert await store.user_cutoff("u1") is None

    async def test_user_cutoff_ttl_prunes(self):
        now = [0.0]
        store = InMemoryRevocationStore(clock=lambda: now[0])
        await store.revoke_user("u1", cutoff=1000.0, ttl=1)
        now[0] = 1.0
        assert await store.user_cutoff("u1") is None


class TestBoundedInMemoryRevocation:
    async def test_evicts_beyond_max_entries_and_warns_once(self, caplog):
        store = InMemoryRevocationStore(max_entries=1)
        with caplog.at_level(logging.WARNING, logger="lauren"):
            await store.revoke_token("t1", ttl=60)
            await store.revoke_token("t2", ttl=60)
            await store.revoke_token("t3", ttl=60)
        assert not await store.is_token_revoked("t1")
        assert await store.is_token_revoked("t3")
        warnings = [r for r in caplog.records if "InMemoryRevocationStore is full" in r.getMessage()]
        assert len(warnings) == 1

    async def test_sweeps_expired_user_cutoffs_that_are_never_read(self):
        now = [0.0]
        store = InMemoryRevocationStore(sweep_interval=10, clock=lambda: now[0])
        await store.revoke_user("u1", cutoff=5.0, ttl=5)
        now[0] = 11.0
        await store.revoke_user("u2", cutoff=6.0, ttl=5)
        assert len(store._users) == 1


class TestRevocationStoreProtocol:
    def test_inmemory_satisfies_protocol(self):
        assert isinstance(InMemoryRevocationStore(), RevocationStore)


class TestRevocationConfigValidation:
    def test_revocation_requires_finite_lifetime(self):
        from lauren.exceptions import SessionConfigError

        try:
            resolve_session_config(
                SessionConfig(
                    secret="x" * 32,
                    revocation_store=InMemoryRevocationStore(),
                    max_age=None,
                    idle_timeout=None,
                )
            )
            raise AssertionError("expected SessionConfigError")
        except SessionConfigError:
            pass

    def test_revocation_with_idle_timeout_is_allowed(self):
        resolved = resolve_session_config(
            SessionConfig(
                secret="x" * 32,
                revocation_store=InMemoryRevocationStore(),
                max_age=None,
                idle_timeout=900,
            )
        )
        assert resolved.revocation is not None
        assert resolved.user_id_key == "user_id"

    def test_revocation_off_by_default(self):
        resolved = resolve_session_config(SessionConfig(secret="x" * 32))
        assert resolved.revocation is None
