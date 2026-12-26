import re
from unittest import TestCase, mock

from nikune.content_generator import ContentGenerator, GeneratedTweetContent

# 絵文字ルール（docs/CHARACTER_PERSONA_SAMPLE.md）で禁止されている装飾絵文字
FORBIDDEN_DECORATIVE_EMOJI = ["✨", "😍", "🤤", "😋", "🔥", "💕", "🌟", "😊", "🤗", "💖", "👑"]
MEAT_EMOJI = {"🥩", "🍖"}


def _make_generator() -> ContentGenerator:
    # DB接続（Redis/SQLite）は不要なロジックのみを検証するため、db_managerはダミーで渡す
    return ContentGenerator(db_manager=mock.MagicMock())


class FoodKeywordDetectionTests(TestCase):
    def setUp(self) -> None:
        self.generator = _make_generator()

    def test_existing_meat_keywords_still_detected_by_level(self) -> None:
        cases = [
            ("ステーキ食べた", "HIGH", 3),
            ("焼肉最高", "HIGH", 3),
            ("お肉美味しい", "MEDIUM", 2),
            ("唐揚げ食べたい", "LOW", 1),
        ]
        for text, expected_level, expected_score in cases:
            with self.subTest(text=text):
                result = self.generator.get_food_keyword_score(text)
                self.assertTrue(result["is_food_related"])
                self.assertEqual(result["highest_priority_level"], expected_level)
                self.assertEqual(result["score"], expected_score)
                self.assertTrue(result["is_meat_topic"])

    def test_new_food_keywords_detected_by_level(self) -> None:
        cases = [
            ("寿司食べたい", "HIGH", 3),
            ("カレー美味しい", "MEDIUM", 2),
            ("お弁当買った", "LOW", 1),
        ]
        for text, expected_level, expected_score in cases:
            with self.subTest(text=text):
                result = self.generator.get_food_keyword_score(text)
                self.assertTrue(result["is_food_related"])
                self.assertEqual(result["highest_priority_level"], expected_level)
                self.assertEqual(result["score"], expected_score)
                self.assertFalse(result["is_meat_topic"])

    def test_mixed_meat_and_food_keywords_take_higher_priority(self) -> None:
        result = self.generator.get_food_keyword_score("ステーキとカレーの両方食べた")

        self.assertTrue(result["is_food_related"])
        self.assertEqual(result["highest_priority_level"], "HIGH")
        self.assertEqual(result["score"], 3)
        self.assertTrue(result["is_meat_topic"])
        self.assertIn("ステーキ", result["matched_keywords"])
        self.assertIn("カレー", result["matched_keywords"])

    def test_unrelated_text_is_not_food_related(self) -> None:
        result = self.generator.get_food_keyword_score("今日は天気がいいですね")

        self.assertFalse(result["is_food_related"])
        self.assertEqual(result["score"], 0)
        self.assertEqual(result["matched_keywords"], [])
        self.assertFalse(result["is_meat_topic"])

    def test_ng_word_blocks_detection(self) -> None:
        with mock.patch.object(self.generator, "_ng_pattern", re.compile("スパム")):
            result = self.generator.get_food_keyword_score("スパムだけどステーキ食べた")

        self.assertFalse(result["is_food_related"])
        self.assertEqual(result["score"], 0)
        self.assertTrue(result["ng_word_detected"])

    def test_is_meat_related_tweet_unaffected_by_food_expansion(self) -> None:
        # is_meat_related_tweet() はお肉のみで判定する既存メソッド。食・レストラン語彙の
        # 追加で意図せず反応が変わっていないことを回帰確認する。
        self.assertTrue(self.generator.is_meat_related_tweet("ステーキ食べた"))
        self.assertFalse(self.generator.is_meat_related_tweet("カレー食べた"))

    def test_is_food_related_tweet_covers_both_meat_and_food(self) -> None:
        self.assertTrue(self.generator.is_food_related_tweet("ステーキ食べた"))
        self.assertTrue(self.generator.is_food_related_tweet("カレー食べた"))
        self.assertFalse(self.generator.is_food_related_tweet("今日は晴れ"))

    def test_lowercase_bbq_is_still_recognized_as_meat_topic(self) -> None:
        # バグ回帰テスト: 食キーワードのマッチはre.IGNORECASEで行われるため、
        # マッチした元テキストの大文字小文字のままの部分文字列（例: "bbq"）が
        # MEAT_KEYWORDS側の表記（"BBQ"）とcase-sensitiveに比較されると、
        # 小文字表記のツイートがis_meat_topic=Falseになってしまっていた。
        result = self.generator.get_food_keyword_score("bbq最高だった")

        self.assertTrue(result["is_food_related"])
        self.assertIn("bbq", result["matched_keywords"])
        self.assertTrue(result["is_meat_topic"])

    def test_uppercase_bbq_is_recognized_as_meat_topic(self) -> None:
        result = self.generator.get_food_keyword_score("BBQ最高だった")

        self.assertTrue(result["is_food_related"])
        self.assertTrue(result["is_meat_topic"])


