"""
DatabaseManager（SQLite + Redis）に関する回帰テスト

含まれるバグ回帰テスト:
    1. clear_all_templates()がRedisのflushdb()（インスタンス全体の消去）を
       使っており、nikune以外のアプリが同じRedisインスタンスを共有している場合に
       他データまで全消去してしまっていた（本番データ安全性の不具合）。
    2. record_tweet_usage()のttl_hours引数が、can_use_template()が実際の
       クールダウン判定に使うrecent_tweet:{template_id}キーには反映されず、
       86400秒（24時間）に決め打ちされていた。
"""

import sqlite3
from datetime import datetime
from typing import Any, Iterable, List, Optional, Set, cast
from unittest import TestCase, mock

from nikune.database import DatabaseManager


class FakeRedisClient:
    """clear_all_templates()の検証用に scan_iter/delete/flushdb のみを実装した
    最小限のRedis互換テストダブル（実Redis・fakeredisパッケージ不要）"""

    def __init__(self, keys: Iterable[str]):
        self.store: Set[str] = set(keys)
        self.flushdb_called = False

    def scan_iter(self, match: Optional[str] = None) -> List[str]:
        prefix = match[:-1] if match and match.endswith("*") else (match or "")
        return [key for key in list(self.store) if key.startswith(prefix)]

    def delete(self, key: str) -> None:
        self.store.discard(key)

    def flushdb(self) -> None:
        # このテストダブルでflushdbが呼ばれたら回帰（本番Redis全消去バグの再発）
        self.flushdb_called = True
        self.store.clear()


def _make_db_manager_without_connections(sqlite_path: str = ":memory:") -> DatabaseManager:
    """__init__（実SQLite/Redis接続）をバイパスし、SQLiteはin-memory・Redisは
    テストダブルで組み立てる"""
    db = DatabaseManager.__new__(DatabaseManager)
    db.sqlite_conn = sqlite3.connect(sqlite_path)
    db.sqlite_conn.row_factory = sqlite3.Row
    db._create_tables()
    return db


class ClearAllTemplatesRedisSafetyTests(TestCase):
    """clear_all_templates()がnikune管理キーのみを削除し、flushdb()（Redis
    インスタンス全体の消去）を使わないことを検証する回帰テスト"""

    def test_clear_all_templates_only_deletes_nikune_managed_keys(self) -> None:
        db = _make_db_manager_without_connections()
        db.add_template("お肉", "元気", "テスト用テンプレート")

        unrelated_key = "other-app:session:abc123"
        fake_redis = FakeRedisClient(
            keys={
                "tweet_history:1:20260101_000000",
                "template_usage:1",
                "recent_tweet:1",
                unrelated_key,
            }
        )
        # 実Redisクライアントの代わりにテストダブルを注入（clear_all_templates()が
        # scan_iter/delete/flushdbしか呼ばないことを前提とした最小限の差し替え）
        db.redis_client = cast(Any, fake_redis)

        db.clear_all_templates()

        self.assertFalse(fake_redis.flushdb_called, "flushdb()は呼ばれてはいけない（他データ全消去のリスク）")
        self.assertEqual(
            fake_redis.store,
            {unrelated_key},
            "nikune管理キー（tweet_history/template_usage/recent_tweet）のみが削除されること",
        )
        self.assertEqual(db.get_templates(active_only=False), [])

    def test_clear_all_templates_handles_no_matching_keys_without_flushdb(self) -> None:
        db = _make_db_manager_without_connections()
        fake_redis = FakeRedisClient(keys={"other-app:foo"})
        db.redis_client = cast(Any, fake_redis)

        # 例外を投げずに完了し、対象外キーも残ること
        db.clear_all_templates()

        self.assertFalse(fake_redis.flushdb_called)
        self.assertEqual(fake_redis.store, {"other-app:foo"})


def _make_db_manager_with_mock_redis() -> "tuple[DatabaseManager, mock.MagicMock]":
    db_manager = object.__new__(DatabaseManager)  # __init__をスキップ（実DB接続不要）
    mock_redis = mock.MagicMock()
    db_manager.redis_client = mock_redis
    return db_manager, mock_redis


