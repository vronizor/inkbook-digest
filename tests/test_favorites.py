import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from digest import epub, favorites, opds, store
from digest.dashboard import router

TZ = "Europe/Paris"


class FakeReader:
    def __init__(self, docs: dict[str, dict]):
        self.docs = docs
        self.down = False
        self.writes: list[tuple[str, list[str]]] = []
        self.on_write = lambda: None

    def close(self):
        pass

    def get_document(self, doc_id, *, with_html=True):
        if self.down:
            raise httpx.ConnectError("down")
        return self.docs.get(doc_id)

    def set_tags(self, doc_id, tags):
        self.writes.append((doc_id, tags))
        self.docs[doc_id]["tags"] = {t: {} for t in tags}
        self.on_write()

    def list_tagged_documents(self, tag):
        if self.down:
            raise httpx.ConnectError("down")
        return [d for d in self.docs.values() if tag in d["tags"]]


def _doc(doc_id: str, tags: tuple[str, ...] = (), **kw) -> dict:
    return {
        "id": doc_id, "title": f"Title {doc_id}", "author": "Ann Author", "site_name": "Example",
        "source_url": f"https://example.com/{doc_id}", "tags": {t: {} for t in tags}, **kw,
    }


class FavoritesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = SimpleNamespace(
            data_dir=Path(tmp.name), tz=TZ, reader_token="x", reader_tag_favorite="favorite", base_url="",
            extra_catalogs=(),
        )
        self.conn = store.connect(self.cfg.data_dir)
        self.addCleanup(self.conn.close)
        self.reader = FakeReader({})
        for target in (mock.patch.object(favorites, "Reader", return_value=self.reader),
                       mock.patch.object(favorites, "_LIST_LAG", favorites.timedelta(0))):
            target.start()
            self.addCleanup(target.stop)

    def printed(self, doc_id: str, sent_at: str, **doc) -> None:
        self.reader.docs[doc_id] = _doc(doc_id, ("toepub", "sent-to-inkbook"), **doc)
        digest = store.record_digest(self.conn, 1, "sent")
        self.conn.execute("UPDATE digests SET sent_at = ? WHERE id = ?", (sent_at, digest))
        store.record_sent_article(self.conn, digest, doc_id, f"Title {doc_id}", f"https://example.com/{doc_id}", 100)
        self.conn.execute("UPDATE sent_articles SET sent_at = ? WHERE reader_document_id = ?", (sent_at, doc_id))

    def best(self, year: int = 2026) -> list[str]:
        return [f["id"] for f in favorites.best_of(self.conn, TZ, year)]


class SyncTest(FavoritesTest):
    def test_star_and_unstar_keep_other_tags(self):
        self.printed("a", "2026-11-21T06:30:00+00:00")
        favorites.set_star(self.conn, "a", True)
        favorites.push_pending(self.cfg)
        self.assertEqual(self.reader.writes, [("a", ["toepub", "sent-to-inkbook", "favorite"])])
        favorites.set_star(self.conn, "a", False)
        favorites.push_pending(self.cfg)
        self.assertEqual(self.reader.writes[-1], ("a", ["toepub", "sent-to-inkbook"]))
        self.assertEqual(favorites._pending(self.conn), [])

    def test_unknown_article_is_refused(self):
        self.assertIsNone(favorites.set_star(self.conn, "nope", True))

    def test_reader_down_keeps_star_and_retries(self):
        self.printed("a", "2026-11-21T06:30:00+00:00")
        favorites.set_star(self.conn, "a", True)
        self.reader.down = True
        self.assertIsNotNone(favorites.sync(self.cfg))
        self.assertEqual(self.best(), ["a"])
        self.reader.down = False
        self.assertIsNone(favorites.sync(self.cfg))
        self.assertIn("favorite", self.reader.docs["a"]["tags"])

    def test_unstar_during_push_is_not_lost(self):
        self.printed("a", "2026-11-21T06:30:00+00:00")
        favorites.set_star(self.conn, "a", True)
        self.reader.on_write = lambda: (
            setattr(self.reader, "on_write", lambda: None), favorites.set_star(self.conn, "a", False))
        favorites.push_pending(self.cfg)
        self.assertNotIn("favorite", self.reader.docs["a"]["tags"])
        self.assertEqual(self.best(), [])

    def test_pull_adds_and_removes_reader_stars(self):
        self.reader.docs["r"] = _doc("r", ("favorite",))
        favorites.sync(self.cfg)
        year = datetime.now(timezone.utc).year
        self.assertEqual(self.best(year), ["r"])
        self.reader.docs["r"]["tags"] = {}
        favorites.sync(self.cfg)
        self.assertEqual(self.best(year), [])

    def test_article_deleted_in_reader_stays(self):
        self.printed("a", "2026-11-21T06:30:00+00:00")
        favorites.set_star(self.conn, "a", True)
        favorites.push_pending(self.cfg)
        del self.reader.docs["a"]
        favorites.sync(self.cfg)
        self.assertEqual(self.best(), ["a"])

    def test_edits_survive_syncs(self):
        self.printed("a", "2026-11-21T06:30:00+00:00", title="Title a | Example")
        favorites.set_star(self.conn, "a", True)
        favorites.sync(self.cfg)
        favorites.update_field(self.conn, "a", "title", "Better title")
        favorites.update_field(self.conn, "a", "author", "")
        favorites.sync(self.cfg)
        f = favorites.best_of(self.conn, TZ, 2026)[0]
        self.assertEqual((f["title"], f["author"], f["source"]), ("Better title", "", "Example"))