class QuoteCommentPersonaComplianceTests(TestCase):
    """引用コメント生成が絵文字ルール・口調ルールを守っているかのスモークテスト"""

    def setUp(self) -> None:
        self.generator = _make_generator()

    def test_generated_comments_follow_emoji_and_tone_rules(self) -> None:
        sample_tweets = [
            "ステーキ食べた",  # HIGH, 肉
            "焼肉最高",  # HIGH, 肉（SPECIFIC_KEYWORD_COMMENTS対象）
            "お肉美味しい",  # MEDIUM, 肉
            "カレー美味しい",  # MEDIUM, 食（肉ではない）
            "唐揚げ食べたい",  # LOW, 肉
            "お弁当買った",  # LOW, 食（肉ではない）
            "寿司食べたい",  # HIGH, 食（肉ではない）
        ]

        for text in sample_tweets:
            # ランダム選択のブレをカバーするため複数回生成する
            for _ in range(15):
                comment = self.generator.generate_quote_comment(text)
                with self.subTest(text=text, comment=comment):
                    self._assert_persona_compliant(comment, text)

    def _assert_persona_compliant(self, comment: str, source_text: str) -> None:
        # 丁寧語（です/ます）で終わっていないこと
        self.assertIsNone(
            re.search(r"(です|ます)[！!。]?\s*$", comment),
            msg=f"丁寧語が残っている: {comment!r}",
        )

        # 禁止された装飾絵文字が含まれていないこと
        for emoji in FORBIDDEN_DECORATIVE_EMOJI:
            self.assertNotIn(emoji, comment, msg=f"装飾絵文字が含まれている: {comment!r}")

        # 🐻が署名として文頭に1つだけ
        self.assertTrue(comment.startswith("🐻 "), msg=f"🐻署名が文頭にない: {comment!r}")
        self.assertEqual(comment.count("🐻"), 1, msg=f"🐻が複数ある: {comment!r}")

        # 肉系絵文字（🥩🍖）は最大1つ
        meat_emoji_count = sum(comment.count(e) for e in MEAT_EMOJI)
        self.assertLessEqual(meat_emoji_count, 1, msg=f"肉系絵文字が複数ある: {comment!r}")

        # 肉トピックでない場合は肉系絵文字が付与されないこと
        score_info = self.generator.get_food_keyword_score(source_text)
        if not score_info["is_meat_topic"]:
            self.assertEqual(meat_emoji_count, 0, msg=f"肉トピックでないのに肉系絵文字が付いている: {comment!r}")

    def test_decorate_comment_emoji_rule_directly(self) -> None:
        meat_comment = self.generator._decorate_comment("テスト", is_meat_topic=True)
        self.assertTrue(meat_comment.startswith("🐻 "))
        self.assertTrue(any(e in meat_comment for e in MEAT_EMOJI))

        non_meat_comment = self.generator._decorate_comment("テスト", is_meat_topic=False)
        self.assertTrue(non_meat_comment.startswith("🐻 "))
        self.assertFalse(any(e in non_meat_comment for e in MEAT_EMOJI))

    def test_quote_comments_file_missing_falls_back_gracefully(self) -> None:
        # data/quote_comments.tsv は非公開データのためリポジトリには存在しない。
        # 未配置でも例外にならずフォールバックで動作すること自体を確認する。
        self.assertFalse(self.generator._specific_keyword_comments == [])
        self.assertFalse(self.generator._high_priority_comments == [])
        self.assertFalse(self.generator._medium_priority_comments == [])
        self.assertFalse(self.generator._default_quote_comments == [])