class RecordTweetUsageTtlTests(TestCase):
    def _get_recent_key_ttl(self, mock_redis: mock.MagicMock, template_id: int) -> int:
        recent_key = f"recent_tweet:{template_id}"
        matching_calls = [call for call in mock_redis.setex.call_args_list if call.args[0] == recent_key]
        self.assertEqual(len(matching_calls), 1, msg=f"{recent_key}へのsetex呼び出しが1回であること")
        return int(matching_calls[0].args[1])

    def test_recent_tweet_key_ttl_uses_custom_ttl_hours(self) -> None:
        db_manager, mock_redis = _make_db_manager_with_mock_redis()

        db_manager.record_tweet_usage(1, "テスト", ttl_hours=2)

        self.assertEqual(self._get_recent_key_ttl(mock_redis, 1), 2 * 3600)

    def test_recent_tweet_key_ttl_defaults_to_24_hours(self) -> None:
        db_manager, mock_redis = _make_db_manager_with_mock_redis()

        db_manager.record_tweet_usage(1, "テスト")

        self.assertEqual(self._get_recent_key_ttl(mock_redis, 1), 24 * 3600)

    def test_tweet_history_key_ttl_still_uses_ttl_hours(self) -> None:
        # 監査ログ用キー側は元々ttl_hoursが反映されていたため、回帰していないことも確認する
        db_manager, mock_redis = _make_db_manager_with_mock_redis()

        db_manager.record_tweet_usage(1, "テスト", ttl_hours=2)

        history_calls = [
            call for call in mock_redis.setex.call_args_list if str(call.args[0]).startswith("tweet_history:1:")
        ]
        self.assertEqual(len(history_calls), 1)
        self.assertEqual(history_calls[0].args[1], 2 * 3600)


class QuoteHistoryTests(TestCase):
    """引用RT履歴（quote_history）が実行をまたいだ重複防止・レート制限に使えることの確認"""

    def test_record_and_lookup_quote(self) -> None:
        from datetime import datetime, timedelta

        db = _make_db_manager_without_connections()
        now = datetime(2026, 9, 27, 12, 30, 4)
        db.record_quote("111", "999", 3, now)

        self.assertTrue(db.has_quoted("111"))
        self.assertFalse(db.has_quoted("222"))
        self.assertEqual(db.get_quotes_since(now - timedelta(hours=1)), [{"quoted_at": now, "priority_score": 3}])
        self.assertEqual(db.get_quotes_since(now), [])

    def test_quoted_authors_since(self) -> None:
        from datetime import datetime, timedelta

        db = _make_db_manager_without_connections()
        now = datetime(2026, 10, 22, 18, 30)
        db.record_quote("111", "999", 2, now - timedelta(days=4), "OldFriend")
        db.record_quote("222", "998", 2, now - timedelta(days=1), "SyokoJiro")
        db.record_quote("333", "997", 2, now - timedelta(hours=1))  # アカウント名を記録する前の引用

        self.assertEqual(db.get_quoted_authors_since(now - timedelta(days=3)), {"syokojiro"})

    def test_record_quote_keeps_author_id(self) -> None:
        # 同じ相手の判定をアカウント名からIDに移すため、投稿者のIDも残す
        from datetime import datetime

        db = _make_db_manager_without_connections()
        db.record_quote("1", "a", 2, datetime(2026, 12, 23), "u", "🐻 セリフ", author_id=12345)
        db.record_quote("2", "b", 2, datetime(2026, 12, 23))  # IDを記録する前の引用

        rows = db.sqlite_conn.execute("SELECT source_tweet_id, author_id FROM quote_history ORDER BY 1").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("1", "12345"), ("2", None)])

    def test_recent_quote_comments_are_returned_newest_first(self) -> None:
        from datetime import datetime

        db = _make_db_manager_without_connections()
        db.record_quote("1", "a", 2, datetime(2026, 12, 1), "u", "🐻 古い")
        db.record_quote("2", "b", 2, datetime(2026, 12, 3), "u", "🐻 新しい")
        db.record_quote("3", "c", 2, datetime(2026, 12, 4))  # セリフを記録する前の引用

        self.assertEqual(db.get_recent_quote_comments(10), ["🐻 新しい", "🐻 古い"])
        self.assertEqual(db.get_recent_quote_comments(1), ["🐻 新しい"])

    def test_old_quote_history_gets_author_column(self) -> None:
        # アカウント名の列がないころに作ったDBでも、起動時に列を足して記録できる
        import tempfile
        from datetime import datetime

        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/old.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE quote_history (source_tweet_id TEXT PRIMARY KEY, quote_tweet_id TEXT NOT NULL, "
                "priority_score INTEGER NOT NULL, quoted_at TEXT NOT NULL)"
            )
            conn.execute("INSERT INTO quote_history VALUES ('111', '999', 2, '2026-10-22T18:30:00')")
            conn.commit()
            conn.close()

            db = _make_db_manager_without_connections(path)
            db.record_quote("222", "998", 2, datetime(2026, 10, 23, 12, 30), "someone", author_id="42")

            self.assertTrue(db.has_quoted("111"))
            self.assertEqual(db.get_quoted_authors_since(datetime(2026, 10, 1)), {"someone"})
            self.assertEqual(db.get_recent_quote_comments(10), [])
            author_ids = db.sqlite_conn.execute("SELECT author_id FROM quote_history ORDER BY 1").fetchall()
            self.assertEqual([row[0] for row in author_ids], [None, "42"])
            db.sqlite_conn.close()

    def test_clear_all_templates_keeps_quote_history(self) -> None:
        from datetime import datetime

        db = _make_db_manager_without_connections()
        db.redis_client = cast(Any, FakeRedisClient([]))
        db.record_quote("111", "999", 3, datetime(2026, 9, 27, 12, 30))

        db.clear_all_templates()

        self.assertTrue(db.has_quoted("111"))


