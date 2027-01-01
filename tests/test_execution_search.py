"""Validation and page tokens for listing filters (`nest.execution_search`).

None of these tests needs a database or the network: every value is plain
Python and every token is a string.
"""

import base64
import unittest
from collections.abc import Collection
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import TypedDict
from uuid import UUID

from nest.execution_search import (
    MAX_QUERY_LENGTH,
    MAX_SLURM_JOB_ID,
    MIN_ID_PREFIX,
    PageTokenFiltersError,
    Position,
    QueryTerms,
    Search,
    environment_digest_filter,
    filters_digest,
    gpu_type_filter,
    like_pattern,
    page_position,
    page_token,
    parse_query,
)

EXECUTION_ID = "0123456789abcdef0123456789abcdef"
DIGEST = "0123456789abcdef"
CREATED = datetime(2026, 3, 4, 5, 6, 7, 890123, tzinfo=UTC)
SUBMITTER = UUID("11111111-1111-4111-8111-111111111111")
OWNER = UUID("22222222-2222-4222-8222-222222222222")
ENVIRONMENT = "sha256:" + "ab" * 32


def _encode(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def _token(rank: str, created: str, execution_id: str, digest: str) -> str:
    return _encode(f"2 {rank} {created} {execution_id} {digest}")


class _Case(unittest.TestCase):
    def assertValueError(self, message, callable_, *args, **kwargs):
        with self.assertRaises(ValueError) as raised:
            callable_(*args, **kwargs)
        self.assertEqual(str(raised.exception), message)
        return raised.exception


class LikePatternTests(unittest.TestCase):
    def test_plain_text_is_wrapped(self):
        self.assertEqual(like_pattern("train"), "%train%")
        self.assertEqual(like_pattern(""), "%%")

    def test_percent_is_escaped(self):
        self.assertEqual(like_pattern("100%"), "%100\\%%")
        self.assertEqual(like_pattern("%"), "%\\%%")

    def test_underscore_is_escaped(self):
        self.assertEqual(like_pattern("a_b"), "%a\\_b%")
        self.assertEqual(like_pattern("_"), "%\\_%")

    def test_backslash_is_escaped(self):
        self.assertEqual(like_pattern("a\\b"), "%a\\\\b%")
        self.assertEqual(like_pattern("\\"), "%\\\\%")

    def test_combined_escapes_are_literal(self):
        self.assertEqual(like_pattern("\\%_"), "%\\\\\\%\\_%")


class ParseQueryTests(_Case):
    def test_empty_or_blank_is_none(self):
        for text in ("", " ", " \t\n "):
            with self.subTest(text=text):
                self.assertIsNone(parse_query(text))
                self.assertIsNone(parse_query(text, names=False))

    def test_surrounding_blanks_are_ignored(self):
        self.assertEqual(parse_query("  42  "), QueryTerms(42, None, "%42%"))
        self.assertEqual(parse_query("  ABCDEF12  "), QueryTerms(None, "abcdef12", "%ABCDEF12%"))
        self.assertEqual(
            parse_query("  deadbeef  ", names=False), QueryTerms(None, "deadbeef", None)
        )

    def test_digits_in_range_are_a_job_id(self):
        self.assertEqual(parse_query("1"), QueryTerms(1, None, "%1%"))
        self.assertEqual(parse_query("9999999"), QueryTerms(9999999, None, "%9999999%"))
        self.assertEqual(parse_query(" 42 ", names=False), QueryTerms(42, None, None))
        self.assertEqual(
            parse_query("123456789"),
            QueryTerms(123456789, "123456789", "%123456789%"),
        )
        maximum = str(MAX_SLURM_JOB_ID)
        self.assertEqual(
            parse_query(maximum),
            QueryTerms(MAX_SLURM_JOB_ID, maximum, f"%{maximum}%"),
        )
        self.assertEqual(
            parse_query(maximum, names=False),
            QueryTerms(MAX_SLURM_JOB_ID, maximum, None),
        )

    def test_out_of_range_digits_are_not_a_job_id(self):
        for text in ("0", str(2**63)):
            with self.subTest(text=text):
                terms = parse_query(text)
                assert terms is not None
                self.assertIsNone(terms.slurm_job_id)
                self.assertEqual(terms.name, f"%{text}%")
        self.assertEqual(parse_query("0"), QueryTerms(None, None, "%0%"))
        self.assertIsNone(parse_query("0", names=False))
        # Decimal digits are also hexadecimal characters, so a string of 8 to
        # 32 of them is an Execution ID prefix as well as an out-of-range number.
        self.assertEqual(
            parse_query(str(2**63)),
            QueryTerms(None, str(2**63), f"%{2**63}%"),
        )
        self.assertEqual(
            parse_query(str(2**63), names=False),
            QueryTerms(None, str(2**63), None),
        )

    def test_hex_prefix_length_bounds(self):
        seven = "abcdef1"
        self.assertEqual(len(seven), MIN_ID_PREFIX - 1)
        self.assertEqual(parse_query(seven), QueryTerms(None, None, f"%{seven}%"))
        self.assertIsNone(parse_query(seven, names=False))

        shortest = "A1b2C3d4"
        self.assertEqual(parse_query(shortest), QueryTerms(None, "a1b2c3d4", f"%{shortest}%"))

        longest = "0123456789abcdef0123456789abcdef"
        self.assertEqual(len(longest), 32)
        self.assertEqual(parse_query(longest), QueryTerms(None, longest, f"%{longest}%"))

        too_long = "a" * 33
        self.assertEqual(parse_query(too_long), QueryTerms(None, None, f"%{too_long}%"))
        self.assertIsNone(parse_query(too_long, names=False))

    def test_lowercases_hex_prefix_only(self):
        self.assertEqual(parse_query("DEADBEEF"), QueryTerms(None, "deadbeef", "%DEADBEEF%"))
        self.assertEqual(parse_query("DeAdBeEf", names=False), QueryTerms(None, "deadbeef", None))

    def test_eight_digit_number_is_job_id_and_id_prefix(self):
        self.assertEqual(
            parse_query("12345678"),
            QueryTerms(12345678, "12345678", "%12345678%"),
        )
        terms = parse_query("12345678", names=False)
        self.assertEqual(terms, QueryTerms(12345678, "12345678", None))
        assert terms is not None
        self.assertTrue(terms.exact)

    def test_names_false_returns_none_for_non_id_text(self):
        for text in ("abc", "abc def", "abcdef1", "a" * 33, "g1234567", "deadbeefg"):
            with self.subTest(text=text):
                self.assertIsNone(parse_query(text, names=False))
        name_only = parse_query("abc")
        self.assertEqual(name_only, QueryTerms(None, None, "%abc%"))
        assert name_only is not None
        self.assertFalse(name_only.exact)

    def test_query_length_bounds(self):
        accepted = "a" * MAX_QUERY_LENGTH
        self.assertEqual(parse_query(accepted), QueryTerms(None, None, f"%{accepted}%"))
        self.assertIsNone(parse_query(accepted, names=False))
        self.assertEqual(parse_query(f"  {accepted}  "), QueryTerms(None, None, f"%{accepted}%"))

        rejected = "b" * (MAX_QUERY_LENGTH + 1)
        error = self.assertValueError(
            f"query must be at most {MAX_QUERY_LENGTH} characters",
            parse_query,
            rejected,
        )
        self.assertNotIn(rejected, str(error))
        self.assertNotIn("bbb", str(error))

    def test_nul_character_is_rejected(self):
        for names in (True, False):
            with self.subTest(names=names):
                error = self.assertValueError(
                    "query must not contain a NUL character",
                    parse_query,
                    "secret-canary\x00tail",
                    names=names,
                )
                self.assertNotIn("secret-canary", str(error))
                self.assertNotIn("tail", str(error))
        self.assertValueError("query must not contain a NUL character", parse_query, "  \x00  ")

    def test_exact_property(self):
        self.assertTrue(QueryTerms(1, None, "%1%").exact)
        self.assertTrue(QueryTerms(None, "deadbeef", "%deadbeef%").exact)
        self.assertTrue(QueryTerms(1, None, None).exact)
        self.assertFalse(QueryTerms(None, None, "%abc%").exact)


class SearchTests(_Case):
    def test_build_with_no_filters_is_false(self):
        search = Search.build()
        self.assertEqual(search, Search())
        self.assertEqual(search, Search(None, None, None, None, None))
        self.assertFalse(search)
        self.assertFalse(bool(search))
        self.assertFalse(search.ranked)
        self.assertEqual(search.job_ids, ())

    def test_empty_values_mean_no_filter(self):
        search = Search.build(
            query="",
            slurm_job_id=None,
            name="",
            partition="",
            owner_user_id=None,
            gpu_type="",
            environment_digest="",
        )
        self.assertEqual(search, Search())
        self.assertFalse(search)

        blank = Search.build(
            query=" \t ",
            name=" \n ",
            partition="",
            owner_user_id="",
            gpu_type="",
            environment_digest="",
        )
        self.assertEqual(blank, Search())
        self.assertFalse(blank)

    def test_build_applies_every_filter(self):
        search = Search.build(
            query="  ABCDEF12 ",
            slurm_job_id=42,
            name="  train  ",
            partition="gpu-a_1.2",
            owner_user_id=str(SUBMITTER),
            gpu_type="h200",
            environment_digest=ENVIRONMENT,
        )
        self.assertEqual(
            search,
            Search(
                query=QueryTerms(None, "abcdef12", "%ABCDEF12%"),
                slurm_job_id=42,
                name="%train%",
                partition="gpu-a_1.2",
                owner_user_id=SUBMITTER,
                gpu_type="h200",
                environment_digest=ENVIRONMENT,
            ),
        )
        self.assertTrue(search)
        self.assertTrue(search.ranked)
        self.assertEqual(search.job_ids, (42,))

    def test_name_is_escaped_as_a_like_pattern(self):
        search = Search.build(name="100%_x\\")
        self.assertEqual(search.name, "%100\\%\\_x\\\\%")

    def test_job_id_range(self):
        for maximum in (1, MAX_SLURM_JOB_ID):
            with self.subTest(maximum=maximum):
                self.assertEqual(Search.build(slurm_job_id=maximum).job_ids, (maximum,))

        for bad in (0, -987654321, 2**63 + 987654321):
            with self.subTest(bad=bad):
                error = self.assertValueError(
                    f"job ID must be between 1 and {MAX_SLURM_JOB_ID}",
                    Search.build,
                    slurm_job_id=bad,
                )
                if bad != 0:
                    self.assertNotIn(str(bad), str(error))

    def test_name_length_bounds(self):
        accepted = "n" * MAX_QUERY_LENGTH
        self.assertEqual(Search.build(name=accepted).name, f"%{accepted}%")
        self.assertEqual(Search.build(name=f"  {accepted}  ").name, f"%{accepted}%")

        rejected = "x" * (MAX_QUERY_LENGTH + 1)
        error = self.assertValueError(
            f"name must be at most {MAX_QUERY_LENGTH} characters",
            Search.build,
            name=rejected,
        )
        self.assertNotIn(rejected, str(error))
        self.assertNotIn("xxx", str(error))

    def test_partition_characters(self):
        for valid in ("gpu", "gpu-a_1.2", "A_Z.9-z", "p" * 64):
            with self.subTest(valid=valid):
                self.assertEqual(Search.build(partition=valid).partition, valid)

        for bad in ("gpu/1", "gpu 1", "gpu\n1", "x" * 65, "partition-canary!"):
            with self.subTest(bad=bad):
                error = self.assertValueError(
                    "partition must be a Slurm partition name",
                    Search.build,
                    partition=bad,
                )
                self.assertNotIn(bad, str(error))

    def test_submitter_must_be_a_uuid(self):
        self.assertEqual(Search.build(owner_user_id=SUBMITTER).owner_user_id, SUBMITTER)
        self.assertEqual(Search.build(owner_user_id=str(SUBMITTER)).owner_user_id, SUBMITTER)
        self.assertEqual(
            Search.build(owner_user_id=str(SUBMITTER).upper()).owner_user_id, SUBMITTER
        )
        self.assertIsNone(Search.build(owner_user_id="").owner_user_id)

        for bad in ("not-a-user-id", "1234", "canary-submitter"):
            with self.subTest(bad=bad):
                error = self.assertValueError(
                    "submitter must be a user ID",
                    Search.build,
                    owner_user_id=bad,
                )
                self.assertNotIn(bad, str(error))

    def test_gpu_type_is_a_recorded_logical_type_name(self):
        for valid in ("h200", "a100", "gpu-1_a.2", "0", "a" * 32):
            with self.subTest(valid=valid):
                self.assertEqual(Search.build(gpu_type=valid).gpu_type, valid)
                self.assertEqual(gpu_type_filter(valid), valid)
        self.assertIsNone(Search.build(gpu_type="").gpu_type)
        self.assertIsNone(gpu_type_filter(""))
        for bad in (
            "H200",
            " h200",
            "h200 ",
            "h200/1",
            "h200 1",
            "h200\n",
            "a" * 33,
            "gpu-type-canary!",
            "h200' OR '1'='1",
            "h200'; DROP TABLE executions; --",
            "h200\x00x",
        ):
            with self.subTest(bad=bad):
                error = self.assertValueError(
                    "gpu_type must be a lowercase GPU type name of at most 32 characters",
                    Search.build,
                    gpu_type=bad,
                )
                self.assertNotIn(bad, str(error))
                self.assertNotIn("canary", str(error))
                self.assertValueError(
                    "gpu_type must be a lowercase GPU type name of at most 32 characters",
                    gpu_type_filter,
                    bad,
                )

    def test_environment_digest_is_exact_and_canonical(self):
        self.assertEqual(
            Search.build(environment_digest=ENVIRONMENT).environment_digest, ENVIRONMENT
        )
        self.assertIsNone(Search.build(environment_digest="").environment_digest)
        self.assertIsNone(environment_digest_filter(""))
        for bad in (
            "sha256:" + "AB" * 32,
            "SHA256:" + "ab" * 32,
            "sha256:" + "ab" * 31,
            "sha256:" + "ab" * 32 + "0",
            "sha256:" + "0" * 64 + "' OR '1'='1",
            "' OR '1'='1",
            "sha256:" + "z" * 64,
            "sha256:" + "ab" * 32 + "\x00",
        ):
            with self.subTest(bad=bad):
                error = self.assertValueError(
                    "environment_digest must be sha256: followed by 64 lowercase hexadecimal characters",
                    Search.build,
                    environment_digest=bad,
                )
                self.assertNotIn(bad, str(error))
                self.assertNotIn("1'='1", str(error))
                self.assertValueError(
                    "environment_digest must be sha256: followed by 64 lowercase hexadecimal characters",
                    environment_digest_filter,
                    bad,
                )

    def test_nul_in_query_or_name_is_rejected(self):
        query_error = self.assertValueError(
            "query must not contain a NUL character",
            Search.build,
            query="secret-query\x00tail",
        )
        self.assertNotIn("secret-query", str(query_error))
        self.assertNotIn("tail", str(query_error))

        name_error = self.assertValueError(
            "name must not contain a NUL character",
            Search.build,
            name="secret-name\x00tail",
        )
        self.assertNotIn("secret-name", str(name_error))
        self.assertNotIn("tail", str(name_error))

        self.assertValueError("name must not contain a NUL character", Search.build, name="\x00")

    def test_ranked(self):
        self.assertFalse(Search.build(query="abc").ranked)
        self.assertFalse(Search.build(query="abc", name="anything").ranked)
        self.assertTrue(Search.build(query="12345678").ranked)
        self.assertTrue(Search.build(query="deadbeef").ranked)
        self.assertTrue(Search.build(query="1").ranked)
        self.assertFalse(Search.build(name="abc").ranked)
        self.assertFalse(Search(query=QueryTerms(None, None, "%abc%")).ranked)
        self.assertFalse(Search(query=QueryTerms(1, None, None)).ranked)
        self.assertFalse(Search(query=QueryTerms(None, "deadbeef", None)).ranked)
        self.assertTrue(Search(query=QueryTerms(1, None, "%1%")).ranked)

    def test_job_ids_are_deduplicated_and_sorted(self):
        self.assertEqual(Search.build().job_ids, ())
        self.assertEqual(Search.build(slurm_job_id=12).job_ids, (12,))
        self.assertEqual(Search.build(query="12").job_ids, (12,))
        self.assertEqual(Search.build(query="12", slurm_job_id=99).job_ids, (12, 99))
        self.assertEqual(Search.build(query="12", slurm_job_id=12).job_ids, (12,))
        self.assertEqual(Search(query=QueryTerms(5, None, None), slurm_job_id=3).job_ids, (3, 5))

    def test_filters_make_search_truthy(self):
        searches = (
            Search.build(query="abc"),
            Search.build(slurm_job_id=1),
            Search.build(name="a"),
            Search.build(partition="gpu"),
            Search.build(owner_user_id=str(SUBMITTER)),
            Search.build(gpu_type="h200"),
            Search.build(environment_digest=ENVIRONMENT),
        )
        for search in searches:
            with self.subTest(search=search):
                self.assertTrue(search)
                self.assertNotEqual(search, Search())


class _Filters(TypedDict):
    """Arguments of `filters_digest`."""

    states: Collection[str]
    created_after: datetime | None
    created_before: datetime | None
    search: Search | None
    owner: UUID | str | None


class FiltersDigestTests(unittest.TestCase):
    def _base(self) -> _Filters:
        return {
            "states": ["queued", "running"],
            "created_after": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
            "created_before": datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC),
            "search": Search(
                query=QueryTerms(12345678, "12345678", "%12345678%"),
                slurm_job_id=99,
                name="%train%",
                partition="gpu",
                owner_user_id=SUBMITTER,
            ),
            "owner": OWNER,
        }

    def test_exact_digests_are_stable(self):
        self.assertEqual(filters_digest(), "98895f103297270b")
        self.assertEqual(filters_digest(**self._base()), "21e68683810199ee")

    def test_states_order_does_not_matter(self):
        base = self._base()
        digest = filters_digest(**base)
        reordered: _Filters = {**base, "states": ["running", "queued"]}
        self.assertEqual(digest, filters_digest(**reordered))
        repeated: _Filters = {**base, "states": ["running", "queued", "running"]}
        self.assertEqual(digest, filters_digest(**repeated))

    def test_duplicate_states_count_once(self):
        self.assertEqual(filters_digest(states=["a", "a"]), filters_digest(states=["a"]))
        self.assertEqual(
            filters_digest(states=["a", "b", "a"]),
            filters_digest(states=["b", "a"]),
        )
        self.assertNotEqual(filters_digest(states=["a"]), filters_digest(states=["a", "b"]))

    def test_none_search_matches_empty_search(self):
        self.assertEqual(filters_digest(), filters_digest(search=None, owner=None))
        self.assertEqual(filters_digest(), filters_digest(search=Search()))
        self.assertEqual(filters_digest(owner=SUBMITTER), filters_digest(owner=str(SUBMITTER)))

    def test_digest_is_sixteen_lowercase_hex_characters(self):
        digest = filters_digest(**self._base())
        self.assertEqual(len(digest), 16)
        self.assertRegex(digest, r"\A[0-9a-f]{16}\Z")

    def test_any_single_filter_change_changes_digest(self):
        base = self._base()
        base_search = base["search"]
        assert base_search is not None
        assert base_search.query is not None
        base_query = base_search.query
        base_after, base_before = base["created_after"], base["created_before"]
        assert base_after is not None and base_before is not None
        base_digest = filters_digest(**base)
        mutations: dict[str, _Filters] = {
            "states": {**base, "states": ["queued"]},
            "states other": {**base, "states": ["queued", "failed"]},
            "created_after": {
                **base,
                "created_after": base_after + timedelta(seconds=1),
            },
            "created_after none": {**base, "created_after": None},
            "created_before": {
                **base,
                "created_before": base_before + timedelta(seconds=1),
            },
            "created_before none": {**base, "created_before": None},
            "query none": {**base, "search": replace(base_search, query=None)},
            "query job": {
                **base,
                "search": replace(
                    base_search,
                    query=replace(base_query, slurm_job_id=12345679),
                ),
            },
            "query prefix": {
                **base,
                "search": replace(base_search, query=replace(base_query, id_prefix="12345679")),
            },
            "query name": {
                **base,
                "search": replace(base_search, query=replace(base_query, name="%12345679%")),
            },
            "job": {**base, "search": replace(base_search, slurm_job_id=100)},
            "name": {**base, "search": replace(base_search, name="%eval%")},
            "partition": {**base, "search": replace(base_search, partition="cpu")},
            "submitter": {**base, "search": replace(base_search, owner_user_id=OWNER)},
            "owner": {**base, "owner": SUBMITTER},
        }
        self.assertEqual(len(mutations), 15)
        for name, args in mutations.items():
            with self.subTest(filter=name):
                self.assertNotEqual(base_digest, filters_digest(**args))
        # The #609 filters join the digest only when set.
        self.assertEqual(filters_digest(), "98895f103297270b")
        typed = filters_digest(
            states=base["states"],
            created_after=base["created_after"],
            created_before=base["created_before"],
            search=replace(base_search, gpu_type="h200", environment_digest=ENVIRONMENT),
            owner=OWNER,
        )
        self.assertNotEqual(typed, base_digest)
        for change in (
            replace(base_search, gpu_type="a100", environment_digest=ENVIRONMENT),
            replace(base_search, gpu_type="h200", environment_digest="sha256:" + "cd" * 32),
            replace(base_search, gpu_type="h200", environment_digest=None),
            replace(base_search, gpu_type=None, environment_digest=ENVIRONMENT),
        ):
            with self.subTest(change=change):
                self.assertNotEqual(
                    typed,
                    filters_digest(
                        states=base["states"],
                        created_after=base["created_after"],
                        created_before=base["created_before"],
                        search=change,
                        owner=OWNER,
                    ),
                )
        self.assertNotEqual(
            filters_digest(search=Search(gpu_type="h200")),
            filters_digest(search=Search(environment_digest=ENVIRONMENT)),
        )