class TweetSignatureEnforcementTests(TestCase):
    """通常投稿の絵文字ルール（署名🐻の文頭保証・装飾絵文字の警告）"""

    def setUp(self) -> None:
        self.generator = _make_generator()

    def test_signature_is_prepended_when_missing(self) -> None:
        self.assertEqual(self.generator._apply_signature("テスト"), "🐻 テスト")

    def test_signature_is_not_duplicated_when_present(self) -> None:
        self.assertEqual(self.generator._apply_signature("🐻 テスト"), "🐻 テスト")

    def test_signature_is_prepended_before_other_leading_emoji(self) -> None:
        self.assertEqual(self.generator._apply_signature("🥩 テスト"), "🐻 🥩 テスト")

    def test_decorative_emoji_logs_warning_but_is_not_removed(self) -> None:
        with self.assertLogs("nikune.content_generator", level="WARNING") as captured:
            result = self.generator._apply_signature("🐻 テスト ✨")
        self.assertEqual(result, "🐻 テスト ✨")
        self.assertTrue(any("絵文字ルール違反" in message for message in captured.output))

    def test_clean_template_logs_no_warning(self) -> None:
        with self.assertNoLogs("nikune.content_generator", level="WARNING"):
            self.generator._apply_signature("🐻 テスト 🥩")

    def test_allowed_emoji_patterns_log_no_warning(self) -> None:
        # 許可範囲: 文頭の署名🐻 1つ＋🥩/🍖を合わせて1つまで。★♪→ のような記号は絵文字ではない
        for text in ("テスト", "🐻 テスト", "テスト 🍖", "🐻 テスト🥩 テスト", "🐻 テスト★♪→", "  テスト"):
            with self.subTest(text=text):
                with self.assertNoLogs("nikune.content_generator", level="WARNING"):
                    self.generator._apply_signature(text)

    def test_emoji_outside_allowlist_logs_warning(self) -> None:
        # 旧禁止リストにない絵文字（天気・ハート・肌色つき・ZWJ結合・国旗・キーキャップ）も検出する
        for emoji in FORBIDDEN_DECORATIVE_EMOJI + ["☀️", "❤", "👍🏽", "🐻‍❄️", "🇯🇵", "1️⃣", "🍣"]:
            with self.subTest(emoji=emoji):
                with self.assertLogs("nikune.content_generator", level="WARNING") as captured:
                    result = self.generator._apply_signature(f"🐻 テスト{emoji}")
                self.assertEqual(result, f"🐻 テスト{emoji}")  # 自動削除はしない
                self.assertTrue(any("許可外の絵文字" in message for message in captured.output))

    def test_second_signature_logs_warning(self) -> None:
        for text in ("🐻 テスト 🐻", "テスト 🐻"):  # 後者は文頭に署名が付与されて🐻が2つになる
            with self.subTest(text=text):
                with self.assertLogs("nikune.content_generator", level="WARNING") as captured:
                    self.generator._apply_signature(text)
                self.assertTrue(any("2つ目以降の🐻" in message for message in captured.output))

    def test_two_meat_emojis_log_warning(self) -> None:
        for text in ("🐻 テスト 🥩🍖", "🐻 🥩 テスト 🥩"):
            with self.subTest(text=text):
                with self.assertLogs("nikune.content_generator", level="WARNING") as captured:
                    result = self.generator._apply_signature(text)
                self.assertEqual(result, text)
                self.assertTrue(any("肉系絵文字が2個" in message for message in captured.output))

    def test_process_template_applies_signature(self) -> None:
        processed = self.generator._process_template({"id": "1", "template": "テスト"})
        self.assertEqual(processed, "🐻 テスト")


class TweetContentGenerationCooldownTests(TestCase):
    """
    バグ回帰テスト: generate_tweet_content()は投稿成功前にテンプレートのクールダウンを
    消費してはいけない（Redisへの書き込みは呼び出し元がrecord_tweet_usage()で行う）
    """

    def setUp(self) -> None:
        self.db_manager = mock.MagicMock()
        self.db_manager.get_available_template.return_value = {"id": "1", "template": "テスト"}
        self.generator = ContentGenerator(db_manager=self.db_manager)

    def test_generate_tweet_content_has_no_side_effect(self) -> None:
        generated = self.generator.generate_tweet_content()

        self.assertIsInstance(generated, GeneratedTweetContent)
        assert generated is not None
        self.assertEqual(generated.template_id, 1)
        self.assertEqual(generated.text, "🐻 テスト")
        # 生成しただけではRedisへの使用履歴記録（クールダウン消費）が起きないこと
        self.db_manager.record_tweet_usage.assert_not_called()

    def test_record_tweet_usage_forwards_to_db_manager(self) -> None:
        generated = self.generator.generate_tweet_content()
        assert generated is not None

        # 投稿成功を模した後、明示的にrecord_tweet_usage()を呼んだ場合のみ記録される
        self.generator.record_tweet_usage(generated.template_id, generated.text)

        self.db_manager.record_tweet_usage.assert_called_once_with(generated.template_id, generated.text)

    def test_generate_tweet_content_returns_none_when_no_template_available(self) -> None:
        self.db_manager.get_available_template.return_value = None

        generated = self.generator.generate_tweet_content()

        self.assertIsNone(generated)
        self.db_manager.record_tweet_usage.assert_not_called()


