"""Personal API tokens and the Usage API (#457): the parts that need no database.

The token's form, its hashing and constant-time comparison, the Usage API's query
and cursor parsing, and the per-token rate limit. What a token may read, end to
end against PostgreSQL and the real auth listener, is in
`test_console_api_tokens.py`.
"""

import hashlib
import hmac
import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock
from uuid import uuid4

from nest.auth.api_tokens_api import (
    USAGE_PARAMETERS,
    RateLimiter,
    parse_usage_query,
    token_json,
    usage_page_json,
)
from nest.authz.api_tokens import (
    UsagePage,
    UsageQuery,
    UsageRow,
    check_name,
    check_scopes,
    decode_cursor,
    encode_cursor,
)
from nest.authz.workload import is_service_token
from nest.db import api_tokens
from nest.db.api_tokens import (
    ADMIN_SCOPE,
    API_TOKEN_PREFIX,
    IDENTITY_SCOPE,
    USAGE_SCOPE,
    ApiToken,
    ApiTokenStore,
    IssuedToken,
    _hash,
    _parse,
    is_api_token,
)

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def a_token(**kw: Any) -> ApiToken:
    defaults: dict[str, Any] = {
        "id": uuid4(),
        "user_id": uuid4(),
        "name": "canopy",
        "scopes": (USAGE_SCOPE,),
        "all_projects": False,
        "project_ids": (uuid4(),),
        "created_at": NOW,
        "expires_at": NOW + timedelta(days=30),
    }
    return ApiToken(**(defaults | kw))


class TokenFormTests(unittest.TestCase):
    def test_a_token_names_its_row_and_carries_a_random_secret(self):
        token_id = uuid4()
        value = f"{API_TOKEN_PREFIX}{token_id.hex}_{'A' * 21}-_{'b' * 20}"
        self.assertEqual(_parse(value), (token_id, f"{'A' * 21}-_{'b' * 20}"))
        self.assertTrue(is_api_token(value))
        # Never mistaken for a service session token, or the reverse.
        self.assertFalse(is_service_token(value))
        self.assertFalse(is_api_token("nest_svc_" + "a" * 40))

    def test_malformed_tokens_are_not_parsed(self):
        good_id = uuid4().hex
        for value in (
            "",
            "nest_pat_",
            f"nest_pat_{good_id}_short",
            f"nest_pat_{good_id}-{'a' * 43}",
            f"nest_pat_{'g' * 32}_{'a' * 43}",
            f"nest_pat_{good_id.upper()}_{'a' * 43}",
            f"nest_pat_{good_id}_{'a' * 42}!",
            f"nest_pat_{good_id}_{'a' * 44}",
            f"Bearer nest_pat_{good_id}_{'a' * 43}",
        ):
            with self.subTest(value=value):
                self.assertIsNone(_parse(value))

    def test_only_a_salted_hmac_of_the_secret_is_kept(self):
        salt = bytes(range(16))
        digest = _hash("secret", salt)
        self.assertEqual(len(digest), 32)
        self.assertNotEqual(digest, hashlib.sha256(b"secret").digest())
        self.assertNotEqual(digest, _hash("secret", bytes(16)))
        self.assertEqual(digest, hmac.new(salt, b"secret", hashlib.sha256).digest())

    def test_an_unknown_or_malformed_token_costs_one_hmac_and_a_constant_time_compare(self):
        database = mock.Mock()
        store = ApiTokenStore(database)
        with (
            mock.patch.object(api_tokens, "_hash", wraps=api_tokens._hash) as hashed,
            mock.patch.object(api_tokens.hmac, "compare_digest", wraps=hmac.compare_digest) as cmp,
        ):
            self.assertIsNone(store.authenticate("nest_pat_not-a-token"))
        self.assertEqual(hashed.call_count, 1)
        self.assertEqual(cmp.call_count, 1)
        # The database was never asked: the token named no row.
        database.connection.assert_not_called()

    def test_an_issued_token_never_prints_its_value(self):
        issued = IssuedToken(a_token(), "nest_pat_" + "c" * 76)
        self.assertNotIn("c" * 20, repr(issued))
        self.assertNotIn("value", token_json(issued.token))

    def test_the_answer_names_a_token_by_a_short_prefix_never_its_secret(self):
        token = a_token()
        answer = token_json(token, NOW)
        self.assertEqual(answer["prefix"], "nest_pat_" + token.id.hex[:8])
        self.assertEqual(answer["state"], "active")
        self.assertEqual(token_json(a_token(expires_at=NOW), NOW)["state"], "expired")
        self.assertEqual(token_json(a_token(revoked_at=NOW), NOW)["state"], "revoked")


