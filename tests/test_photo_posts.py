"""写真付きの独り言のテスト（実際の写真・セリフは使わない。Xへの通信もしない）"""

import base64
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import List, Optional
from unittest import TestCase, mock

from test_database import _db_with_templates, _make_db_manager_without_connections
from test_twitter_client import _make_live_client_with_mock_api

from nikune import scheduler as scheduler_module
from nikune.content_generator import GeneratedTweetContent
from nikune.photo_posts import PhotoPost, current_slot, load_photo_posts, pick_photo_post
from nikune.scheduler import SchedulerManager
from nikune.twitter_client import MAX_PHOTO_BYTES

TUESDAY_MORNING = datetime(2026, 12, 15, 9, 0, 5)
SATURDAY_NIGHT = datetime(2026, 12, 19, 19, 0, 5)


class SlotTests(TestCase):
    def test_only_the_configured_runs_are_photo_slots(self) -> None:
        self.assertEqual(current_slot(TUESDAY_MORNING), "朝")
        self.assertEqual(current_slot(datetime(2026, 12, 18, 9, 0)), "朝")  # 金曜
        self.assertEqual(current_slot(SATURDAY_NIGHT), "夜")
        self.assertIsNone(current_slot(datetime(2026, 12, 15, 15, 0)))  # 火曜の15:00
        self.assertIsNone(current_slot(datetime(2026, 12, 19, 9, 0)))  # 土曜の9:00