class QuoteCommentTimePhraseTests(TestCase):
    """時間帯の一言は、起動時刻ではなく元ツイートの投稿時刻で決まることの確認"""

    def setUp(self) -> None:
        self.generator = _make_generator()

    def test_hour_passed_to_time_phrase_is_the_local_hour_of_the_post(self) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest import mock

        jst = timezone(timedelta(hours=9))
        posted_at = datetime(2026, 9, 29, 23, 32, tzinfo=jst)

        with mock.patch.object(self.generator, "_time_bucket", return_value="time_other") as bucket:
            self.generator.generate_quote_comment("ラーメン食べた", posted_at)

        self.assertEqual(bucket.call_args.args[0], posted_at.astimezone().hour)


class QuoteTimePhraseMealAndLightTests(TestCase):
    """時間帯の一言は、本文の食事の種類・写真の昼夜と投稿時刻が食い違えば付けないことの確認
    （18時台に投稿されたランチの話に「夜ごはん」の一言を付けたための対応）"""

    def setUp(self) -> None:
        from datetime import datetime, timedelta, timezone

        self.generator = _make_generator()
        self.generator._medium_priority_comments = ["汎用のセリフ！"]
        self.generator._time_phrases = {
            "time_morning": ["朝の一言"],
            "time_lunch": ["お昼の一言"],
            "time_dinner": ["夜の一言"],
            "time_other": ["深夜の一言"],
        }
        jst = timezone(timedelta(hours=9))
        self.noon = datetime(2026, 11, 19, 12, 0, tzinfo=jst).astimezone()
        self.evening = datetime(2026, 11, 19, 18, 8, tzinfo=jst).astimezone()
        self.late_night = datetime(2026, 11, 19, 23, 0, tzinfo=jst).astimezone()

    def test_lunch_post_in_the_evening_gets_no_time_phrase(self) -> None:
        comment = self.generator.generate_quote_comment("新店のやばいランチ見つけた。カレー最高", self.evening)

        self.assertEqual(comment, "🐻 汎用のセリフ！")

    def test_lunch_post_at_noon_gets_the_lunch_phrase(self) -> None:
        comment = self.generator.generate_quote_comment("今日のランチはカレー", self.noon)

        self.assertEqual(comment, "🐻 汎用のセリフ！ お昼の一言")

    def test_meal_from_the_photo_check_wins_over_the_text(self) -> None:
        comment = self.generator.generate_quote_comment("カレーたべた", self.evening, meal="lunch")

        self.assertEqual(comment, "🐻 汎用のセリフ！")

    def test_dark_photo_blocks_a_lunch_phrase(self) -> None:
        comment = self.generator.generate_quote_comment("カレーたべた", self.noon, light="night")

        self.assertEqual(comment, "🐻 汎用のセリフ！")

    def test_dark_photo_late_at_night_keeps_the_phrase(self) -> None:
        comment = self.generator.generate_quote_comment("カレーたべた", self.late_night, light="night")

        self.assertEqual(comment, "🐻 汎用のセリフ！ 深夜の一言")

    def test_bright_photo_blocks_a_dinner_phrase(self) -> None:
        comment = self.generator.generate_quote_comment("カレーたべた", self.evening, light="day")

        self.assertEqual(comment, "🐻 汎用のセリフ！")

    def test_meal_is_checked_before_light(self) -> None:
        comment = self.generator.generate_quote_comment("カレーたべた", self.evening, meal="dinner", light="day")

        self.assertEqual(comment, "🐻 汎用のセリフ！ 夜の一言")

    def test_unknown_meal_and_light_get_no_time_phrase(self) -> None:
        # 前の日の食事を振り返る朝の投稿に「朝から幸せね〜」を付けたための対応
        for posted_at in (self.noon, self.evening, self.late_night):
            with self.subTest(hour=posted_at.hour):
                comment = self.generator.generate_quote_comment("カレーたべた", posted_at)

                self.assertEqual(comment, "🐻 汎用のセリフ！")

    def test_detect_meal_from_text(self) -> None:
        self.assertEqual(self.generator.detect_meal("モーニングのトースト"), "morning")
        self.assertEqual(self.generator.detect_meal("今日のお昼はカレー"), "lunch")
        self.assertEqual(self.generator.detect_meal("晩酌のおとも"), "dinner")
        self.assertIsNone(self.generator.detect_meal("カレーたべた"))
        # 2種類以上の言葉がある本文は分からない扱い
        self.assertIsNone(self.generator.detect_meal("ランチもディナーもやってる店"))