class LifetimeTests(unittest.TestCase):
    def test_a_token_lives_at_most_a_year_and_an_admin_token_90_days(self):
        check = ApiTokenStore.check_lifetime
        self.assertEqual(check(NOW, NOW + timedelta(days=365), [USAGE_SCOPE]), NOW + timedelta(365))
        self.assertEqual(
            check(NOW, NOW + timedelta(days=90), [USAGE_SCOPE, ADMIN_SCOPE]),
            NOW + timedelta(days=90),
        )
        for expires, scopes in (
            (NOW + timedelta(days=366), [USAGE_SCOPE]),
            (NOW + timedelta(days=91), [USAGE_SCOPE, ADMIN_SCOPE]),
            (NOW, [USAGE_SCOPE]),
            (NOW - timedelta(seconds=1), [USAGE_SCOPE]),
            (datetime(2027, 1, 1), [USAGE_SCOPE]),
        ):
            with self.subTest(expires=expires, scopes=scopes), self.assertRaises(ValueError):
                check(NOW, expires, scopes)


class ScopeAndNameTests(unittest.TestCase):
    def test_usage_read_is_required_and_identity_must_be_chosen(self):
        self.assertEqual(check_scopes([USAGE_SCOPE]), (USAGE_SCOPE,))
        self.assertEqual(
            check_scopes([ADMIN_SCOPE, IDENTITY_SCOPE, USAGE_SCOPE]),
            (USAGE_SCOPE, IDENTITY_SCOPE, ADMIN_SCOPE),
        )
        for scopes in (
            [],
            [IDENTITY_SCOPE],
            [USAGE_SCOPE, USAGE_SCOPE],
            [USAGE_SCOPE, "runs.submit"],
            "usage.read",
            None,
        ):
            with self.subTest(scopes=scopes), self.assertRaises(ValueError):
                check_scopes(scopes)

    def test_a_name_is_trimmed_and_holds_no_control_characters(self):
        self.assertEqual(check_name("  Canopy sync "), "Canopy sync")
        self.assertEqual(check_name("Café ☕ 日本"), "Café ☕ 日本")
        for name in ("", "   ", "x" * 101, "a\nb", "a\x00", "a\x7fb", "a\x85b", "a\u2028b", 3):
            with self.subTest(name=name), self.assertRaises(ValueError):
                check_name(name)


