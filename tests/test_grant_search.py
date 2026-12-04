from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase

from service.application import Application
from service.domain import workflow
from tests._grant import BASE, D1, D2, D3, PROFILE, GrantCase


def edition(name, day, **overrides):
    return BASE | {"grant": name, "title": f"Program {name}",
                   "deadline": f"2026-12-0{day}T08:00:00Z"} | overrides


class SearchTests(GrantCase):
    def setUp(self):
        super().setUp()
        self.call("save_subscription", **PROFILE)

    def publish(self, name, day, **overrides):
        self.call("publish_grant", **edition(name, day, **overrides))

    def search(self, identifier="s-one", limit=2, as_of=D1, subscriber="workshop-coop"):
        return self.call("search_grants", subscriber=subscriber, search=identifier,
                         limit=limit, as_of=as_of)

    def page(self, number, identifier="s-one", as_of=D1):
        return self.call("search_page", search=identifier, page=number, as_of=as_of)

    def test_first_query_snapshot_excludes_later_eligible_grants(self):
        self.publish("alpha", 3)
        self.publish("bravo", 4)
        self.publish("carol", 5)
        first = self.search(limit=2)
        self.assertEqual([item["grant"] for item in first["items"]], ["alpha", "bravo"])
        self.assertEqual((first["next_page"], first["candidates"], first["replayed"]), (2, 3, False))
        self.publish("delta", 6, effective=D2)  # only effective after the snapshot
        second = self.page(2, as_of=D2)
        self.assertEqual([item["grant"] for item in second["items"]], ["carol"])
        self.assertIsNone(second["next_page"])
        fresh = self.search("s-two", limit=5, as_of=D2)
        self.assertEqual([item["grant"] for item in fresh["items"]],
                         ["alpha", "bravo", "carol", "delta"])

    def test_grants_ineligible_at_snapshot_wait_for_next_search(self):
        self.publish("alpha", 3)
        self.publish("bravo", 4, region="south-district")
        first = self.search(limit=5)
        self.assertEqual([item["grant"] for item in first["items"]], ["alpha"])
        self.assertIsNone(first["next_page"])
        self.call("publish_grant", **edition("bravo", 4, version=2, effective=D2))
        retry = self.search(limit=5, as_of=D2)
        self.assertEqual([item["grant"] for item in retry["items"]], ["alpha"])
        fresh = self.search("s-two", limit=5, as_of=D2)
        self.assertEqual([item["grant"] for item in fresh["items"]], ["alpha", "bravo"])

    def test_continuation_skips_withdrawn_and_refills_in_rank_order(self):
        for name, day in (("alpha", 3), ("bravo", 4), ("carol", 5), ("delta", 6), ("ember", 7)):
            self.publish(name, day)
        self.search(limit=2)
        self.call("withdraw_grant", **{"grant": "carol", "version": 2, "publisher": "civic-fund",
                                       "effective": D2, "reason": "Round cancelled."})
        second = self.page(2, as_of=D2)
        self.assertEqual([item["grant"] for item in second["items"]], ["delta", "ember"])
        self.assertIsNone(second["next_page"])

    def test_continuation_skips_expired_grants(self):
        self.publish("alpha", 3)
        self.publish("bravo", 4)
        self.publish("carol", 5)
        self.search(limit=1)
        later = "2026-12-04T08:00:00Z"  # bravo reaches its deadline exactly
        self.assertEqual([item["grant"] for item in self.page(2, as_of=later)["items"]], ["carol"])

    def test_continuation_uses_latest_subscription_conditions(self):
        self.publish("alpha", 3)
        self.publish("bravo", 4)
        self.publish("carol", 5, topics=["accessibility"])
        self.search(limit=1)
        self.call("save_subscription", **(PROFILE | {"version": 2, "topics": ["accessibility"],
                                                     "priority_topics": []}))
        second = self.page(2, as_of=D2)
        self.assertEqual([item["grant"] for item in second["items"]], ["carol"])
        self.assertEqual(second["profile_version"], 2)

    def test_skipped_positions_are_not_revisited(self):
        for name, day in (("alpha", 3), ("bravo", 4), ("carol", 5), ("delta", 6)):
            self.publish(name, day)
        self.search(limit=1)
        self.call("publish_grant", **edition("bravo", 4, version=2, effective=D2,
                                             region="south-district"))
        self.assertEqual([item["grant"] for item in self.page(2, as_of=D2)["items"]], ["carol"])
        self.call("publish_grant", **edition("bravo", 4, version=3, effective=D3))
        third = self.page(3, as_of=D3)
        self.assertEqual([item["grant"] for item in third["items"]], ["delta"])
        self.assertIsNone(third["next_page"])

    def test_retry_shows_current_versions_without_moving_position(self):
        self.publish("alpha", 3)
        self.publish("bravo", 4)
        self.publish("carol", 5)
        self.search(limit=2)
        self.call("publish_grant", **edition("bravo", 4, version=2, effective=D2,
                                             title="Bravo renewed", deadline="2026-12-10T08:00:00Z"))
        self.call("withdraw_grant", **{"grant": "alpha", "version": 2, "publisher": "civic-fund",
                                       "effective": D2, "reason": "Round cancelled."})
        for retry in (self.search(limit=2, as_of=D2), self.page(1, as_of=D2)):
            self.assertTrue(retry["replayed"])
            self.assertEqual([item["grant"] for item in retry["items"]], ["bravo"])
            self.assertEqual(retry["items"][0]["version"], 2)
            self.assertEqual(retry["items"][0]["opportunity"]["title"], "Bravo renewed")
            self.assertEqual(retry["next_page"], 2)
        second = self.page(2, as_of=D2)
        self.assertEqual([item["grant"] for item in second["items"]], ["carol"])

    def test_pages_must_be_fetched_in_order(self):
        self.publish("alpha", 3)
        self.publish("bravo", 4)
        self.publish("carol", 5)
        self.search(limit=1)
        with self.assertRaisesRegex(ValueError, "in order"):
            self.page(3)
        self.assertEqual([item["grant"] for item in self.page(2)["items"]], ["bravo"])

    def test_unknown_search_and_identifier_conflicts(self):
        self.publish("alpha", 3)
        with self.assertRaisesRegex(ValueError, "Unknown search"):
            self.page(1, identifier="s-missing")
        self.search(limit=1)
        with self.assertRaisesRegex(ValueError, "different subscriber"):
            self.search(limit=1, subscriber="other-coop")
        with self.assertRaisesRegex(ValueError, "different page size"):
            self.search(limit=5)
        self.assertTrue(self.search(limit=1)["replayed"])

    def test_search_requires_a_subscription(self):
        with self.assertRaisesRegex(ValueError, "Unknown subscription"):
            self.call("search_grants", subscriber="missing-coop", search="s-x", as_of=D1)

    def test_search_without_candidates_has_no_pages(self):
        first = self.search(limit=2)
        self.assertEqual(first["items"], [])
        self.assertEqual((first["candidates"], first["next_page"]), (0, None))


class SearchConcurrencyTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = Application(Path(temporary.name) / "search.sqlite3",
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.app.dispatch("save_subscription", PROFILE)
        for name, day in (("alpha", 3), ("bravo", 4), ("carol", 5), ("delta", 6)):
            self.app.dispatch("publish_grant", edition(name, day))
        self.app.dispatch("search_grants", {"subscriber": "workshop-coop", "search": "s-one",
                                            "limit": 2, "as_of": D1})

    def test_concurrent_continuation_shares_first_committed_range(self):
        gate = Barrier(4)

        def fetch(_):
            gate.wait(timeout=10)
            return self.app.dispatch("search_page", {"search": "s-one", "page": 2, "as_of": D1})[0]

        with ThreadPoolExecutor(max_workers=4) as pool:
            pages = list(pool.map(fetch, range(4)))
        self.assertEqual([tuple(item["grant"] for item in page["items"]) for page in pages],
                         [("carol", "delta")] * 4)
        self.assertEqual(sum(not page["replayed"] for page in pages), 1)
