"""
nikune bot content generator
お肉コメント生成機能（SQLite + Redis連携）
"""

import csv
import logging
import random
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from config.settings import BOT_NAME, NG_KEYWORDS, TIME_SETTINGS

from .database import DatabaseManager
from .emoji_rules import MEAT_EMOJIS, SIGNATURE_EMOJI, extract_emojis, find_emoji_rule_violations
from .photo_checker import LIGHT_DAY, LIGHT_NIGHT, MEAL_DINNER, MEAL_LUNCH, MEAL_MORNING
from .twitter_client import _safe_text_length

# ログ設定
# ロギングの基本設定（ハンドラ・フォーマット）はエントリポイント（main.py）側で行う。
# ライブラリ側のモジュールでlogging.basicConfig()を呼ぶと、最初に呼ばれた設定だけが
# 有効になるPythonの仕様上、import順序次第でmain.py側のフォーマット設定が
# 無効化されてしまうため、ここではLoggerの取得のみを行う。
logger = logging.getLogger(__name__)


class GeneratedTweetContent(NamedTuple):
    """
    generate_tweet_content()の戻り値

    テンプレートの重複防止用クールダウンは、実際の投稿が成功した後に呼び出し元が
    record_tweet_usage()を呼んで記録する。そのために必要な情報（テンプレートID）を
    生成結果と一緒に保持しておく。
    """

    text: str
    template_id: int