class UsageQueryTests(unittest.TestCase):
    def test_filters_repeat_or_list_with_commas(self):
        a, b = uuid4(), uuid4()
        query = parse_usage_query(
            f"from=2026-11-01&to=2026-12-01&group_by=user,project&group_by=day"
            f"&project_id={a}&project_id={b},{a}&gpu_type=h100&platform=nano&limit=10"
        )
        self.assertEqual(query.group_by, ("user", "project", "day"))
        self.assertEqual(query.project_ids, (a, b))
        self.assertEqual(query.gpu_types, ("h100",))
        self.assertEqual(query.platforms, ("nano",))
        self.assertIsNone(query.user_ids)
        self.assertEqual(query.limit, 10)
        self.assertEqual(query.start, datetime(2026, 11, 1, tzinfo=UTC))

    def test_malformed_queries_are_refused(self):
        for raw in (
            "group_by=account",
            "group_by=day,month",
            "project_id=alpha",
            "user_id=",
            "limit=0",
            "limit=1001",
            "limit=-1",
            "limit=ten",
            "from=2020-01-01&to=2026-01-01",
            "token=nest_pat_x",
            "from=2026-01-01&from=2026-01-02",
            "cursor=not-a-cursor",
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_usage_query(raw)

    def test_a_cursor_pins_its_query_and_range(self):
        first = parse_usage_query("group_by=user&limit=1")
        cursor = encode_cursor(first, ("user", "x"))
        # Later pages read the range of the first, though `to` defaulted to "now".
        later = parse_usage_query(f"group_by=user&limit=1&cursor={cursor}")
        self.assertEqual((later.start, later.end), (first.start, first.end))
        self.assertEqual(later.after, ("user", "x"))
        # Another query, or another range, does not continue it.
        for raw in (f"group_by=project&cursor={cursor}", f"to=2026-01-01&cursor={cursor}"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_usage_query(raw)
        self.assertEqual(decode_cursor(cursor)[3], ("user", "x"))

    def test_the_audit_keeps_the_querys_shape_never_its_ids(self):
        pid = uuid4()
        shape = UsageQuery(
            NOW - timedelta(days=1), NOW, group_by=("user",), project_ids=(pid,)
        ).shape()
        self.assertEqual(shape["via"], "token")
        self.assertEqual(shape["project_filter"], 1)
        self.assertNotIn(str(pid), str(shape))


class RateLimiterTests(unittest.TestCase):
    def test_each_token_has_its_own_window(self):
        limiter = RateLimiter(limit=2, window=60)
        self.assertEqual(limiter.acquire("a", now=0), 0)
        self.assertEqual(limiter.acquire("a", now=1), 0)
        self.assertEqual(limiter.acquire("a", now=2), 58)
        self.assertEqual(limiter.acquire("b", now=2), 0)
        self.assertEqual(limiter.acquire("a", now=60.5), 0)

    def test_keys_are_bounded(self):
        limiter = RateLimiter(limit=1, window=60, max_keys=3)
        for key in "abcde":
            limiter.acquire(key, now=0)
        self.assertEqual(len(limiter._calls), 3)


class CpuOnlyPlatformTests(unittest.TestCase):
    def test_a_cpu_only_platform_has_no_gpu_hours_not_zero(self):
        gpu, cpu = uuid4(), uuid4()
        start = datetime(2026, 11, 1, tzinfo=UTC)
        query = UsageQuery(start, start + timedelta(days=30), group_by=("platform",))
        page = UsagePage(
            query,
            start + timedelta(days=30),
            [
                UsageRow(key=(str(gpu),), gpu_seconds=7200, attempts_counted=1, platform_id=gpu),
                UsageRow(key=(str(cpu),), attempts_counted=3, platform_id=cpu),
            ],
            None,
            {gpu: "gpu-cluster", cpu: "cpu-cluster"},
            identity=False,
            admin=False,
            cpu_only=frozenset({cpu}),
        )
        rows = usage_page_json(page)["rows"]
        assert isinstance(rows, list)
        by_slug = {r["platform"]["slug"]: r for r in rows}
        self.assertEqual(by_slug["gpu-cluster"]["gpu_hours"], 2.0)
        self.assertEqual(by_slug["gpu-cluster"]["platform"]["gpu"], "available")
        self.assertIsNone(by_slug["cpu-cluster"]["gpu_hours"])
        self.assertIsNone(by_slug["cpu-cluster"]["gpu_seconds"])
        self.assertEqual(by_slug["cpu-cluster"]["platform"]["gpu"], "none")
        self.assertEqual(by_slug["cpu-cluster"]["attempts_counted"], 3)


class RefusalTests(unittest.TestCase):
    def test_not_found_never_says_the_object_exists(self):
        from nest.authz.api_tokens import _deny

        self.assertFalse(_deny("not_found").visible)
        self.assertTrue(_deny("platform_admin_required").visible)


class OpenApiTests(unittest.TestCase):
    """The published spec and the server cannot drift apart."""

    spec: dict[str, Any]

    @classmethod
    def setUpClass(cls):
        path = Path(__file__).parents[1] / "docs/source/usage-api.openapi.json"
        if not path.is_file():
            # The Controller image runs the suite without docs/; the test shards have it.
            raise unittest.SkipTest("docs/source is not in this checkout")
        cls.spec = json.loads(path.read_text())

    def test_the_spec_names_exactly_the_parameters_the_server_reads(self):
        operation = self.spec["paths"]["/api/v1/usage"]["get"]
        self.assertEqual({p["name"] for p in operation["parameters"]}, set(USAGE_PARAMETERS))

    def test_the_spec_lists_the_groups_and_row_fields_the_server_answers(self):
        from nest.db.gpu_usage import GROUPS

        operation = self.spec["paths"]["/api/v1/usage"]["get"]
        group_by = next(p for p in operation["parameters"] if p["name"] == "group_by")
        self.assertEqual(group_by["schema"]["items"]["enum"], list(GROUPS))
        start = datetime(2026, 11, 1, tzinfo=UTC)
        page = UsagePage(
            UsageQuery(start, start + timedelta(days=1), group_by=GROUPS[:-1]),
            start,
            [UsageRow(key=("k",), platform_id=uuid4(), owner_kind="user", user_id=uuid4())],
            None,
            {},
            identity=False,
            admin=False,
        )
        answer = usage_page_json(page)
        schemas = self.spec["components"]["schemas"]
        self.assertEqual(set(answer), set(schemas["UsagePage"]["properties"]))
        rows = answer["rows"]
        assert isinstance(rows, list)
        self.assertLessEqual(set(rows[0]), set(schemas["UsageRow"]["properties"]))