class FakeCooldownRedis:
    """クールダウン判定（exists/setex/incr）だけを持つテストダブル"""

    def __init__(self) -> None:
        self.keys: Set[str] = set()

    def exists(self, key: str) -> bool:
        return key in self.keys

    def setex(self, key: str, ttl: int, value: str) -> None:
        self.keys.add(key)

    def incr(self, key: str) -> None:
        pass

    def scan_iter(self, match: Optional[str] = None) -> List[str]:
        return []


def _db_with_templates(texts: List[str]) -> DatabaseManager:
    db = _make_db_manager_without_connections()
    db.redis_client = cast(Any, FakeCooldownRedis())
    for text in texts:
        db.add_template("お肉", "元気", text)
    return db


def _template_id(db: DatabaseManager, text: str) -> int:
    return next(int(t["id"]) for t in db.get_templates() if t["template"] == text)


class AvoidRecentTemplateTests(TestCase):
    """最近使ったセリフ・直近の投稿に似たセリフを避けて選ぶことの確認
    （同じセリフが28時間後に戻り、ほぼ同じ2本が5投稿中3回出ていたことへの対応）"""

    def test_recently_used_templates_are_not_selected(self) -> None:
        db = _db_with_templates([f"セリフ{i}" for i in range(10)])
        for i in range(6):  # 10本の6割 = 直近6本を避ける
            db.record_post(_template_id(db, f"セリフ{i}"))

        picked = {db.get_available_template()["template"] for _ in range(50)}  # type: ignore[index]

        self.assertTrue(picked <= {"セリフ6", "セリフ7", "セリフ8", "セリフ9"})

    def test_same_line_does_not_return_until_enough_other_lines_were_posted(self) -> None:
        # 「セリフ1」が「セリフ10」に含まれて似た文の扱いにならないよう、番号は2桁にする
        db = _db_with_templates([f"セリフ{i:02d}" for i in range(19)])
        posted: List[str] = []
        for _ in range(200):
            template = db.get_available_template()
            assert template is not None
            posted.append(template["template"])
            db.record_post(int(template["id"]))

        # 19本の6割 = 直近11本を避けるので、同じセリフは直前の11投稿に出てこない
        for i, text in enumerate(posted):
            self.assertNotIn(text, posted[max(0, i - 11) : i])
        self.assertEqual(len(set(posted)), 19)

    def test_near_duplicate_of_the_last_post_is_not_selected(self) -> None:
        db = _db_with_templates(["肉しか見えない", "肉しか見えていない", "まったく別のセリフ"])
        db.record_post(_template_id(db, "肉しか見えない"))

        picked = {db.get_available_template()["template"] for _ in range(30)}  # type: ignore[index]

        self.assertEqual(picked, {"まったく別のセリフ"})

    def test_line_contained_in_the_last_post_is_not_selected(self) -> None:
        # 一致度は0.7で SIMILARITY_THRESHOLD に届かないが、片方がもう片方に丸ごと含まれる
        for last, contained in [
            ("呼びかけ！セリフを見て！", "セリフを見て！"),
            ("セリフを見て！", "呼びかけ！セリフを見て！"),
        ]:
            with self.subTest(last=last):
                db = _db_with_templates([last, contained, "まったく別のセリフ"])
                db.record_post(_template_id(db, last))

                picked = {db.get_available_template()["template"] for _ in range(30)}  # type: ignore[index]

                self.assertEqual(picked, {"まったく別のセリフ"})

    def test_contained_line_returns_once_it_is_out_of_the_lookback(self) -> None:
        db = _db_with_templates(["肉ね！", "うお肉ね！"] + [f"別のセリフ{i}" for i in range(8)])
        db.record_post(_template_id(db, "肉ね！"))
        for i in range(3):  # 直近 SIMILAR_LOOKBACK 回から外れる
            db.record_post(_template_id(db, f"別のセリフ{i}"))

        picked = {db.get_available_template()["template"] for _ in range(100)}  # type: ignore[index]

        self.assertIn("うお肉ね！", picked)

    def test_single_template_pool_is_still_selectable(self) -> None:
        db = _db_with_templates(["ひとつだけ"])
        db.record_post(_template_id(db, "ひとつだけ"))

        template = db.get_available_template()

        assert template is not None
        self.assertEqual(template["template"], "ひとつだけ")

    def test_redis_cooldown_is_still_respected(self) -> None:
        db = _db_with_templates(["セリフA", "セリフB"])
        db.record_tweet_usage(_template_id(db, "セリフA"), "🐻 セリフA")

        picked = {db.get_available_template()["template"] for _ in range(20)}  # type: ignore[index]

        self.assertEqual(picked, {"セリフB"})

    def test_history_matches_by_text_after_templates_are_reimported(self) -> None:
        db = _db_with_templates(["セリフA", "セリフB", "セリフC"])
        db.record_post(_template_id(db, "セリフA"))
        db.clear_all_templates()
        for text in ["セリフA", "セリフB", "セリフC"]:
            db.add_template("お肉", "元気", text)

        picked = {db.get_available_template()["template"] for _ in range(30)}  # type: ignore[index]

        self.assertNotIn("セリフA", picked)
        self.assertEqual(db.get_recent_post_texts(limit=5), ["セリフA"])