class QuoteTimePhraseAttachmentTests(TestCase):
    """時間帯の一言は、専用コメントと疑問形のセリフには付けないことの確認
    （それだけで落ちているセリフに一言が重なり、語尾が2つ3つ並んでいたための対応）"""

    def setUp(self) -> None:
        from datetime import datetime, timedelta, timezone

        self.generator = _make_generator()
        self.generator._specific_keyword_comments = [("寿司", ["専用のセリフ！"])]
        self.generator._medium_priority_comments = ["汎用のセリフ！"]
        self.generator._time_phrases = {"time_lunch": ["お昼の一言"]}
        self.noon = datetime(2026, 10, 12, 12, 0, tzinfo=timezone(timedelta(hours=9))).astimezone()

    def test_dedicated_comment_gets_no_time_phrase(self) -> None:
        comment = self.generator.generate_quote_comment("寿司たべた", self.noon, meal="lunch")

        self.assertEqual(comment, "🐻 専用のセリフ！")

    def test_dedicated_comment_can_be_turned_off(self) -> None:
        self.generator._high_priority_comments = ["汎用のセリフ！"]

        comment = self.generator.generate_quote_comment("寿司たべた", self.noon, use_dedicated=False, meal="lunch")

        self.assertEqual(comment, "🐻 汎用のセリフ！ お昼の一言")

    def test_generic_comment_gets_the_time_phrase_from_the_file(self) -> None:
        comment = self.generator.generate_quote_comment("カレーたべた", self.noon, meal="lunch")

        self.assertEqual(comment, "🐻 汎用のセリフ！ お昼の一言")

    def test_question_comment_gets_no_time_phrase(self) -> None:
        self.generator._medium_priority_comments = ["肉・・・？"]

        comment = self.generator.generate_quote_comment("カレーたべた", self.noon, meal="lunch")

        self.assertEqual(comment, "🐻 肉・・・？")

    def test_time_phrase_falls_back_to_the_built_in_one_when_the_file_has_none(self) -> None:
        self.generator._time_phrases = {}

        comment = self.generator.generate_quote_comment("カレーたべた", self.noon, meal="lunch")

        self.assertEqual(comment, "🐻 汎用のセリフ！ お昼にちょうどいいわね！")

    def test_time_phrase_buckets_are_loaded_from_the_file(self) -> None:
        import tempfile
        from unittest import mock

        with tempfile.NamedTemporaryFile("w", suffix=".tsv", encoding="utf-8", delete=False) as f:
            f.write("bucket\tkeyword\ttext\n")
            f.write("medium\t\t汎用のセリフ！\n")
            f.write("time_dinner\t\t夜の一言A\n")
            f.write("time_dinner\t\t夜の一言B\n")

        with mock.patch.object(type(self.generator), "QUOTE_COMMENTS_FILE", f.name):
            self.generator._load_quote_comments()

        self.assertEqual(self.generator._time_phrases, {"time_dinner": ["夜の一言A", "夜の一言B"]})