class ContentGenerator:
    """コンテンツ生成クラス"""

    # お肉関連キーワード（優先度別分類）
    # 優先度: HIGH(3) > MEDIUM(2) > LOW(1)
    MEAT_KEYWORDS_PRIORITY: Dict[str, Dict[str, Any]] = {
        "HIGH": {
            "keywords": ["ステーキ", "焼肉", "すき焼き", "しゃぶしゃぶ", "ジンギスカン"],
            "priority": 3,
            "description": "高品質・特別なお肉料理",
        },
        "MEDIUM": {
            "keywords": [
                "肉",
                "お肉",
                "牛肉",
                "豚肉",
                "鶏肉",
                "ラム肉",
                "ハンバーグ",
                "バーベキュー",
                "BBQ",
                "ローストビーフ",
                # 部位・肉料理の名前（「肉」の字が入らない肉の話題を拾う。部分一致で別の語に当たる
                # 「タン」「ハラミ」「カルビ」「ロース」などは入れていない）
                "牛スジ",
                "牛すじ",
                "牛タン",
                "豚タン",
                "サーロイン",
                "角煮",
                "チャーシュー",
                "もつ鍋",
            ],
            "priority": 2,
            "description": "一般的なお肉料理・食材",
        },
        "LOW": {
            "keywords": [
                "焼き鳥",
                "唐揚げ",
                "とんかつ",
                "牛丼",
                "豚丼",
                "焼き豚",
                "ミートボール",
                "ハンバーガー",
                "チキン",
                "ポーク",
                "ビーフ",
                "肉汁",
            ],
            "priority": 1,
            "description": "日常的なお肉料理・カジュアル",
        },
    }

    # 食・レストラン関連キーワード（優先度別分類、お肉以外）
    # MEAT_KEYWORDS_PRIORITYと同じ優先度体系（HIGH=3, MEDIUM=2, LOW=1）で、
    # 対象カテゴリを食・レストラン全般に拡張する。誤検出を避けるため、
    # 「ご飯」「美味しい」等の汎用語は含めず、具体的な料理名・シーン名詞のみ採用。
    FOOD_KEYWORDS_PRIORITY: Dict[str, Dict[str, Any]] = {
        "HIGH": {
            "keywords": ["寿司", "フレンチ", "懐石", "鉄板焼き"],
            "priority": 3,
            "description": "特別・高品質な食体験",
        },
        "MEDIUM": {
            "keywords": ["カレー", "ラーメン", "パスタ", "うどん", "そば", "餃子", "中華", "レストラン", "グルメ"],
            "priority": 2,
            "description": "一般的な料理・外食シーン",
        },
        "LOW": {
            "keywords": ["お弁当", "ランチ", "居酒屋", "ファミレス", "コンビニごはん"],
            "priority": 1,
            "description": "日常的な食シーン",
        },
    }

    # 後方互換性のため、従来のMEAT_KEYWORDSも維持
    @property
    def MEAT_KEYWORDS(self) -> list[str]:
        """MEAT_KEYWORDS_PRIORITYから動的に生成されるお肉キーワードリスト"""
        return [kw for v in self.MEAT_KEYWORDS_PRIORITY.values() for kw in v["keywords"]]

    # NGワード（設定ファイルから読み込み）
    NG_KEYWORDS = NG_KEYWORDS

    # --- 引用コメント文言について ---
    # data/quote_comments.tsv（gitignore対象）はbucket/keyword/text形式で引用RTのコメント文言を
    # 管理するファイルで、実データは非公開スプレッドシート（tweet_template）の quote_comments タブ
    # （2026-09-27作成）。ファイルがない環境（テスト・ローカル等）では、ここに書かれている
    # 最小限フォールバックが使われる。公開済みの docs/CHARACTER_PERSONA_SAMPLE.md 記載の
    # 口癖（肉ね！等）の範囲に留めている。
    # 詳細は _load_quote_comments() を参照。
    _FALLBACK_SPECIFIC_KEYWORD_COMMENTS: List[tuple[str, List[str]]] = [
        ("ステーキ", ["肉ね！"]),
        ("焼肉", ["肉だ！"]),
    ]
    _FALLBACK_HIGH_PRIORITY_COMMENTS: List[str] = ["肉ね！", "肉よ！"]
    _FALLBACK_MEDIUM_PRIORITY_COMMENTS: List[str] = ["肉ね！美味しそう！", "肉だ！"]
    _FALLBACK_DEFAULT_QUOTE_COMMENTS: List[str] = ["肉ね！", "肉よ！", "肉しか見えない"]

    # 時間帯の一言をTSVで差し替えるときの bucket 名（_get_time_based_comment() を参照）
    TIME_PHRASE_BUCKETS = ("time_morning", "time_lunch", "time_dinner", "time_other")

    # 本文の食事の言葉（写真を判定していない投稿で、何の食事の話かを決めるのに使う）。
    # 2種類以上に当たる本文（「ランチもディナーも」など）は分からない扱いにする
    MEAL_KEYWORDS: Dict[str, List[str]] = {
        MEAL_MORNING: ["朝ごはん", "朝ご飯", "朝食", "朝飯", "朝めし", "モーニング", "朝ラー", "朝マック"],
        MEAL_LUNCH: ["ランチ", "昼ごはん", "昼ご飯", "昼食", "昼飯", "昼めし", "お昼"],
        MEAL_DINNER: [
            "夕食",
            "夕飯",
            "夕ごはん",
            "夕ご飯",
            "晩ごはん",
            "晩ご飯",
            "晩飯",
            "夜ごはん",
            "夜ご飯",
            "夜飯",
            "ディナー",
            "晩酌",
        ],
    }
    # 食事の種類 → 時間帯の一言の bucket
    _MEAL_BUCKETS = {MEAL_MORNING: "time_morning", MEAL_LUNCH: "time_lunch", MEAL_DINNER: "time_dinner"}
    # 写真の明るさと矛盾しない bucket（昼の写真に夜の一言、夜の写真に朝・昼の一言を付けない）
    _LIGHT_BUCKETS = {
        LIGHT_DAY: ("time_morning", "time_lunch"),
        LIGHT_NIGHT: ("time_dinner", "time_other"),
    }

    # 時間帯判定用設定（config/settings.pyから読み込み）
    MORNING_START = TIME_SETTINGS["MORNING_START"]
    MORNING_END = TIME_SETTINGS["MORNING_END"]
    LUNCH_START = TIME_SETTINGS["LUNCH_START"]
    LUNCH_END = TIME_SETTINGS["LUNCH_END"]
    DINNER_START = TIME_SETTINGS["DINNER_START"]
    DINNER_END = TIME_SETTINGS["DINNER_END"]

    # 正規表現パターン定数（可読性向上のため分割定義）
    # 日本語文字クラス: ひらがな、カタカナ、漢字（拡張Aも含む）
    # \u3400-\u4DBF（CJK統合漢字拡張A）は、稀に使われる漢字や人名・地名などの対応、将来的な拡張性を考慮して含めています。
    JAPANESE_CHARS = r"\u3040-\u309F\u30A0-\u30FF\u3400-\u4DBF\u4E00-\u9FFF"
    # 単語境界パターン: 英数字または日本語文字以外
    WORD_BOUNDARY_PATTERN = rf"[^\w{JAPANESE_CHARS}]"

    # 引用コメント文言ファイル（gitignore対象）。データ源は非公開スプレッドシートの quote_comments タブで、
    # ファイルがなければフォールバック文言が使われる（詳細は _load_quote_comments() を参照）
    QUOTE_COMMENTS_FILE = "data/quote_comments.tsv"

    # 通常投稿の絵文字ルール（docs/CHARACTER_PERSONA_SAMPLE.md「絵文字の使用ルール」）
    # 署名: 🐻 を文頭に1つ置く。それ以外に許可するのは 🥩/🍖 を合わせて1つまで（許可リスト方式、
    # 判定は nikune/emoji_rules.py）。違反は警告ログのみで自動削除はしない
    SIGNATURE_EMOJI = SIGNATURE_EMOJI

    def __init__(self, db_manager: Optional[DatabaseManager] = None):
        """
        コンテンツジェネレーターを初期化

        Args:
            db_manager: データベースマネージャー（Noneの場合は新規作成）
        """
        self.db_manager = db_manager or DatabaseManager()
        self.bot_name = BOT_NAME

        # NGワード正規表現パターンを初期化時にコンパイル（パフォーマンス最適化）
        try:
            self._ng_pattern: Optional[re.Pattern[str]] = self._compile_ng_pattern()
        except re.error as e:
            logger.error(f"❌ Failed to compile NG pattern (regex error): {e}")
            # フォールバック: Noneを使用（NGワード機能を無効化）
            self._ng_pattern = None
            logger.warning("⚠️ NG word filtering disabled due to pattern compilation failure")
        except ValueError as e:
            logger.error(f"❌ Failed to compile NG pattern (value error): {e}")
            # フォールバック: Noneを使用（NGワード機能を無効化）
            self._ng_pattern = None
            logger.warning("⚠️ NG word filtering disabled due to pattern compilation failure")

        # お肉キーワードは絵文字ルール（肉トピック判定）用に集合化しておく
        self._meat_keyword_set = frozenset(self.MEAT_KEYWORDS)
        # 大文字小文字を無視した照合用（食キーワードのマッチはre.IGNORECASEで行われるため、
        # マッチした元テキストの大文字小文字のままの部分文字列とここを比較することになる。
        # 例えば"BBQ"を含むMEAT_KEYWORDSに対し、原文が"bbq"だった場合でも肉トピックとして
        # 検出できるよう、比較は常にlower()した値同士で行う）
        self._meat_keyword_set_lower = frozenset(kw.lower() for kw in self.MEAT_KEYWORDS)

        # お肉＋食・レストランキーワードをレベル別にマージ（優先度別分類）
        self._combined_keywords_priority: Dict[str, Dict[str, Any]] = self._merge_keyword_priorities(
            self.MEAT_KEYWORDS_PRIORITY, self.FOOD_KEYWORDS_PRIORITY
        )

        # 食キーワード（お肉+食・レストラン）の正規表現パターンを事前コンパイル（パフォーマンス最適化v2）
        try:
            self._food_patterns: Dict[str, re.Pattern[str]] = self._compile_food_patterns()
            logger.info("✅ Food keyword patterns pre-compiled for better performance")
        except Exception as e:
            logger.error(f"❌ Failed to compile food patterns: {e}")
            self._food_patterns = {}
            logger.warning("⚠️ Using fallback string matching for food keywords")

        # 引用コメント文言を読み込み（ファイルがなければフォールバック）
        (
            self._specific_keyword_comments,
            self._high_priority_comments,
            self._medium_priority_comments,
            self._default_quote_comments,
        ) = self._load_quote_comments()

        logger.info(f"✅ {self.bot_name} Content generator initialized")

    @property
    def high_priority_score(self) -> int:
        """
        食（お肉＋食・レストラン統合）のHIGH優先度スコア

        呼び出し元（auto_quote_retweeter.py）が高優先度レート制限の閾値として参照する。
        MEAT_KEYWORDS_PRIORITYのみでなく、統合後の_combined_keywords_priorityを参照する
        ことで、お肉と食・レストランのHIGH優先度が将来的に異なる値になっても整合を保つ。
        """
        return int(self._combined_keywords_priority["HIGH"]["priority"])

    @property
    def all_food_keywords(self) -> List[str]:
        """
        食（お肉＋食・レストラン統合）の全キーワードをフラットなリストで返す

        呼び出し元（auto_quote_retweeter.py）が検索API（フォロー関係に依存しない
        候補探索）のクエリを組み立てる際に参照する。
        """
        return [kw for v in self._combined_keywords_priority.values() for kw in v["keywords"]]

    # 写真に肉が写っていたときに、本文のキーワードとして足す語
    PHOTO_MEAT_KEYWORD = "肉"

    @property
    def photo_dish_keywords(self) -> List[str]:
        """
        写真の判定で「何の料理か」の選択肢にするキーワード（肉料理＋専用コメントのある食べ物）

        「肉」「お肉」は料理名ではなく、肉の有無は別に聞くので含めない。
        """
        dishes = [kw for kw in self.MEAT_KEYWORDS if kw not in ("肉", "お肉")]
        dishes += [keyword for keyword, _ in self._specific_keyword_comments]
        return list(dict.fromkeys(dishes))

    def _compile_ng_pattern(self) -> Optional[re.Pattern[str]]:
        """
        NGワードの正規表現パターンを1つにまとめてコンパイル

        Returns:
            コンパイル済みの正規表現パターン（NGワード未設定時はNone）

        Raises:
            re.error: 正規表現のコンパイルに失敗した場合
            ValueError: NGキーワードが無効な場合
        """
        if not self.NG_KEYWORDS:
            # NGワードが未設定の場合はフィルタリングを無効化（Noneを返す）
            logger.info("NGキーワードが未設定のため、NGワードフィルタリングをスキップします")
            return None

        # NGワード本体をエスケープして'|'で連結（空文字列を除外）
        words = [re.escape(ng_word) for ng_word in self.NG_KEYWORDS if ng_word]
        if not words:
            return None

        # 前方・後方境界を含めたパターンを組み立て
        prefix = rf"(?:^|{self.WORD_BOUNDARY_PATTERN})"
        suffix = rf"(?:{self.WORD_BOUNDARY_PATTERN}|$)"
        pattern = f"{prefix}(?:{'|'.join(words)}){suffix}"

        compiled = re.compile(pattern)
        logger.debug(f"📋 Compiled unified NG word pattern with {len(self.NG_KEYWORDS)} keywords")
        return compiled

    @staticmethod
    def _merge_keyword_priorities(
        *priority_dicts: Dict[str, Dict[str, Any]],
    ) -> Dict[str, Dict[str, Any]]:
        """
        複数の優先度別キーワード辞書（MEAT_KEYWORDS_PRIORITY形式）をレベル単位でマージ

        同じレベル（HIGH/MEDIUM/LOW）のキーワードリストを結合・重複除去する。
        priorityは各辞書で共通の値を前提とし、最初に見つかった値を採用する。

        Args:
            *priority_dicts: マージ対象の優先度別キーワード辞書（複数可）

        Returns:
            マージ後の優先度別キーワード辞書
        """
        merged: Dict[str, Dict[str, Any]] = {}

        for priority_dict in priority_dicts:
            for level, data in priority_dict.items():
                if level not in merged:
                    merged[level] = {
                        "keywords": [],
                        "priority": data["priority"],
                        "description": data["description"],
                    }

                existing_keywords: list[str] = merged[level]["keywords"]
                for keyword in data["keywords"]:
                    if keyword not in existing_keywords:
                        existing_keywords.append(keyword)

        return merged

    def _compile_food_patterns(self) -> Dict[str, re.Pattern[str]]:
        """
        食キーワード（お肉＋食・レストラン）の正規表現パターンを優先度別に事前コンパイル

        Returns:
            優先度レベル別のコンパイル済み正規表現パターン辞書

        Raises:
            re.error: 正規表現のコンパイルに失敗した場合
        """
        compiled_patterns = {}

        for level, priority_data in self._combined_keywords_priority.items():
            keywords: list[str] = priority_data["keywords"]
            if not keywords:
                continue

            # キーワードをエスケープして'|'で連結（部分一致のため境界は不要）
            escaped_keywords = [re.escape(keyword) for keyword in keywords]
            pattern_str = "|".join(escaped_keywords)

            try:
                # re.IGNORECASE は日本語キーワードには効果がありませんが、
                # 英語キーワード（例: 'BBQ'）の大文字小文字を区別しないために付与しています。
                compiled_pattern = re.compile(pattern_str, re.IGNORECASE)
                compiled_patterns[level] = compiled_pattern
                logger.debug(f"📋 Compiled {level} priority pattern with {len(keywords)} keywords")
            except re.error as e:
                logger.error(f"❌ Failed to compile {level} priority pattern: {e}")
                # 個別パターンでエラーが発生しても他のレベルは続行

        return compiled_patterns

    def _load_quote_comments(
        self,
    ) -> "tuple[List[tuple[str, List[str]]], List[str], List[str], List[str]]":
        """
        引用コメント文言を読み込む

        data/quote_comments.tsv（gitignore対象）が存在すればそこから読み込み、存在しなければ
        最小限のフォールバック（クラス定数）を使用する。データ源は非公開スプレッドシートの
        quote_comments タブ（TSVで書き出して配置する）。

        ファイル形式（タブ区切り、ヘッダー行あり）: bucket, keyword, text
            - bucket: "specific" | "high" | "medium" | "default"
              または時間帯の一言 "time_morning" | "time_lunch" | "time_dinner" | "time_other"
              （時間帯の一言は self._time_phrases に入れる。行がない時間帯はコード側の文言を使う）
            - keyword: bucket="specific" の時のみ使用（マッチしたキーワードとの照合に使う）
            - text: コメント本文（絵文字は含めない。付与は _decorate_comment() が一元的に行う）

        Returns:
            (specific_keyword_comments, high_priority_comments,
             medium_priority_comments, default_quote_comments) のタプル
        """
        self._time_phrases: Dict[str, List[str]] = {}

        if not Path(self.QUOTE_COMMENTS_FILE).exists():
            logger.warning(
                f"⚠️ 引用コメントファイルが見つかりませんでした: {self.QUOTE_COMMENTS_FILE}。"
                "最小限のフォールバック文言を使用します。"
                "（非公開スプレッドシートの quote_comments タブをTSVで書き出して配置してください）"
            )
            return (
                list(self._FALLBACK_SPECIFIC_KEYWORD_COMMENTS),
                list(self._FALLBACK_HIGH_PRIORITY_COMMENTS),
                list(self._FALLBACK_MEDIUM_PRIORITY_COMMENTS),
                list(self._FALLBACK_DEFAULT_QUOTE_COMMENTS),
            )

        specific_map: Dict[str, List[str]] = {}
        high: List[str] = []
        medium: List[str] = []
        default: List[str] = []

        try:
            with open(self.QUOTE_COMMENTS_FILE, encoding="utf-8") as f:
                reader = csv.DictReader(f, delimiter="\t")
                for row in reader:
                    bucket = (row.get("bucket") or "").strip()
                    keyword = (row.get("keyword") or "").strip()
                    text = (row.get("text") or "").strip()
                    if not bucket or not text:
                        continue

                    if bucket == "specific" and keyword:
                        specific_map.setdefault(keyword, []).append(text)
                    elif bucket == "high":
                        high.append(text)
                    elif bucket == "medium":
                        medium.append(text)
                    elif bucket == "default":
                        default.append(text)
                    elif bucket in self.TIME_PHRASE_BUCKETS:
                        self._time_phrases.setdefault(bucket, []).append(text)

            specific = list(specific_map.items())

            # 空のバケットはフォールバックで補完（部分的にしか記入されていない場合の保険）
            if not specific:
                specific = list(self._FALLBACK_SPECIFIC_KEYWORD_COMMENTS)
            if not high:
                high = list(self._FALLBACK_HIGH_PRIORITY_COMMENTS)
            if not medium:
                medium = list(self._FALLBACK_MEDIUM_PRIORITY_COMMENTS)
            if not default:
                default = list(self._FALLBACK_DEFAULT_QUOTE_COMMENTS)

            logger.info(
                f"✅ 引用コメントを読み込みました: specific={len(specific)}, "
                f"high={len(high)}, medium={len(medium)}, default={len(default)}"
            )
            return specific, high, medium, default

        except Exception as e:
            logger.error(f"❌ Failed to load quote comments from {self.QUOTE_COMMENTS_FILE}: {e}")
            return (
                list(self._FALLBACK_SPECIFIC_KEYWORD_COMMENTS),
                list(self._FALLBACK_HIGH_PRIORITY_COMMENTS),
                list(self._FALLBACK_MEDIUM_PRIORITY_COMMENTS),
                list(self._FALLBACK_DEFAULT_QUOTE_COMMENTS),
            )

    def _decorate_comment(self, text: str, is_meat_topic: bool) -> str:
        """
        絵文字ルールを一元適用する

        🐻を署名として文頭に1つ付与し、肉トピックの時のみ🥩🍖のどちらか1つを末尾に添える。
        それ以外の装飾絵文字は付与しない（docs/CHARACTER_PERSONA_SAMPLE.md 絵文字ルール参照）。

        Args:
            text: 絵文字を含まない素のコメント本文
            is_meat_topic: マッチしたキーワードにお肉語彙が含まれるか

        Returns:
            絵文字ルール適用後のコメント文字列
        """
        prefix = "🐻 "
        suffix = f" {random.choice(('🥩', '🍖'))}" if is_meat_topic else ""
        return f"{prefix}{text}{suffix}"

    def generate_tweet_content(
        self, category: Optional[str] = None, tone: Optional[str] = None
    ) -> Optional[GeneratedTweetContent]:
        """
        ツイートコンテンツを生成

        注意: このメソッドはRedisへの使用履歴記録（テンプレートのクールダウン消費）を
        行わない。実際にツイート投稿が成功したことを確認した後、呼び出し元が
        record_tweet_usage()を呼んで記録すること。生成しただけで投稿に失敗した場合に
        クールダウンだけが消費されてロールバックできなくなる問題を避けるため。

        Args:
            category: カテゴリ（お肉、日常、季節等）
            tone: トーン（可愛い、元気、癒し等）

        Returns:
            生成されたツイート内容とテンプレートIDのペア（Noneの場合は生成失敗）
        """
        try:
            # 使用可能なテンプレートを取得
            template = self.db_manager.get_available_template(category, tone)

            if not template:
                logger.warning("⚠️ No available templates found")
                return None

            # テンプレートからツイート内容を生成
            tweet_content = self._process_template(template)

            if not tweet_content:
                logger.warning("⚠️ Failed to process template")
                return None

            template_id = int(template["id"])
            logger.info(f"🎲 Generated tweet content: Template ID={template_id}")
            return GeneratedTweetContent(text=tweet_content, template_id=template_id)

        except Exception as e:
            logger.error(f"❌ Failed to generate tweet content: {e}")
            return None

    def record_tweet_usage(self, template_id: int, tweet_text: str) -> None:
        """
        テンプレートの使用履歴（クールダウン）を記録する

        generate_tweet_content()は副作用を持たないため、実際にツイート投稿が
        成功したことを確認した呼び出し元がこのメソッドを呼んで記録する。

        Args:
            template_id: 使用したテンプレートのID（generate_tweet_content()の戻り値参照）
            tweet_text: 実際に投稿されたツイート内容
        """
        self.db_manager.record_tweet_usage(template_id, tweet_text)

    def _process_template(self, template: Dict[str, str]) -> Optional[str]:
        """
        テンプレートを処理してツイート内容を生成

        Args:
            template: テンプレート辞書

        Returns:
            処理されたツイート内容
        """
        try:
            base_template = template["template"]

            # 動的要素を追加
            processed_content = self._add_dynamic_elements(base_template)

            # 絵文字ルール: 署名🐻を文頭に保証し、装飾絵文字の混入は警告する
            processed_content = self._apply_signature(processed_content)

            # 文字数チェック（280文字以下に短縮）
            # 注意: textwrap.shorten()は単語境界で切り詰めるため、日本語（スペースなし）では
            # 期待通りに動作しない可能性がある。そのため、直接文字列を切り詰める方式を採用。
            # TODO: Twitterの文字数カウントは結合文字や絵文字を考慮した特殊なロジックを使用するため、
            # より正確な文字数制限を守るには twitter-text-parser ライブラリの使用を検討。
            if _safe_text_length(processed_content) > 280:
                logger.warning(f"Tweet too long ({_safe_text_length(processed_content)} chars), truncating...")
                # 277文字 + "..." = 280文字以内に収まるよう切り詰め
                # 注意: この方法はTwitterの正確な文字数カウント（結合文字・絵文字考慮）を反映していない
                processed_content = processed_content[:277] + "..."

            return processed_content

        except Exception as e:
            logger.error(f"❌ Failed to process template: {e}")
            return None

    def photo_tweet_text(self, text: str) -> str:
        """写真付きの独り言のセリフに署名🐻を付ける"""
        return self._apply_signature(text)

    def _apply_signature(self, content: str) -> str:
        """
        通常投稿に絵文字ルールを適用する

        文頭が🐻でなければ署名として付与する（テンプレート側の書き忘れを防ぐ）。
        その上で、許可リスト（文頭の署名🐻 1つ＋🥩/🍖を合わせて1つまで）の外にある絵文字、
        2つ目以降の🐻、2つ以上の肉系絵文字があれば警告ログを出す。自動削除はしない
        （テンプレート＝スプレッドシート側の誤りに気づけるようにするため）。

        Args:
            content: プレースホルダー置換後のツイート内容

        Returns:
            署名が文頭にあるツイート内容
        """
        signed = content if content.startswith(self.SIGNATURE_EMOJI) else f"{self.SIGNATURE_EMOJI} {content}"

        violations = find_emoji_rule_violations(signed)
        if violations:
            logger.warning(f"⚠️ 絵文字ルール違反のテンプレートです（ペルソナ違反）: {' / '.join(violations)}")

        return signed

    def _add_dynamic_elements(self, template: str) -> str:
        """
        テンプレートに動的要素を追加

        Args:
            template: ベーステンプレート

        Returns:
            動的要素が追加されたテンプレート
        """
        try:
            # 現在時刻の取得
            now = datetime.now()
            current_time = now.strftime("%H:%M")
            current_hour = now.hour

            # 時間帯に応じた挨拶
            if 5 <= current_hour < 12:
                greeting = "おはよう"
            elif 12 <= current_hour < 18:
                greeting = "こんにちは"
            else:
                greeting = "こんばんは"

            # 動的要素の置換
            dynamic_content = template

            # プレースホルダーの置換
            replacements = {
                "{time}": current_time,
                "{greeting}": greeting,
                "{hour}": str(current_hour),
                "{emoji}": self._get_random_emoji(),
                "{weather}": self._get_weather_emoji(),
            }

            for placeholder, value in replacements.items():
                dynamic_content = dynamic_content.replace(placeholder, value)

            return dynamic_content

        except Exception as e:
            logger.error(f"❌ Failed to add dynamic elements: {e}")
            return template

    def _get_random_emoji(self) -> str:
        """ランダムな絵文字を取得（ペルソナの絵文字ルール準拠: 🐻の署名用途と肉系絵文字のみ）"""
        emojis = ["🐻", "🍖", "🥩"]
        return random.choice(emojis)

    def _get_weather_emoji(self) -> str:
        """天気に応じた絵文字を取得（簡易版）"""
        # 実際の天気APIと連携する場合はここを拡張
        weather_emojis = ["☀️", "⛅", "🌧️", "❄️", "🌈"]
        return random.choice(weather_emojis)

    def get_content_stats(self) -> Dict[str, str]:
        """
        コンテンツ生成統計を取得

        Returns:
            統計情報
        """
        try:
            # 全テンプレートを取得
            all_templates = self.db_manager.get_templates(active_only=True)

            # カテゴリ別統計
            category_stats: Dict[str, str] = {}
            tone_stats: Dict[str, str] = {}

            for template in all_templates:
                category = template["category"]
                tone = template["tone"]

                # カテゴリ統計
                if category not in category_stats:
                    category_stats[category] = "0"
                category_stats[category] = str(int(category_stats[category]) + 1)

                # トーン統計
                if tone not in tone_stats:
                    tone_stats[tone] = "0"
                tone_stats[tone] = str(int(tone_stats[tone]) + 1)

            stats = {
                "total_templates": str(len(all_templates)),
                "categories": str(category_stats),
                "tones": str(tone_stats),
                "generated_at": datetime.now().isoformat(),
            }

            logger.info(f"📊 Content stats retrieved: {len(all_templates)} templates")
            return stats

        except Exception as e:
            logger.error(f"❌ Failed to get content stats: {e}")
            return {"error": str(e)}

    def add_sample_templates(self) -> int:
        """サンプルテンプレートを追加（テスト用）"""
        try:
            sample_templates = [
                {
                    "category": "お肉",
                    "tone": "可愛い",
                    "template": "🐻 {greeting}！今日のお肉は最高だよ〜 {emoji}",
                },
                {
                    "category": "お肉",
                    "tone": "元気",
                    "template": "🍖 お肉パワーで今日も頑張るぞ！{time}だよ〜",
                },
                {
                    "category": "お肉",
                    "tone": "癒し",
                    "template": "🥩 お肉を食べると心が温かくなるね {emoji} {greeting}",
                },
                {
                    "category": "日常",
                    "tone": "可愛い",
                    "template": "🐻 {greeting}！今日も{emoji}で頑張ろうね",
                },
                {
                    "category": "季節",
                    "tone": "元気",
                    "template": "✨ {weather}の日はお肉が美味しいね！{time}だよ〜",
                },
            ]

            added_count = 0
            for template_data in sample_templates:
                try:
                    template_id = self.db_manager.add_template(
                        template_data["category"],
                        template_data["tone"],
                        template_data["template"],
                    )
                    added_count += 1
                    logger.info(f"✅ Sample template added: ID={template_id}")
                except Exception as e:
                    logger.warning(f"⚠️ Failed to add sample template: {e}")

            logger.info(f"🎉 Added {added_count} sample templates")
            return added_count

        except Exception as e:
            logger.error(f"❌ Failed to add sample templates: {e}")
            return 0

    def close(self) -> None:
        """リソースを解放"""
        try:
            if self.db_manager:
                self.db_manager.close()
            logger.info("✅ Content generator closed")
        except Exception as e:
            logger.error(f"❌ Error closing content generator: {e}")

    def __enter__(self) -> "ContentGenerator":
        """コンテキストマネージャー用"""
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """コンテキストマネージャー用"""
        self.close()

    def is_meat_related_tweet(self, text: str) -> bool:
        """
        お肉関連ツイートかどうか判定する。

        仕様:
            - まずNGワードフィルタリング（事前コンパイル済み正規表現パターン）を先に実行し、NGワードが含まれていればFalseを返す。
            - NGワードに該当しない場合、「お肉」関連キーワード（self.MEAT_KEYWORDS）を部分一致で検出する。
                - 部分一致とする理由は、「焼肉」「肉まん」「お肉」など「肉」を含む複合語も検出したいため。
                - NGワードと異なり単語境界は考慮しない。
            - MEAT_KEYWORDSが大幅に増加した場合は、パフォーマンスのため正規表現パターンの事前コンパイルを検討すること。

        Args:
            text (str): 判定対象のツイート本文

        Returns:
            bool: お肉関連ツイートの場合True、そうでなければFalse
        """
        try:
            # NGワードチェック
            if self._ng_pattern and self._ng_pattern.search(text):
                logger.debug(f"🚫 NGワード検出 in '{text[:50]}...'")
                return False

            # お肉キーワード部分一致チェック
            return any(keyword in text for keyword in self.MEAT_KEYWORDS)

        except Exception as e:
            logger.error(f"❌ Error checking meat keywords: {e}")
            return False

    def is_food_related_tweet(self, text: str) -> bool:
        """
        食関連（お肉＋食・レストラン全般）ツイートかどうか判定する。

        is_meat_related_tweet()の一般化版。判定ロジックはお肉限定版と同様だが、
        事前コンパイル済みの正規表現パターン（self._food_patterns）を使う点が異なる
        （get_food_keyword_score()と同じ最適化を流用し、キーワード増加時のスキャン
        コストを抑える）。

        Args:
            text (str): 判定対象のツイート本文

        Returns:
            bool: 食関連ツイートの場合True、そうでなければFalse
        """
        try:
            # NGワードチェック
            if self._ng_pattern and self._ng_pattern.search(text):
                logger.debug(f"🚫 NGワード検出 in '{text[:50]}...'")
                return False

            # 事前コンパイル済み正規表現を使用（パフォーマンス向上）
            if self._food_patterns:
                return any(pattern.search(text) for pattern in self._food_patterns.values())

            # フォールバック版: パターンのコンパイルに失敗している場合のみ文字列検索
            all_food_keywords = [kw for v in self._combined_keywords_priority.values() for kw in v["keywords"]]
            return any(keyword in text for keyword in all_food_keywords)

        except Exception as e:
            logger.error(f"❌ Error checking food keywords: {e}")
            return False

    def _is_meat_keyword(self, keyword: str) -> bool:
        """お肉のキーワードか（大文字小文字は区別しない）"""
        return keyword.lower() in self._meat_keyword_set_lower

    def get_food_keyword_score(
        self, text: str, extra_keywords: Optional[List[str]] = None, exclude_meat: bool = False
    ) -> Dict[str, Any]:
        """
        食関連（お肉＋食・レストラン全般）ツイートの優先度スコアを計算（正規表現最適化版）

        Args:
            text (str): 判定対象のツイート本文
            extra_keywords: 本文以外から分かったキーワード（写真に写っていた料理など）。
                本文に書かれていたのと同じ扱いでスコアに加える
            exclude_meat: True にすると肉のキーワードを数えない（肉が入っていても主役ではないと
                判定された投稿用。「焼肉のタレ」の「焼肉」や具の「牛肉」で肉の話題・肉のセリフにしないため）

        Returns:
            Dict[str, Any]: スコア情報を含む辞書
                - is_food_related: bool - 食関連かどうか
                - score: int - 優先度スコア（0-3、3が最高）
                - matched_keywords: List[str] - マッチしたキーワードリスト
                - highest_priority_level: str - 最高優先度レベル
                - is_meat_topic: bool - マッチしたキーワードにお肉語彙が含まれるか（絵文字ルール判定用）
        """
        try:
            if extra_keywords:
                text = text + "\n" + " ".join(extra_keywords)

            # NGワードチェック（事前コンパイル済み正規表現使用）
            if self._ng_pattern and self._ng_pattern.search(text):
                logger.debug(f"🚫 NGワード検出 in '{text[:50]}...'")
                return {
                    "is_food_related": False,
                    "score": 0,
                    "matched_keywords": [],
                    "highest_priority_level": "NONE",
                    "ng_word_detected": True,
                    "is_meat_topic": False,
                }

            matched_keywords = []
            max_priority = 0
            highest_priority_level = "NONE"

            # 事前コンパイル済み正規表現を使用（パフォーマンス向上）
            if self._food_patterns:
                # 最適化版: 正規表現パターンマッチング
                for level, pattern in self._food_patterns.items():
                    matches = [m for m in pattern.findall(text) if not (exclude_meat and self._is_meat_keyword(m))]
                    if matches:
                        priority_data = self._combined_keywords_priority[level]
                        priority = int(priority_data["priority"])
                        matched_keywords.extend(matches)

                        if priority > max_priority:
                            max_priority = priority
                            highest_priority_level = level
            else:
                # フォールバック版: 文字列検索
                logger.debug("🔄 Using fallback string matching for food keywords")
                for level, priority_data in self._combined_keywords_priority.items():
                    keywords: list[str] = priority_data["keywords"]
                    level_priority: int = priority_data["priority"]

                    for keyword in keywords:
                        if keyword in text and not (exclude_meat and self._is_meat_keyword(keyword)):
                            matched_keywords.append(keyword)
                            if level_priority > max_priority:
                                max_priority = level_priority
                                highest_priority_level = level

            is_food_related = len(matched_keywords) > 0
            deduped_keywords = list(set(matched_keywords))
            # マッチしたキーワードはre.IGNORECASEマッチのため原文の大文字小文字のまま
            # （例: "bbq"）になっている。MEAT_KEYWORDS側の表記（例: "BBQ"）と大文字小文字を
            # 無視して比較する。
            is_meat_topic = any(self._is_meat_keyword(keyword) for keyword in deduped_keywords)

            if is_food_related:
                logger.debug(
                    f"🍽️ Food keywords detected: {matched_keywords} "
                    f"(Priority: {highest_priority_level}, Score: {max_priority}, Meat topic: {is_meat_topic})"
                )

            return {
                "is_food_related": is_food_related,
                "score": max_priority,
                "matched_keywords": deduped_keywords,  # 重複除去
                "highest_priority_level": highest_priority_level,
                "ng_word_detected": False,
                "is_meat_topic": is_meat_topic,
            }

        except Exception as e:
            logger.error(f"❌ Error calculating food keyword score: {e}")
            return {
                "is_food_related": False,
                "score": 0,
                "matched_keywords": [],
                "highest_priority_level": "NONE",
                "ng_word_detected": False,
                "is_meat_topic": False,
            }

    def generate_quote_comment(
        self,
        original_tweet_text: str,
        posted_at: Optional[datetime] = None,
        extra_keywords: Optional[List[str]] = None,
        use_dedicated: bool = True,
        exclude_meat: bool = False,
        meal: Optional[str] = None,
        light: Optional[str] = None,
    ) -> str:
        """食関連ツイート用のコメント生成（優先度対応版）

        Args:
            posted_at: 元ツイートの投稿時刻（タイムゾーン付き）。時間帯の一言はこの時刻で決める
                （夜の投稿に朝のあいさつを付けないため）。省略時は現在時刻を使う
            extra_keywords: 本文以外から分かったキーワード（写真に写っていた料理など）
            use_dedicated: False にすると専用コメントを使わず、汎用の文言から選ぶ
                （専用コメントが投稿の内容と食い違ったときの選び直し用）
            exclude_meat: True にすると肉のキーワードを数えずに選ぶ（get_food_keyword_score と同じ）
            meal: 写真の判定（Claude）で分かった食事の種類。省略時は本文の言葉から決める（detect_meal）
            light: 写真の判定で分かった昼か夜か。時間帯の一言は、この2つのどちらかが投稿時刻と合うときだけ付ける
                （_time_bucket_for を参照）
        """
        try:
            # キーワードの優先度スコアを取得
            score_info = self.get_food_keyword_score(original_tweet_text, extra_keywords, exclude_meat)

            if not score_info["is_food_related"]:
                logger.warning("⚠️ Trying to generate comment for non-food-related tweet")
                return self._decorate_comment("肉ね！", is_meat_topic=True)  # フォールバック

            # 優先度レベルに基づいてコメント選択（絵文字を含まない素のテキスト）
            base_comment, is_dedicated = self._select_quote_line(
                score_info["highest_priority_level"],
                score_info["matched_keywords"] if use_dedicated else [],
                score_info["is_meat_topic"],
            )

            # 時間帯に応じた追加コメント。専用コメントと疑問形のセリフには付けない
            # （それだけで落ちているセリフに一言が重なり、語尾が2つ3つ並んでいたため）
            if is_dedicated or base_comment.rstrip().endswith(("？", "?")):
                time_comment = ""
            else:
                # astimezone()で実行環境のローカル時刻（本番はJST）に直す
                hour = posted_at.astimezone().hour if posted_at is not None else datetime.now().hour
                bucket = self._time_bucket_for(hour, meal or self.detect_meal(original_tweet_text), light)
                time_comment = self._get_time_based_comment(bucket, score_info["score"]) if bucket else ""

            # 絵文字ルールを一元適用（🐻署名＋肉トピック時のみ🥩🍖）
            final_comment = self._decorate_comment(base_comment + time_comment, score_info["is_meat_topic"])

            logger.info(f"✅ Generated quote comment: {final_comment}")
            logger.info(f"📝 Priority: {score_info['highest_priority_level']} (Score: {score_info['score']})")
            logger.info(f"📝 Keywords: {score_info['matched_keywords']}")
            logger.info(f"📝 Based on: {original_tweet_text[:50]}...")
            return final_comment

        except Exception as e:
            logger.error(f"❌ Error generating quote comment: {e}")
            return self._decorate_comment("肉ね！", is_meat_topic=True)  # フォールバック

    # 直近この件数の引用RTに付けたセリフは避けて選ぶ（1日1回・当選率75%なら2週間弱ぶん）
    RECENT_QUOTE_COMMENTS_TO_AVOID = 10

    def _select_quote_line(
        self, priority_level: str, matched_keywords: List[str], is_meat_topic: bool
    ) -> Tuple[str, bool]:
        """
        キーワードと優先度からセリフを選び、（絵文字を含まない素のテキスト, 専用コメントか）を返す

        専用コメントがあれば優先度より先に使う（HIGH優先度キーワードの多くは専用コメントの対象でもあるため、
        先に判定しないと専用コメントが選ばれなくなる）。直近の引用RTで使ったセリフは避ける:

            1. まだ使っていない専用コメント
            2. 専用コメントが全部使ったばかりなら、肉の話題のときは汎用の文言
               （汎用の文言は肉のセリフなので、寿司などの肉以外の話題では使わない）
            3. それも全部使ったばかりなら、その中でいちばん前に使ったもの

        絵文字の付与は行わない。呼び出し元（generate_quote_comment）が
        _decorate_comment() で一元的に絵文字ルールを適用する。
        """
        recent = list(self.db_manager.get_recent_quote_comments(self.RECENT_QUOTE_COMMENTS_TO_AVOID))

        dedicated = self._dedicated_quote_comments(matched_keywords)
        if dedicated:
            unused = [line for line in dedicated if self._last_used(line, recent) is None]
            if unused:
                return random.choice(unused), True
            if not is_meat_topic:
                return self._least_recently_used(dedicated, recent), True
            logger.info("🧹 Dedicated comments were all used recently, using a generic one")

        generic = {"HIGH": self._high_priority_comments, "MEDIUM": self._medium_priority_comments}.get(
            priority_level, self._default_quote_comments
        )
        unused = [line for line in generic if self._last_used(line, recent) is None]
        return (random.choice(unused) if unused else self._least_recently_used(generic, recent)), False

    def has_unused_dedicated_comment(self, matched_keywords: List[str]) -> bool:
        """マッチしたキーワードに、直近の引用RTでまだ使っていない専用コメントがあるか

        ない投稿では、肉の話題なら汎用の文言（「肉ね！」など）を選ぶことになる（_select_quote_line）。
        呼び出し側は、その代わりに投稿に合わせたセリフを書かせるかどうかの判断に使う。
        """
        dedicated = self._dedicated_quote_comments(matched_keywords)
        if not dedicated:
            return False
        recent = list(self.db_manager.get_recent_quote_comments(self.RECENT_QUOTE_COMMENTS_TO_AVOID))
        return any(self._last_used(line, recent) is None for line in dedicated)

    @staticmethod
    def _last_used(line: str, recent: List[str]) -> Optional[int]:
        """セリフを何件前の引用RTで使ったか（0が直近）。recent になければ None

        recent は投稿したままの文（🐻署名・時間帯の一言・🥩🍖付き）なので、署名を外した先頭で比べる。
        「肉ね！ ウフッ」のように同じ言葉で始まるセリフを使ったときも、「肉ね！」を使ったものとして扱う。
        """
        for index, comment in enumerate(recent):
            body = comment.removeprefix(SIGNATURE_EMOJI).strip()
            if body == line or body.startswith(f"{line} "):
                return index
        return None

    def _least_recently_used(self, lines: List[str], recent: List[str]) -> str:
        """いちばん前に使ったセリフを返す"""
        return max(lines, key=lambda line: self._last_used(line, recent) or 0)

    def _dedicated_quote_comments(self, matched_keywords: List[str]) -> List[str]:
        """マッチしたキーワードに対する専用コメント（なければ空リスト）"""
        for keyword, comments in self._specific_keyword_comments:
            if keyword in matched_keywords:
                return comments
        return []

    # 書かせたセリフ（絵文字を付ける前）の最大文字数。プロンプトでは全角30文字までと伝え、少し余裕を持たせる
    MAX_WRITTEN_COMMENT_LENGTH = 40
    # 手本として渡すセリフの最大本数
    MAX_QUOTE_COMMENT_EXAMPLES = 15

    def quote_comment_examples(self) -> List[str]:
        """セリフを書かせるときに口調の手本として渡す、テンプレートのセリフ（絵文字なし、最大15本）"""
        texts: List[str] = []
        for _, comments in self._specific_keyword_comments:
            texts.extend(comments)
        texts.extend(self._high_priority_comments + self._medium_priority_comments + self._default_quote_comments)
        unique = list(dict.fromkeys(text for text in texts if text))
        if len(unique) <= self.MAX_QUOTE_COMMENT_EXAMPLES:
            return unique
        return random.sample(unique, self.MAX_QUOTE_COMMENT_EXAMPLES)

    def recent_quote_lines(self) -> List[str]:
        """直近の引用RTで付けたセリフを、絵文字を外して新しい順に返す（書かせるときに重なりを避けさせるため）"""
        lines = []
        for comment in self.db_manager.get_recent_quote_comments(self.RECENT_QUOTE_COMMENTS_TO_AVOID):
            for emoji in (SIGNATURE_EMOJI, *MEAT_EMOJIS):
                comment = comment.replace(emoji, "")
            if comment.strip():
                lines.append(comment.strip())
        return lines

    def written_quote_comment_problem(self, text: str) -> Optional[str]:
        """書かせたセリフに使えない理由があれば返す（使えるなら None）

        プロンプトで頼んだ形（1行・短い・絵文字やURLなし）になっているかと、NGワードを確かめる。
        """
        if not text.strip():
            return "empty"
        if "\n" in text or "\r" in text:
            return "multiple lines"
        if len(text) > self.MAX_WRITTEN_COMMENT_LENGTH:
            return f"longer than {self.MAX_WRITTEN_COMMENT_LENGTH} characters"
        if re.search(r"https?://|[@＠#＃]", text):
            return "contains a URL, mention, or hashtag"
        if extract_emojis(text):
            return "contains emoji"
        if self._ng_pattern and self._ng_pattern.search(text):
            return "contains an NG word"
        return None

    def decorate_quote_comment(self, text: str, is_meat_topic: bool) -> str:
        """書かせたセリフに、テンプレートのセリフと同じ絵文字ルール（🐻署名＋肉の話題なら🥩🍖）を付ける"""
        return self._decorate_comment(text, is_meat_topic)

    def has_dedicated_quote_comment(self, matched_keywords: List[str]) -> bool:
        """マッチしたキーワードのどれかに専用コメントがあるか

        専用コメントがない食べ物には汎用の文言（「肉ね！」など）しか付けられない。
        肉の話題でなければ的外れになるので、引用するかどうかの判断に使う。
        """
        return bool(self._dedicated_quote_comments(matched_keywords))

    def detect_meal(self, text: str) -> Optional[str]:
        """本文の言葉から、何の食事の話か（MEAL_MORNING / MEAL_LUNCH / MEAL_DINNER）を返す

        どの言葉もない本文と、2種類以上の言葉がある本文は None（分からない）。
        """
        found = [meal for meal, words in self.MEAL_KEYWORDS.items() if any(word in text for word in words)]
        return found[0] if len(found) == 1 else None

    def _time_bucket(self, current_hour: int) -> str:
        """時刻から時間帯の一言の bucket を返す"""
        if self.MORNING_START <= current_hour < self.MORNING_END:
            return "time_morning"
        if self.LUNCH_START <= current_hour < self.LUNCH_END:
            return "time_lunch"
        if self.DINNER_START <= current_hour < self.DINNER_END:
            return "time_dinner"
        return "time_other"

    def _time_bucket_for(self, current_hour: int, meal: Optional[str], light: Optional[str]) -> Optional[str]:
        """時間帯の一言の bucket を決める。投稿の中身と時刻が合うと分かったときだけ返す（それ以外は None）

        1. 本文から食事の種類が分かれば、それが投稿時刻の時間帯と同じときだけ付ける
           （18時台に投稿されたランチの話に「夜ごはん」の一言を付けたことがあった）
        2. 食事の種類が分からず写真の明るさが分かれば、投稿時刻の時間帯と矛盾しないときだけ付ける
        3. どちらも分からなければ付けない
           （前の日の食べ過ぎを振り返る朝の投稿に「朝から幸せね〜」を付けたことがあった）
        """
        bucket = self._time_bucket(current_hour)
        if meal in self._MEAL_BUCKETS:
            matched = self._MEAL_BUCKETS[meal] == bucket
        elif light in self._LIGHT_BUCKETS:
            matched = bucket in self._LIGHT_BUCKETS[light]
        else:
            matched = False
        if not matched:
            logger.info(f"🕒 Time phrase skipped: meal={meal} light={light} posted={bucket}")
            return None
        return bucket

    def _get_time_based_comment(self, bucket: str, priority_score: int) -> str:
        """時間帯の bucket と優先度に基づいて追加コメントを生成（絵文字を含まない素のテキスト）

        quote_comments.tsv に時間帯の一言（bucket が time_morning など）があればその中から選び、
        なければここに書いてある文言を使う。
        """
        try:
            base_time_comment = {
                "time_morning": " 朝から幸せね〜",
                "time_lunch": " お昼にちょうどいいわね！",
                "time_dinner": " 夜ご飯が楽しみだ！",
            }.get(bucket, "")
            if bucket == "time_other":
                # 夜間や早朝の場合、優先度が高ければ特別コメント
                if priority_score >= 3:
                    base_time_comment = " 特別ね〜！"
                elif priority_score >= 2:
                    base_time_comment = " たまらないわね！"

            phrases = self._time_phrases.get(bucket)
            if phrases:
                return " " + random.choice(phrases)

            return base_time_comment

        except Exception as e:
            logger.error(f"❌ Error generating time-based comment: {e}")
            return ""