class PageTokenTests(_Case):
    def test_round_trip_and_exact_token(self):
        tokens = {
            0: (
                "MiAwIDIwMjYtMDMtMDRUMDU6MDY6MDcuODkwMTIzKzAwOjAwIDAxMjM0NTY3ODlhYmNkZWYw"
                "MTIzNDU2Nzg5YWJjZGVmIDAxMjM0NTY3ODlhYmNkZWY="
            ),
            1: (
                "MiAxIDIwMjYtMDMtMDRUMDU6MDY6MDcuODkwMTIzKzAwOjAwIDAxMjM0NTY3ODlhYmNkZWYw"
                "MTIzNDU2Nzg5YWJjZGVmIDAxMjM0NTY3ODlhYmNkZWY="
            ),
        }
        for rank, expected in tokens.items():
            with self.subTest(rank=rank):
                position = Position(rank, CREATED, EXECUTION_ID)
                token = page_token(position, DIGEST)
                self.assertEqual(token, expected)
                self.assertEqual(page_position(token, DIGEST, legacy=False), position)
                self.assertEqual(page_position(token, DIGEST, legacy=True), position)

    def test_round_trip_preserves_timezone_offset(self):
        offset = timezone(timedelta(hours=8))
        created = datetime(2026, 3, 4, 13, 6, 7, 890123, tzinfo=offset)
        position = Position(1, created, EXECUTION_ID)
        decoded = page_position(page_token(position, DIGEST), DIGEST, legacy=False)
        self.assertEqual(decoded, position)
        self.assertEqual(decoded.created_at.utcoffset(), timedelta(hours=8))

    def test_other_digest_raises_filters_error(self):
        for rank in (0, 1):
            for legacy in (False, True):
                with self.subTest(rank=rank, legacy=legacy):
                    token = page_token(Position(rank, CREATED, EXECUTION_ID), DIGEST)
                    with self.assertRaises(PageTokenFiltersError) as raised:
                        page_position(token, "fedcba9876543210", legacy=legacy)
                    self.assertIsInstance(raised.exception, ValueError)
                    self.assertEqual(
                        str(raised.exception),
                        "page_token was returned for other filters",
                    )

    def test_non_base64_is_rejected(self):
        non_utf8 = base64.urlsafe_b64encode(b"\xff\xfe").decode()
        for token in ("not base64", "!!!", "%%%%", "a", non_utf8):
            for legacy in (False, True):
                with self.subTest(token=token, legacy=legacy):
                    self.assertValueError(
                        "not a ListExecutions page token",
                        page_position,
                        token,
                        DIGEST,
                        legacy=legacy,
                    )

    def test_wrong_field_count_or_version_is_rejected(self):
        created = CREATED.isoformat()
        texts = (
            "",
            "2",
            f"{created} {EXECUTION_ID} extra",
            f"2 0 {created} {EXECUTION_ID}",
            f"2 0 {created} {EXECUTION_ID} {DIGEST} extra",
            f"1 0 {created} {EXECUTION_ID} {DIGEST}",
            f"3 0 {created} {EXECUTION_ID} {DIGEST}",
        )
        for text in texts:
            with self.subTest(text=text):
                self.assertValueError(
                    "not a ListExecutions page token",
                    page_position,
                    _encode(text),
                    DIGEST,
                    legacy=False,
                )

    def test_bad_rank_is_rejected(self):
        for rank in ("2", "-1", "x"):
            with self.subTest(rank=rank):
                token = _token(rank, CREATED.isoformat(), EXECUTION_ID, DIGEST)
                error = self.assertValueError(
                    "not a ListExecutions page token",
                    page_position,
                    token,
                    DIGEST,
                    legacy=False,
                )
                self.assertNotIsInstance(error, PageTokenFiltersError)

    def test_naive_or_invalid_datetime_is_rejected(self):
        naive = datetime(2026, 3, 4, 5, 6, 7).isoformat()
        for created in (naive, "not-a-date", ""):
            with self.subTest(created=created):
                token = _token("0", created, EXECUTION_ID, DIGEST)
                self.assertValueError(
                    "not a ListExecutions page token",
                    page_position,
                    token,
                    DIGEST,
                    legacy=False,
                )

    def test_bad_execution_id_is_rejected(self):
        for execution_id in (
            EXECUTION_ID.upper(),
            EXECUTION_ID[:-1],
            EXECUTION_ID + "0",
            "g" * 32,
            "",
        ):
            with self.subTest(execution_id=execution_id):
                token = _token("0", CREATED.isoformat(), execution_id, DIGEST)
                self.assertValueError(
                    "not a ListExecutions page token",
                    page_position,
                    token,
                    DIGEST,
                    legacy=False,
                )

    def test_legacy_two_field_token(self):
        token = _encode(f"{CREATED.isoformat()} {EXECUTION_ID}")
        position = page_position(token, DIGEST, legacy=True)
        self.assertEqual(position, Position(0, CREATED, EXECUTION_ID))
        self.assertEqual(position.rank, 0)
        self.assertEqual(position.created_at.utcoffset(), timedelta(0))

        error = self.assertValueError(
            "not a ListExecutions page token",
            page_position,
            token,
            DIGEST,
            legacy=False,
        )
        self.assertNotIsInstance(error, PageTokenFiltersError)

    def test_legacy_two_field_token_preserves_offset(self):
        offset = timezone(timedelta(hours=-5))
        created = datetime(2026, 3, 4, 5, 6, 7, tzinfo=offset)
        token = _encode(f"{created.isoformat()} {EXECUTION_ID}")
        position = page_position(token, DIGEST, legacy=True)
        self.assertEqual(position, Position(0, created, EXECUTION_ID))
        self.assertEqual(position.created_at.utcoffset(), timedelta(hours=-5))

    def test_legacy_two_field_token_validates_fields(self):
        invalid = (
            (datetime(2026, 3, 4, 5, 6, 7).isoformat(), EXECUTION_ID),
            (CREATED.isoformat(), EXECUTION_ID.upper()),
            (CREATED.isoformat(), EXECUTION_ID[:-1]),
            ("not-a-date", EXECUTION_ID),
        )
        for created, execution_id in invalid:
            with self.subTest(created=created, execution_id=execution_id):
                token = _encode(f"{created} {execution_id}")
                self.assertValueError(
                    "not a ListExecutions page token",
                    page_position,
                    token,
                    DIGEST,
                    legacy=True,
                )


if __name__ == "__main__":
    unittest.main()