class PhotoFolderTestCase(TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def add_photo(self, name: str) -> None:
        (self.dir / name).write_bytes(b"photo-bytes")

    def post(
        self, name: str, slot: str = "夜", start: Optional[date] = None, until: Optional[date] = None
    ) -> PhotoPost:
        self.add_photo(name)
        return PhotoPost(name, f"{name}のセリフ", slot, start, until, str(self.dir))


class LoadTests(PhotoFolderTestCase):
    def _load(self, rows: List[str]) -> List[PhotoPost]:
        file = self.dir / "photo_posts.tsv"
        file.write_text("\n".join(["photo\ttext\tslot\tfrom\tuntil", *rows]) + "\n", encoding="utf-8")
        return load_photo_posts(str(file), str(self.dir))

    def test_missing_file_means_no_photo_posts(self) -> None:
        self.assertEqual(load_photo_posts(str(self.dir / "none.tsv")), [])

    def test_rows_are_read_with_optional_dates(self) -> None:
        posts = self._load(["a.jpg\tセリフA\t朝", "b.jpg\tセリフB\t夜\t2026-12-15\t2026-12-24"])

        self.assertEqual(
            [(p.photo, p.text, p.slot) for p in posts], [("a.jpg", "セリフA", "朝"), ("b.jpg", "セリフB", "夜")]
        )
        self.assertEqual((posts[1].start, posts[1].until), (date(2026, 12, 15), date(2026, 12, 24)))

    def test_invalid_rows_are_skipped(self) -> None:
        posts = self._load(
            ["../secret.jpg\tx\t朝", "a.jpg\t\t朝", "b.jpg\tx\t昼", "c.jpg\tx\t朝\t12/15\t", "d.jpg\tセリフD\t朝\t\t"]
        )

        self.assertEqual([p.photo for p in posts], ["d.jpg"])


class PickTests(PhotoFolderTestCase):
    def test_takes_the_first_unused_row_of_the_slot(self) -> None:
        posts = [self.post("wake.jpg", slot="朝"), self.post("a.jpg"), self.post("b.jpg")]

        self.assertEqual(pick_photo_post(posts, SATURDAY_NIGHT, set()), posts[1])
        self.assertEqual(pick_photo_post(posts, SATURDAY_NIGHT, {"a.jpg"}), posts[2])
        self.assertIsNone(pick_photo_post(posts, SATURDAY_NIGHT, {"a.jpg", "b.jpg"}))

    def test_dated_photo_goes_first_and_only_within_its_period(self) -> None:
        posts = [self.post("a.jpg"), self.post("xmas.jpg", start=date(2026, 12, 15), until=date(2026, 12, 24))]

        self.assertEqual(pick_photo_post(posts, SATURDAY_NIGHT, set()), posts[1])
        self.assertEqual(pick_photo_post(posts, datetime(2026, 12, 12, 19, 0), set()), posts[0])
        self.assertEqual(pick_photo_post(posts, datetime(2026, 12, 26, 19, 0), set()), posts[0])

    def test_missing_photo_file_is_skipped(self) -> None:
        missing = PhotoPost("missing.jpg", "x", "夜", directory=str(self.dir))

        self.assertEqual(pick_photo_post([missing, post := self.post("a.jpg")], SATURDAY_NIGHT, set()), post)


class HistoryTests(TestCase):
    def test_posted_photos_are_remembered(self) -> None:
        db = _make_db_manager_without_connections()
        db.record_photo_post("a.jpg", "999", SATURDAY_NIGHT)

        self.assertEqual(db.get_photo_post_times(), {"a.jpg": SATURDAY_NIGHT})

    def test_pending_follow_up_is_detected(self) -> None:
        db = _db_with_templates([])
        setup = db.add_template("お肉", "元気", "前振り", series="ネタ", series_order=1)
        db.add_template("お肉", "元気", "オチ", series="ネタ", series_order=2)

        self.assertFalse(db.has_pending_follow_up(SATURDAY_NIGHT))
        db.record_post(setup)
        self.assertTrue(db.has_pending_follow_up(SATURDAY_NIGHT))


class SelectAndPostTests(PhotoFolderTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db = mock.MagicMock()
        self.db.get_photo_post_times.return_value = {}
        self.db.has_pending_follow_up.return_value = False
        self.generator = mock.MagicMock()
        self.generator.photo_tweet_text.side_effect = lambda text: f"🐻 {text}"
        self.generator.generate_tweet_content.return_value = GeneratedTweetContent(text="文だけ", template_id=1)
        self.twitter = mock.MagicMock()
        self.twitter.upload_photo.return_value = "m1"
        self.twitter.post_tweet.return_value = "t1"
        self.scheduler = SchedulerManager(
            db_manager=self.db, content_generator=self.generator, twitter_client=self.twitter, dry_run=True
        )
        self.photo = self.post("a.jpg")

    def _select(self, now: datetime = SATURDAY_NIGHT) -> Optional[PhotoPost]:
        with mock.patch.object(scheduler_module, "load_photo_posts", return_value=[self.photo]):
            return self.scheduler.select_photo_post(now)

    def _post_now(self, photo: Optional[PhotoPost], tone: Optional[str] = None) -> bool:
        with mock.patch.object(self.scheduler, "select_photo_post", return_value=photo):
            return self.scheduler.post_now(tone=tone)

    def test_selected_only_in_a_slot(self) -> None:
        self.assertEqual(self._select(), self.photo)
        self.assertIsNone(self._select(datetime(2026, 12, 19, 15, 0)))

    def test_only_one_photo_post_a_day(self) -> None:
        self.db.get_photo_post_times.return_value = {"other.jpg": datetime(2026, 12, 19, 18, 0)}

        self.assertIsNone(self._select())

    def test_follow_up_line_comes_first_unless_the_photo_has_a_deadline(self) -> None:
        self.db.has_pending_follow_up.return_value = True

        self.assertIsNone(self._select())
        self.photo = self.photo._replace(until=date(2026, 12, 24))
        self.assertEqual(self._select(), self.photo)

    def test_selection_error_falls_back_to_a_text_post(self) -> None:
        self.db.get_photo_post_times.side_effect = RuntimeError("db")

        self.assertIsNone(self._select())

    def test_photo_is_posted_and_recorded(self) -> None:
        self.assertTrue(self._post_now(self.photo))

        self.twitter.post_tweet.assert_called_once_with("🐻 a.jpgのセリフ", media_ids=["m1"])
        self.db.record_photo_post.assert_called_once_with("a.jpg", "t1")
        self.generator.record_tweet_usage.assert_not_called()

    def test_upload_failure_posts_a_text_tweet_and_keeps_the_photo(self) -> None:
        self.twitter.upload_photo.return_value = None

        self.assertTrue(self._post_now(self.photo))

        self.twitter.post_tweet.assert_called_once_with("文だけ")
        self.db.record_photo_post.assert_not_called()

    def test_post_failure_does_not_try_again_or_record(self) -> None:
        # 投稿の応答が途切れただけで、実は投稿できていることがある。続けて文だけの投稿はしない
        self.twitter.post_tweet.return_value = None

        self.assertFalse(self._post_now(self.photo))

        self.twitter.post_tweet.assert_called_once()
        self.db.record_photo_post.assert_not_called()

    def test_explicit_tone_never_uses_a_photo(self) -> None:
        self.assertTrue(self._post_now(self.photo, tone="朝活"))

        self.twitter.upload_photo.assert_not_called()


class UploadTests(PhotoFolderTestCase):
    def test_photo_is_sent_to_the_v2_endpoint(self) -> None:
        client, api = _make_live_client_with_mock_api()
        api.request.return_value.json.return_value = {"data": {"id": "123"}}
        self.add_photo("a.jpg")

        self.assertEqual(client.upload_photo(self.dir / "a.jpg"), "123")

        self.assertEqual(api.request.call_args.args, ("POST", "/2/media/upload"))
        sent = api.request.call_args.kwargs
        self.assertTrue(sent["user_auth"])
        self.assertEqual(sent["json"]["media_category"], "tweet_image")
        self.assertEqual(base64.b64decode(sent["json"]["media"]), b"photo-bytes")

    def test_failure_returns_none(self) -> None:
        client, api = _make_live_client_with_mock_api()
        api.request.side_effect = RuntimeError("403")
        self.add_photo("a.jpg")

        self.assertIsNone(client.upload_photo(self.dir / "a.jpg"))

    def test_too_large_photo_is_not_sent(self) -> None:
        client, api = _make_live_client_with_mock_api()
        (self.dir / "big.jpg").write_bytes(b"0" * (MAX_PHOTO_BYTES + 1))

        self.assertIsNone(client.upload_photo(self.dir / "big.jpg"))
        api.request.assert_not_called()

    def test_media_ids_are_attached_to_the_tweet(self) -> None:
        client, api = _make_live_client_with_mock_api()

        client.post_tweet("本文", media_ids=["123"])

        api.create_tweet.assert_called_once_with(text="本文", media_ids=["123"])