class AvoidRecentQuoteCommentTests(TestCase):
    """直近の引用RTで使ったセリフを避けて選ぶことの確認
    （11月に同じセリフが2日続いたり、3日で戻ったりしていたための対応）"""

    def setUp(self) -> None:
        self.generator = _make_generator()
        self.generator._specific_keyword_comments = [("寿司", ["寿司A！", "寿司B！"]), ("唐揚げ", ["唐揚げA！"])]
        self.generator._default_quote_comments = ["汎用A！", "汎用B！"]
        self.generator._medium_priority_comments = ["肉ね！", "肉だ！"]

    def _picked(self, text: str, recent: list[str]) -> set[str]:
        self.generator.db_manager.get_recent_quote_comments.return_value = recent  # type: ignore[attr-defined]
        return {self.generator.generate_quote_comment(text) for _ in range(40)}

    def test_recent_dedicated_line_is_avoided(self) -> None:
        self.assertEqual(self._picked("寿司たべた", ["🐻 寿司A！"]), {"🐻 寿司B！"})

    def test_meat_topic_falls_back_to_generic_lines(self) -> None:
        picked = self._picked("唐揚げたべた", ["🐻 唐揚げA！ 🥩", "🐻 汎用A！ 🍖"])

        self.assertTrue(picked)
        self.assertTrue(all(comment.startswith("🐻 汎用B！") for comment in picked), picked)

    def test_non_meat_topic_reuses_the_oldest_dedicated_line(self) -> None:
        self.assertEqual(self._picked("寿司たべた", ["🐻 寿司B！", "🐻 寿司A！"]), {"🐻 寿司A！"})

    def test_generic_lines_reuse_the_oldest_when_all_are_recent(self) -> None:
        picked = self._picked("お肉たべた", ["🐻 肉だ！ 🥩", "🐻 肉ね！ 朝から幸せね〜 🍖", "🐻 肉だ！ 🥩"])

        self.assertTrue(all(comment.startswith("🐻 肉ね！") for comment in picked), picked)

    def test_line_with_a_time_phrase_counts_as_used(self) -> None:
        picked = self._picked("お肉たべた", ["🐻 肉ね！ 朝から幸せね〜 🍖"])

        self.assertTrue(all(comment.startswith("🐻 肉だ！") for comment in picked), picked)

    def test_line_contained_in_another_line_is_not_treated_as_used(self) -> None:
        self.assertIsNone(self.generator._last_used("肉ね！", ["🐻 うお肉ね！"]))

    def test_unused_dedicated_comment_is_reported(self) -> None:
        self.generator.db_manager.get_recent_quote_comments.return_value = ["🐻 寿司A！"]  # type: ignore[attr-defined]

        self.assertTrue(self.generator.has_unused_dedicated_comment(["寿司"]))
        self.assertFalse(self.generator.has_unused_dedicated_comment([]))
        self.generator.db_manager.get_recent_quote_comments.return_value = ["🐻 唐揚げA！ 🥩"]  # type: ignore[attr-defined]
        self.assertFalse(self.generator.has_unused_dedicated_comment(["唐揚げ"]))
        self.assertFalse(self.generator.has_unused_dedicated_comment(["豚丼"]))


class WrittenQuoteCommentTests(TestCase):
    """書かせたセリフの形とNGワードを確かめることの確認"""

    def setUp(self) -> None:
        self.generator = _make_generator()

    def test_short_single_line_is_accepted(self) -> None:
        self.assertIsNone(self.generator.written_quote_comment_problem("テスト用のセリフ・・・？"))

    def test_unusable_texts_are_rejected(self) -> None:
        cases = {
            "empty": " ",
            "multiple lines": "一行目\n二行目",
            "too long": "あ" * 41,
            "url": "https://example.com を見て",
            "mention": "@someone さん",
            "hashtag": "#グルメ",
            "emoji": "テスト🥩",
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                self.assertIsNotNone(self.generator.written_quote_comment_problem(text))

    def test_ng_word_is_rejected(self) -> None:
        self.generator._ng_pattern = re.compile("ダメな言葉")

        self.assertEqual(self.generator.written_quote_comment_problem("ダメな言葉ね"), "contains an NG word")

    def test_decoration_follows_the_emoji_rules(self) -> None:
        self.assertEqual(self.generator.decorate_quote_comment("セリフ", is_meat_topic=False), "🐻 セリフ")
        decorated = self.generator.decorate_quote_comment("セリフ", is_meat_topic=True)
        self.assertTrue(decorated.startswith("🐻 セリフ "))
        self.assertIn(decorated[-1], MEAT_EMOJI)

    def test_recent_lines_are_returned_without_emoji(self) -> None:
        self.generator.db_manager.get_recent_quote_comments.return_value = [  # type: ignore[attr-defined]
            "🐻 セリフA！ 🥩",
            "🐻 セリフB！ 🍖",
            "🐻",
            "🐻 セリフC！",
        ]

        self.assertEqual(self.generator.recent_quote_lines(), ["セリフA！", "セリフB！", "セリフC！"])

    def test_examples_are_unique_and_capped(self) -> None:
        self.generator._specific_keyword_comments = [("寿司", [f"例{i}" for i in range(20)])]

        examples = self.generator.quote_comment_examples()

        self.assertEqual(len(examples), ContentGenerator.MAX_QUOTE_COMMENT_EXAMPLES)
        self.assertEqual(len(set(examples)), len(examples))
