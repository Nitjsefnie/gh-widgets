"""Issue #524: an account past 5,000 starred repositories still gets its cards.

The starred-repositories walk in `fetch` used the profile bound (50 pages of
100), so any account with more than 5,000 stars ended every run with
`PaginationLimitError` and no cards. The walk now carries its own 1,000-page
bound, the same one issues and pull requests use, while the organization and
repository walks keep the 50-page profile bound.
"""
import unittest
from pathlib import Path

from tests import _ghw_temp
from tests import test_render as base


class ManyStarred(unittest.TestCase):
    def test_an_account_with_more_than_5000_starred_repositories_gets_its_cards(self):
        api = base.FakeAPI()
        pages = iter(range(50, -1, -1))  # 51 pages of 100

        def starred(_variables):
            left = next(pages)
            return {"user": {"starredRepositories": {
                "pageInfo": api.page_info(left),
                "nodes": [{"nameWithOwner": f"someone/repo-{left}-{i}"} for i in range(100)]}}}

        api._starred = starred
        with _ghw_temp.tempdir() as td:
            base.run_main(api, Path(td) / "out", Path(td) / "cache.json")
            self.assertTrue((Path(td) / "out" / "stats.svg").exists())

    def test_a_starred_listing_that_never_ends_still_raises(self):
        # An unbounded listing must still stop at the walk's bound rather than
        # run on forever; the guard is the PaginationLimitError, not the old 50.
        api = base.FakeAPI()
        counter = [0]

        def starred(_variables):
            counter[0] += 1
            return {"user": {"starredRepositories": {
                "pageInfo": {"hasNextPage": True, "endCursor": f"cursor-{counter[0]}"},
                "nodes": []}}}

        api._starred = starred
        with _ghw_temp.tempdir() as td:
            with self.assertRaises(base.render.common.PaginationLimitError):
                base.run_main(api, Path(td) / "out", Path(td) / "cache.json")


if __name__ == "__main__":
    unittest.main()