class TimeLimitedToneTests(TestCase):
    """トーンが「朝活」「夜更かし」のセリフは、その時間帯の回にだけ選ばれることの確認"""

    def _db(self) -> DatabaseManager:
        db = _make_db_manager_without_connections()
        db.redis_client = cast(Any, FakeCooldownRedis())
        db.add_template("日常", "朝活", "朝のセリフ")
        db.add_template("日常", "夜更かし", "夜のセリフ")
        db.add_template("お肉", "元気", "いつでものセリフ")
        return db

    def _picked_at(self, db: DatabaseManager, hour: int) -> Set[str]:
        now = datetime(2026, 10, 12, hour, 0)
        return {db.get_available_template(now=now)["template"] for _ in range(40)}  # type: ignore[index]

    def test_morning_run_can_pick_morning_lines_but_not_night_lines(self) -> None:
        self.assertEqual(self._picked_at(self._db(), 9), {"朝のセリフ", "いつでものセリフ"})

    def test_afternoon_run_picks_only_unrestricted_lines(self) -> None:
        self.assertEqual(self._picked_at(self._db(), 15), {"いつでものセリフ"})

    def test_evening_run_can_pick_night_lines_but_not_morning_lines(self) -> None:
        self.assertEqual(self._picked_at(self._db(), 19), {"夜のセリフ", "いつでものセリフ"})

    def test_explicit_tone_ignores_the_time_limit(self) -> None:
        template = self._db().get_available_template(tone="朝活", now=datetime(2026, 10, 12, 19, 0))

        assert template is not None
        self.assertEqual(template["template"], "朝のセリフ")

    def test_no_line_for_the_hour_returns_none(self) -> None:
        db = _make_db_manager_without_connections()
        db.redis_client = cast(Any, FakeCooldownRedis())
        db.add_template("日常", "朝活", "朝のセリフ")

        self.assertIsNone(db.get_available_template(now=datetime(2026, 10, 12, 15, 0)))