class BestOfTest(FavoritesTest):
    def test_oldest_first_then_manual_order_then_new_stars_last(self):
        for i, d in (("b", "2026-06-01"), ("a", "2026-05-01"), ("c", "2026-12-26"), ("d", "2026-04-28")):
            self.printed(i, f"{d}T06:30:00+00:00")
        for i in "cab":
            favorites.set_star(self.conn, i, True)
        self.assertEqual(self.best(), ["a", "b", "c"])
        favorites.set_order(self.conn, TZ, 2026, ["c", "a", "b"])
        favorites.set_star(self.conn, "d", True)
        self.assertEqual(self.best(), ["c", "a", "b", "d"])
        favorites.set_order(self.conn, TZ, 2026, [])
        self.assertEqual(self.best(), ["d", "a", "b", "c"])

    def test_year_is_when_it_was_read_in_local_time(self):
        self.printed("a", "2026-12-31T23:30:00+00:00")
        favorites.set_star(self.conn, "a", True)
        self.assertEqual((self.best(2026), self.best(2027)), ([], ["a"]))

    def test_unprinted_star_can_move_year(self):
        self.reader.docs["r"] = _doc("r", ("favorite",))
        favorites.sync(self.cfg)
        self.conn.execute("UPDATE favorites SET starred_at = '2027-01-14T10:00:00+00:00'")
        self.assertEqual(favorites.best_of(self.conn, TZ, 2027)[0]["other_year"], 2026)
        self.assertTrue(favorites.update_field(self.conn, "r", "year", "2026"))
        self.assertEqual(favorites.best_of(self.conn, TZ, 2026)[0]["other_year"], 2027)

    def test_january_opens_last_year(self):
        jan, feb = datetime(2027, 1, 20), datetime(2027, 2, 1)
        self.assertEqual(favorites.default_year([2027, 2026], jan), 2026)
        self.assertEqual(favorites.default_year([2027, 2026], feb), 2027)
        self.assertEqual(favorites.default_year([2027], jan), 2027)

    def test_archive_metadata_and_links(self):
        self.printed("a", "2026-05-01T06:30:00+00:00", author="archive.is", site_name="archive.is",
                     source_url="https://archive.is/x6rfQ")
        favorites.set_star(self.conn, "a", True)
        favorites.sync(self.cfg)
        f = favorites.best_of(self.conn, TZ, 2026)[0]
        self.assertEqual((f["byline"], f["wants_original"]), ("", True))
        self.assertEqual([l["label"] for l in f["links"]], ["Archive"])
        self.assertFalse(favorites.update_field(self.conn, "a", "original_url", "javascript:alert(1)"))
        self.assertTrue(favorites.update_field(self.conn, "a", "original_url", "https://example.com/real"))
        text = favorites.email_text(2026, favorites.best_of(self.conn, TZ, 2026))
        self.assertEqual(text, "My favourite reads of 2026\n\nTitle a\nOriginal: https://example.com/real\n"
                               "Archive: https://archive.is/x6rfQ")


class RoutesTest(FavoritesTest):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.state.cfg = self.cfg
        app.include_router(router)
        app.include_router(opds.router)
        self.client = TestClient(app, base_url="http://kiosk.test")
        self.printed("a", "2026-05-01T06:30:00+00:00")

    def test_star_edit_and_email(self):
        self.assertEqual(self.client.post("/favorites/a/star", data={"on": "true"}).json(), {"starred": True})
        self.assertIn("favorite", self.reader.docs["a"]["tags"])
        self.assertEqual(self.client.post("/favorites/a", data={"field": "note", "value": "<b>Go</b>"}).status_code, 204)
        self.assertEqual(self.client.post("/favorites/a", data={"field": "url", "value": "x"}).status_code, 400)
        page = self.client.get("/best/2026/email").text
        self.assertIn("&lt;b&gt;Go&lt;/b&gt;", page)
        self.assertEqual(self.client.post("/favorites/zzz/star", data={"on": "true"}).status_code, 404)

    def test_epub_link_stars_and_undoes(self):
        for _ in range(2):
            self.assertIn("Starred", self.client.get("/star/a").text)
        self.assertEqual(self.best(), ["a"])
        self.assertIn("Star removed", self.client.post("/star/a/undo").text)
        self.assertEqual(self.best(), [])
        self.assertEqual(self.client.get("/star/zzz").status_code, 404)

    def test_star_base_url_follows_the_catalog(self):
        self.assertEqual(store.star_base_url(self.conn, ""), "")
        self.client.get("/opds/digests/", headers={"x-forwarded-proto": "https"})
        self.assertEqual(store.star_base_url(self.conn, ""), "https://kiosk.test")
        self.assertEqual(store.star_base_url(self.conn, "https://set"), "https://set")


class EpubLinkTest(unittest.TestCase):
    def test_link_only_with_a_base_url(self):
        item = {"id": "a", "title": "T"}
        self.assertIn('href="https://k/star/a"', epub._build_chapter_xhtml(item, "", "https://k"))
        self.assertNotIn("/star/", epub._build_chapter_xhtml(item, ""))


if __name__ == "__main__":
    unittest.main()