# テスト用関数
def test_content_generator() -> None:
    """コンテンツジェネレーターのテスト実行"""
    print(f"🐻 {BOT_NAME} Content generator test starting...")

    try:
        with ContentGenerator() as generator:
            # サンプルテンプレートを追加
            added_count = generator.add_sample_templates()
            print(f"✅ Added {added_count} sample templates")

            # コンテンツ生成テスト
            for i in range(3):
                generated = generator.generate_tweet_content()
                if generated:
                    print(f"✅ Generated content {i+1}: {generated.text}")
                    # 実際に投稿したことにして使用履歴を記録（テスト用）
                    generator.record_tweet_usage(generated.template_id, generated.text)
                else:
                    print(f"❌ Failed to generate content {i+1}")

            # カテゴリ指定テスト
            meat_generated = generator.generate_tweet_content(category="お肉")
            if meat_generated:
                print(f"✅ Generated meat content: {meat_generated.text}")
                generator.record_tweet_usage(meat_generated.template_id, meat_generated.text)

            # 統計情報取得
            stats = generator.get_content_stats()
            print(f"✅ Content stats: {stats}")

            print("🎉 Content generator test completed successfully!")

    except Exception as e:
        print(f"❌ Content generator test failed: {e}")


if __name__ == "__main__":
    test_content_generator()