class SeriesOrderTests(TestCase):
    """続きもの（前振り→オチ）は、前振りの次の回にだけオチが出ることの確認
    （オチが前振りより先に出たことがあったための対応）"""

    def _db(self) -> DatabaseManager:
        db = _make_db_manager_without_connections()
        db.redis_client = cast(Any, FakeCooldownRedis())
        db.add_template("日常", "ボケ", "前振り", series="ネタ", series_order=1)
        db.add_template("日常", "困惑", "オチ", series="ネタ", series_order=2)
        for i in range(5):
            db.add_template("お肉", "元気", f"単発{i}")
        return db

    def test_punchline_is_never_picked_without_its_setup(self) -> None:
        db = self._db()
        db.record_post(_template_id(db, "単発0"))

        picked = {db.get_available_template()["template"] for _ in range(80)}  # type: ignore[index]

        self.assertNotIn("オチ", picked)
        self.assertIn("前振り", picked)

    def test_punchline_follows_right_after_its_setup(self) -> None:
        db = self._db()
        db.record_post(_template_id(db, "前振り"))

        picked = {db.get_available_template()["template"] for _ in range(20)}  # type: ignore[index]

        self.assertEqual(picked, {"オチ"})

    def test_punchline_is_not_picked_once_another_line_came_in_between(self) -> None:
        db = self._db()
        db.record_post(_template_id(db, "前振り"))
        db.record_post(_template_id(db, "単発1"))

        picked = {db.get_available_template()["template"] for _ in range(80)}  # type: ignore[index]

        self.assertNotIn("オチ", picked)

    def test_setup_is_not_picked_while_its_shared_punchline_is_recent(self) -> None:
        # 前振りが2つあるネタで、オチが30時間のうちに2回出たための対応
        db = self._db()
        db.add_template("日常", "ボケ", "もう一つの前置き", series="ネタ", series_order=1)
        db.record_post(_template_id(db, "前振り"))
        db.record_post(_template_id(db, "オチ"))
        db.record_post(_template_id(db, "単発0"))

        picked = {db.get_available_template()["template"] for _ in range(80)}  # type: ignore[index]

        self.assertEqual(picked, {"単発1", "単発2", "単発3", "単発4"})

    def test_setup_comes_back_once_its_punchline_is_no_longer_recent(self) -> None:
        db = self._db()
        db.add_template("日常", "ボケ", "もう一つの前置き", series="ネタ", series_order=1)
        for text in ("前振り", "オチ", "単発0", "単発1", "単発2", "単発3"):
            db.record_post(_template_id(db, text))

        picked = {db.get_available_template()["template"] for _ in range(80)}  # type: ignore[index]

        self.assertIn("もう一つの前置き", picked)

    def test_punchline_outside_its_time_window_is_skipped(self) -> None:
        db = _make_db_manager_without_connections()
        db.redis_client = cast(Any, FakeCooldownRedis())
        db.add_template("日常", "ボケ", "前振り", series="ネタ", series_order=1)
        db.add_template("日常", "朝活", "朝だけのオチ", series="ネタ", series_order=2)
        db.add_template("お肉", "元気", "単発")
        db.record_post(_template_id(db, "前振り"))

        template = db.get_available_template(now=datetime(2026, 10, 12, 15, 0))

        assert template is not None
        self.assertEqual(template["template"], "単発")

    def test_series_columns_are_imported_from_tsv_and_optional(self) -> None:
        import tempfile

        db = _make_db_manager_without_connections()
        with tempfile.NamedTemporaryFile("w", suffix=".tsv", encoding="utf-8", delete=False) as f:
            f.write("category\ttone\ttemplate\tseries\torder\n")
            f.write("日常\tボケ\t前振り\tネタ\t1\n")
            f.write("日常\t困惑\tオチ\tネタ\t2\n")
            f.write("お肉\t元気\t単発\t\t\n")
            f.write("お肉\t元気\t順番なし\tネタ\t\n")

        self.assertEqual(db.import_templates_from_tsv(f.name), 4)
        by_text = {t["template"]: (t["series"], t["series_order"]) for t in db.get_templates()}
        self.assertEqual(by_text["前振り"], ("ネタ", 1))
        self.assertEqual(by_text["オチ"], ("ネタ", 2))
        self.assertEqual(by_text["単発"], (None, None))
        self.assertEqual(by_text["順番なし"], (None, None))

    def test_database_created_before_this_change_gets_the_new_columns(self) -> None:
        db = DatabaseManager.__new__(DatabaseManager)
        db.sqlite_conn = sqlite3.connect(":memory:")
        db.sqlite_conn.row_factory = sqlite3.Row
        db.sqlite_conn.execute(
            "CREATE TABLE tweet_templates (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT NOT NULL,"
            " tone TEXT NOT NULL, template TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            " is_active BOOLEAN DEFAULT 1)"
        )
        db.sqlite_conn.execute("INSERT INTO tweet_templates (category, tone, template) VALUES ('お肉', '元気', '既存')")

        db._create_tables()
        db._create_tables()  # 2回呼んでも壊れない

        self.assertEqual(db.get_templates()[0]["series"], None)
