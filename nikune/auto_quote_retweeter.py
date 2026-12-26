"""
nikune bot auto quote retweeter
フォロー中ユーザーの食関連（お肉＋食・レストラン全般）ツイートを自動でコメント付きリツイート
"""

import logging
import random
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from config.settings import (
    BOT_NAME,
    COMMENT_CHECK_MAX_PER_RUN,
    MEAT_FOCUS_CHECK_MAX_PER_RUN,
    PHOTO_CHECK_MAX_PER_RUN,
    QUOTE_RETWEET_HIGH_PRIORITY_LIMIT,
    QUOTE_RETWEET_MAX_PER_HOUR,
    QUOTE_RETWEET_MAX_TWEET_AGE_HOURS,
    QUOTE_RETWEET_MIN_INTERVAL_MINUTES,
    QUOTE_RETWEET_MIN_PRIORITY_SCORE,
    QUOTE_RETWEET_SAME_AUTHOR_COOLDOWN_DAYS,
)
from nikune import post_safety
from nikune.content_generator import ContentGenerator
from nikune.database import DatabaseManager
from nikune.jev_checker import JevChecker
from nikune.meat_focus import judge_meat_focus
from nikune.photo_checker import PhotoChecker
from nikune.quote_safety import evaluate_quote_candidate
from nikune.twitter_client import TwitterClient

# 定数定義
MAX_PROCESSED_TWEETS = 1000  # 処理済みツイートの最大追跡数
CLEANUP_WARNING_THRESHOLD = 0.9  # クリーンアップ警告の閾値

# Twitter API Rate Limit対策
API_RETRY_DELAY_SECONDS = 60  # API エラー後の待機時間（秒）
MAX_TIMELINE_FETCH_RETRIES = 2  # タイムライン取得の最大リトライ回数
API_BACKOFF_MULTIPLIER = 2  # バックオフ倍率（指数的バックオフ）

# 料理の写真がある肉の話題で、まだ使っていない専用コメントがないとき、汎用の文言の代わりにセリフを書かせる確率。
# 残りは汎用の文言（「肉ね！」など）のまま。短い返しもキャラクターの味なので、すべては置き換えない
WRITE_INSTEAD_OF_GENERIC_CHANCE = 2 / 3

# ログ設定
logger = logging.getLogger(__name__)


class AutoQuoteRetweeter:
    """
    自動コメント付きリツイート機能

    フォロー中ユーザーの食関連（お肉＋食・レストラン全般）ツイートを自動検出し、
    ペルソナに沿ったコメント付きで引用リツイートする機能を提供します。

    引用RTの履歴:
        - 本番はcronで毎回別プロセスとして起動するため、メモリ上の状態は実行ごとに失われる
        - そのため投稿した引用RTはSQLiteの quote_history に記録し、実行のたびに読み込んで
          「同じツイートを再度引用しない」「実行をまたいでもレート制限を守る」ようにしている
        - メモリ上の processed_tweets は、Jevでスキップした候補など同じプロセス内での再評価を防ぐためのもの
    """

    def __init__(
        self,
        db_manager: DatabaseManager,
        dry_run: bool = False,
        jev_checker: Optional[JevChecker] = None,
        photo_checker: Optional[PhotoChecker] = None,
    ) -> None:
        """自動Quote Retweeterを初期化

        Args:
            jev_checker: 引用前の安全判定に使う Jev クライアント。省略時は設定（TYPESAFE_API_KEY）から生成し、
                キー未設定なら判定なしで従来どおり動作する。dry_run でもキーがあれば Jev は実際に呼ぶ
                （読み取りのみ・安価で、ドライランで判定結果を確認できるようにするため）
            photo_checker: 候補の写真を見る Claude クライアント。省略時は設定（ANTHROPIC_API_KEY）から生成し、
                キー未設定なら写真は見ず、本文だけで判定する
        """
        self.db_manager = db_manager
        self.dry_run = dry_run
        self.jev_checker = jev_checker if jev_checker is not None else JevChecker.from_settings()
        self.photo_checker = photo_checker if photo_checker is not None else PhotoChecker.from_settings()
        # 料理の写真がない投稿にセリフを書かせるときに渡す本番ペルソナ（gitignore 対象）。
        # ファイルがない環境では書かせず、従来どおりテンプレートから選ぶ
        self.persona = post_safety.load_persona(post_safety.PERSONA_FILE)
        self.twitter_client = TwitterClient(dry_run=dry_run)
        self.content_generator = ContentGenerator(db_manager)
        self.bot_name = BOT_NAME

        # 処理済みツイートを追跡（同じプロセス内での重複防止）
        # OrderedDictで順序保持とO(1)検索を両立、サイズ管理も自動化
        # 実行をまたいだ重複防止はクラスdocstringの「引用RTの履歴」を参照
        self.processed_tweets: OrderedDict[str, datetime] = OrderedDict()
        self._processed_tweets_lock = threading.Lock()  # スレッドセーフティ確保

        # レート制限管理（設定から取得）
        self.last_quote_time: Optional[datetime] = None
        self.min_interval_minutes = QUOTE_RETWEET_MIN_INTERVAL_MINUTES
        self.max_quotes_per_hour = QUOTE_RETWEET_MAX_PER_HOUR
        self.quotes_in_last_hour: List[datetime] = []
        self.max_tweet_age = timedelta(hours=QUOTE_RETWEET_MAX_TWEET_AGE_HOURS)
        self.same_author_cooldown = timedelta(days=QUOTE_RETWEET_SAME_AUTHOR_COOLDOWN_DAYS)

        # 優先度システム設定
        self.min_priority_score = QUOTE_RETWEET_MIN_PRIORITY_SCORE
        self.high_priority_limit = QUOTE_RETWEET_HIGH_PRIORITY_LIMIT
        self.high_priority_quotes_in_hour: List[datetime] = []
        # HIGH優先度のスコア値を取得（お肉＋食・レストラン統合後の優先度から動的に取得）
        self.high_priority_score = self.content_generator.high_priority_score

        # 自分のユーザーIDをキャッシュ（遅延初期化でRate Limit対策）
        self.my_user_id: Optional[str] = None
        self._user_id_fetch_attempted: bool = False

        # 警告ログ制御フラグ（繰り返し出力防止）
        self._warning_logged: bool = False

        logger.info(f"✅ {self.bot_name} Auto Quote Retweeter initialized")
        logger.info(f"📊 Rate limits: {self.min_interval_minutes}min interval, {self.max_quotes_per_hour}/hour max")

    def _cache_my_user_id(self) -> Optional[str]:
        """初期化時に自分のユーザーIDを取得してキャッシュ"""
        try:
            if self.twitter_client.client is None:
                logger.warning("⚠️ Twitter client not available for user ID caching")
                return None

            # OAuth 1.0a のアクセストークンは「ユーザーID-ランダムな文字列」の形なので、そこから取り出す
            # （get_me() は User の読み取りとして課金されるため。tweepy も同じ方法で自分のIDを出している）
            access_token = getattr(self.twitter_client.client, "access_token", None)
            if isinstance(access_token, str):
                token_user_id = access_token.partition("-")[0]
                if token_user_id.isdigit():
                    logger.info(f"📋 Cached user ID: {token_user_id} (from access token)")
                    return token_user_id

            # アクセストークンの形が想定と違うときだけ get_me() で聞く
            # Rate Limit対策: get_me()が失敗してもシステムは動作するよう設計
            me = self.twitter_client.client.get_me()
            if me and me.data:
                if hasattr(me.data, "id"):
                    user_id = me.data.id
                elif isinstance(me.data, dict):
                    user_id = me.data.get("id")
                else:
                    user_id = None

                if user_id is not None:
                    user_id = str(user_id)
                    logger.info(f"📋 Cached user ID: {user_id}")
                    return user_id
                else:
                    logger.warning("⚠️ User ID not found in response data")
                    return None
            return None
        except Exception as e:
            # Rate Limitエラーなどが発生した場合も警告のみで続行
            logger.warning(f"⚠️ Failed to cache user ID (possibly rate limited): {e}")
            logger.info("📝 System will continue without user ID caching (自分のツイート除外は無効化)")
            return None

    def check_and_quote_tweets(self) -> Dict[str, Any]:
        """
        タイムラインをチェックして食関連（お肉＋食・レストラン全般）ツイートをQuote Retweet

        Returns:
            実行結果の辞書
        """
        try:
            results: Dict[str, Any] = {
                "success": False,
                "checked_tweets": 0,
                "food_related_found": 0,
                "quote_posted": 0,
                "skipped_rate_limit": 0,
                "skipped_too_old": 0,
                "skipped_retweet": 0,
                "skipped_recent_author": 0,
                "skipped_search_no_photo": 0,
                "skipped_search_not_meat_main": 0,
                "skipped_no_fitting_comment": 0,
                "skipped_non_meat_without_food_photo": 0,
                "skipped_comment_mismatch": 0,
                "written_comments": 0,
                "written_comment_rejected": 0,
                "comment_checks": 0,
                "comment_check_unavailable": 0,
                "photo_checked": 0,
                "photo_unavailable": 0,
                "meat_focus_checked": 0,
                "meat_focus_unavailable": 0,
                "not_meat_main": 0,
                "skipped_by_jev": 0,
                "jev_unavailable": 0,
                "errors": [],
            }

            # 前回までの実行で投稿した引用RTをレート制限の状態に反映してからチェックする
            self._restore_rate_limit_state()
            if not self._can_quote_now():
                logger.info("⏰ Rate limit: skipping quote retweet check")
                results["skipped_rate_limit"] = 1
                results["success"] = True
                return results

            # タイムライン取得（ドライラン時はモックデータ使用）
            search_tweet_ids: set[Any] = set()  # 検索APIから来た候補（ログで出どころを区別するため）
            if self.dry_run:
                timeline_tweets = self._get_mock_timeline()
                logger.info("🎭 Using mock timeline data for dry run")
            else:
                # フォロー中タイムライン＋検索APIのハイブリッド探索
                # （フォロー数が少なくても、検索APIがフォロー関係に依存せず候補を補完する）
                fetched_tweets = self._fetch_timeline_with_retry() or []
                if not fetched_tweets:
                    results["errors"].append("Timeline fetch failed or empty after retries")

                # フォロー外の人は「写真付きで、Jev が肉が主役と判定した投稿」しか引用しないため、
                # Jev のキーがなければ検索しない（読み取り費用だけかかって引用できる候補がない）
                search_tweets = self._fetch_search_candidates() if self.jev_checker.enabled else []
                timeline_tweets = fetched_tweets + search_tweets
                search_tweet_ids = {tweet.id for tweet in search_tweets}

            if not timeline_tweets:
                logger.info("📭 No tweets found in timeline")
                results["success"] = True
                return results

            results["checked_tweets"] = len(timeline_tweets)
            logger.info(f"🔍 Checking {len(timeline_tweets)} tweets from timeline")

            # 最近引用したアカウント（同じ相手を続けて引用しない。以前は引用の大半が3アカウントに偏り、
            # 連日や同じ日に同じ相手を引用していた）
            recent_authors = self.db_manager.get_quoted_authors_since(datetime.now() - self.same_author_cooldown)

            # 引用できないもの（処理済み・引用済み・自分の投稿・リツイート・古いもの・最近引用した相手）を先に除く
            skipped_processed = 0
            candidates: List[Any] = []
            posted_times: Dict[Any, Optional[datetime]] = {}
            for tweet in timeline_tweets:
                try:
                    # 既に処理済みかチェック（OrderedDictでO(1)検索・スレッドセーフ）
                    with self._processed_tweets_lock:
                        if tweet.id in self.processed_tweets:
                            skipped_processed += 1
                            logger.debug(f"⏭️ Already processed tweet: {tweet.id}")
                            continue

                    # 過去の実行で引用RTしたツイートは除外（実行をまたいだ重複防止）
                    if self.db_manager.has_quoted(str(tweet.id)):
                        skipped_processed += 1
                        logger.debug(f"⏭️ Already quoted in a previous run: {tweet.id}")
                        continue

                    # 自分のツイートは除外
                    if self._is_own_tweet(tweet):
                        continue

                    # フォロー中の人がリツイートしたもの（本文は他人の投稿で途中までしか入っていない）は除外
                    if tweet.text.startswith("RT @"):
                        results["skipped_retweet"] += 1
                        continue

                    # 古いツイートは除外（投稿時刻が分からないものは除外しない）
                    posted_at = self._posted_at(tweet)
                    if posted_at is not None and datetime.now(timezone.utc) - posted_at > self.max_tweet_age:
                        results["skipped_too_old"] += 1
                        logger.debug(f"⏭️ Too old to quote: {tweet.id} (posted {posted_at.isoformat()})")
                        continue

                    if self._author_key(tweet) in recent_authors:
                        results["skipped_recent_author"] += 1
                        logger.debug(f"⏭️ Quoted this author recently: {tweet.id}")
                        continue

                    # フォロー外の人は写真付きの投稿だけ（地名と料理名だけの短い投稿や、写真のない式典の告知に
                    # 引用したことがあった）
                    if tweet.id in search_tweet_ids and not (getattr(tweet, "photo_urls", None) or []):
                        results["skipped_search_no_photo"] += 1
                        continue

                    candidates.append(tweet)
                    posted_times[tweet.id] = posted_at

                except Exception as e:
                    error_msg = f"Error processing tweet {tweet.id}: {e}"
                    logger.error(f"❌ {error_msg}")
                    results["errors"].append(error_msg)

            # 写真付きの候補は写真も見る（本文が店名や日付だけでも、何の料理か・肉が写っているかが分かる）
            food_photo_ids: set[Any] = set()
            time_hints: Dict[Any, Tuple[Optional[str], Optional[str]]] = {}
            photo_keywords = self._check_photos(candidates, search_tweet_ids, results, food_photo_ids, time_hints)

            # 肉の話題を先に見る（以前は新しい順に見て最初の食の投稿を引用していたため、
            # 肉の投稿が後ろにあっても届かず、引用の大半が肉以外になっていた）
            ranked = self._rank_candidates(candidates, search_tweet_ids, photo_keywords)

            # 肉の話題に入る候補は、肉が主役かを Jev で確かめ、主役でなければ肉の話題から外して並べ直す
            # （肉が具として乗っているだけの投稿や「焼肉のタレ」で、肉の話題として最優先にしていたため）
            not_meat_ids, meat_main_ids = self._check_meat_focus(ranked, photo_keywords, results)
            if not_meat_ids:
                ranked = self._rank_candidates(candidates, search_tweet_ids, photo_keywords, not_meat_ids)

            # フォロー外の人は、Jev が肉が主役と判定した投稿だけを残す（判定できなかった投稿も外す）
            candidates = [t for t in ranked if t.id not in search_tweet_ids or t.id in meat_main_ids]
            results["skipped_search_not_meat_main"] = len(ranked) - len(candidates)

            # 各ツイートをチェック
            for tweet in candidates:
                # 投稿するたびにレート制限を確認する（以前は実行開始時に1回確認するだけで、
                # HIGH優先度の候補が続くと1回の実行で上限を超えて投稿していた）
                if not self._can_quote_now():
                    logger.info("⏰ Rate limit reached, stopping further quotes in this run")
                    break

                try:
                    # 同じ実行の中で引用した相手も続けて引用しない
                    if self._author_key(tweet) in recent_authors:
                        results["skipped_recent_author"] += 1
                        continue

                    posted_at = posted_times[tweet.id]
                    from_photo = photo_keywords.get(tweet.id, [])
                    exclude_meat = tweet.id in not_meat_ids

                    # 食関連ツイートかチェック（お肉＋食・レストラン全般、優先度スコアリング対応）
                    score_info = self.content_generator.get_food_keyword_score(tweet.text, from_photo, exclude_meat)

                    if score_info["is_food_related"]:
                        results["food_related_found"] += 1
                        priority_level = score_info["highest_priority_level"]
                        score = score_info["score"]
                        keywords = score_info["matched_keywords"]

                        source = "search" if tweet.id in search_tweet_ids else "timeline"
                        logger.info(f"🍽️ Found food-related tweet: {tweet.id} (source={source})")
                        logger.info(f"🎯 Priority: {priority_level} (Score: {score})")
                        logger.info(f"🔍 Keywords: {keywords}")
                        logger.info(f"💬📝 Content: {tweet.text[:100]}...")

                        # 肉の話題でも、専用コメントのある食べ物でもないものは引用しない
                        # （「ランチ」等で拾った投稿に汎用の「肉ね！」を付けると的外れになる）
                        if self._candidate_tier(score_info, from_photo, exclude_meat) >= self.TIER_NOT_QUOTABLE:
                            results["skipped_no_fitting_comment"] += 1
                            logger.info("⏭️ Skipping: not a meat topic and no dedicated comment for it")
                            continue

                        # 肉の話題でない投稿は、料理の写真があるときだけ引用する。写真から何の料理か分かれば
                        # 専用コメントで料理そのものを言い換えられるが、写真がないと相手が話していない肉を
                        # 持ち込むか、肉と関係ない返事になる（2026-11-29、ワンコインラーメンへ散歩に行く投稿に
                        # 「ラーメンの・・・肉・・・？」を付けた）。写真を判定しない環境では従来どおり
                        if (
                            self.photo_checker.enabled
                            and not score_info["is_meat_topic"]
                            and tweet.id not in food_photo_ids
                        ):
                            results["skipped_non_meat_without_food_photo"] += 1
                            logger.info("⏭️ Skipping: not a meat topic and no food photo")
                            continue

                        # 優先度フィルタリング
                        if score < self.min_priority_score:
                            logger.info(f"⏭️ Skipping low priority tweet (Score: {score} < {self.min_priority_score})")
                            continue

                        # 高優先度ツイートのレート制限チェック
                        if score >= self.high_priority_score and not self._can_quote_high_priority():
                            logger.info(f"⏰ High priority rate limit reached, skipping tweet (Score: {score})")
                            continue

                        author_username = getattr(tweet, "author_username", None)

                        # Jev による安全判定（キーワード一致を通過した候補にだけ問い合わせる二次フィルタ）
                        verdict = evaluate_quote_candidate(self.jev_checker, tweet.id, tweet.text, author_username)
                        if verdict.decision == "unavailable":
                            # 判定できない候補は引用しない。一時的な障害で候補を失わないよう処理済みにはしない
                            results["jev_unavailable"] += 1
                            continue
                        if verdict.decision == "skip":
                            # 判定済みの不適切候補は処理済みにして、同じプロセス内で再問い合わせしない
                            results["skipped_by_jev"] += 1
                            with self._processed_tweets_lock:
                                self.processed_tweets[tweet.id] = datetime.now()
                            self._cleanup_old_processed_tweets()
                            continue

                        # コメント生成（優先度対応版）。投稿の内容と食い違うセリフは使わない
                        if results["comment_checks"] >= COMMENT_CHECK_MAX_PER_RUN:
                            logger.info("⏹️ Comment check limit reached, stopping further quotes in this run")
                            break
                        comment = self._fitting_comment(
                            tweet,
                            posted_at,
                            from_photo,
                            score_info,
                            results,
                            exclude_meat,
                            food_photo=tweet.id in food_photo_ids,
                            time_hint=time_hints.get(tweet.id, (None, None)),
                        )
                        if results["comment_check_unavailable"] > 0:
                            # 確かめられないセリフは投稿しない。障害はほかの候補でも同じなので、この回はここで終える。
                            # 一時的な障害で候補を失わないよう処理済みにはしない
                            logger.warning("⏹️ Comment check unavailable, not quoting in this run")
                            break
                        if comment is None:
                            # 合うセリフがない候補は処理済みにして、同じプロセス内で再問い合わせしない
                            results["skipped_comment_mismatch"] += 1
                            with self._processed_tweets_lock:
                                self.processed_tweets[tweet.id] = datetime.now()
                            self._cleanup_old_processed_tweets()
                            continue

                        if self.dry_run:
                            pseudo_url = f"https://x.com/{author_username or 'unknown'}/status/{tweet.id}"
                            logger.info(f"🔄 [DRY RUN] Would post pseudo quote tweet: {comment} {pseudo_url}")
                        else:
                            # 疑似引用リツイート実行（quote_tweet_idはセルフサーブAPIで403のため、
                            # コメント+対象ツイートURL方式を使用。詳細はTwitterClient.pseudo_quote_tweet参照）
                            quote_id = self.twitter_client.pseudo_quote_tweet(tweet.id, author_username, comment)
                            if quote_id:
                                results["quote_posted"] += 1
                                self.last_quote_time = datetime.now()
                                self.quotes_in_last_hour.append(self.last_quote_time)

                                # 高優先度ツイートの記録
                                if score >= self.high_priority_score:
                                    self.high_priority_quotes_in_hour.append(self.last_quote_time)

                                logger.info(f"✅ Successfully posted quote tweet: {quote_id}")
                                self.db_manager.record_quote(
                                    str(tweet.id),
                                    str(quote_id),
                                    score,
                                    self.last_quote_time,
                                    author_username,
                                    comment,
                                    author_id=getattr(tweet, "author_id", None),
                                )
                                if author_username:
                                    recent_authors.add(author_username.lower())

                        # 処理済みとしてマーク（OrderedDictに処理時刻と共に記録・スレッドセーフ）
                        with self._processed_tweets_lock:
                            self.processed_tweets[tweet.id] = datetime.now()
                        self._cleanup_old_processed_tweets()

                        # 優先度の高いツイートはすぐに処理、低いものは条件によりスキップ
                        if score >= self.high_priority_score:  # HIGH priority
                            logger.info("🎯 High priority tweet processed - continuing search for more")
                            # 高優先度の場合は処理後も続行（次のツイートもチェック）
                            # ただし、レート制限に達していればループを抜ける
                            if not self._can_quote_high_priority():
                                logger.info(
                                    "⏰ High priority rate limit reached after processing, "
                                    "stopping further processing in this batch"
                                )
                                break
                        else:
                            # 中・低優先度の場合は1件処理したら終了（従来通り）
                            break

                except Exception as e:
                    error_msg = f"Error processing tweet {tweet.id}: {e}"
                    logger.error(f"❌ {error_msg}")
                    results["errors"].append(error_msg)

            results["skipped_already_processed"] = skipped_processed
            results["success"] = True

            # 処理結果のサマリーログ
            if skipped_processed > 0:
                logger.info(f"📊 Skipped {skipped_processed} already processed tweets")
            if results["photo_checked"] > 0 or results["photo_unavailable"] > 0:
                logger.info(
                    f"📷 Photos: checked {results['photo_checked']}, unavailable {results['photo_unavailable']}"
                )
            if results["meat_focus_checked"] > 0 or results["meat_focus_unavailable"] > 0:
                logger.info(
                    f"🥩 Meat focus: checked {results['meat_focus_checked']}, "
                    f"not meat-main {results['not_meat_main']}, unavailable {results['meat_focus_unavailable']}"
                )
            if results["skipped_no_fitting_comment"] > 0:
                logger.info(
                    f"📊 Skipped {results['skipped_no_fitting_comment']} food tweets "
                    "that are not about meat and have no dedicated comment"
                )
            if results["written_comments"] > 0:
                logger.info(
                    f"✍️ Written comments: {results['written_comments']}, "
                    f"rejected {results['written_comment_rejected']}"
                )
            if results["skipped_comment_mismatch"] > 0:
                logger.info(
                    f"📊 Skipped {results['skipped_comment_mismatch']} food tweets "
                    "(every comment contradicted the post)"
                )
            if results["skipped_non_meat_without_food_photo"] > 0:
                logger.info(
                    f"📊 Skipped {results['skipped_non_meat_without_food_photo']} non-meat tweets "
                    "without a food photo"
                )
            if results["skipped_recent_author"] > 0:
                logger.info(
                    f"📊 Skipped {results['skipped_recent_author']} tweets from authors quoted in the last "
                    f"{QUOTE_RETWEET_SAME_AUTHOR_COOLDOWN_DAYS:g} days"
                )
            if results["skipped_search_no_photo"] > 0 or results["skipped_search_not_meat_main"] > 0:
                logger.info(
                    f"📊 Skipped search tweets from accounts we don't follow: "
                    f"{results['skipped_search_no_photo']} without a photo, "
                    f"{results['skipped_search_not_meat_main']} not judged meat-main"
                )
            if results["skipped_too_old"] > 0 or results["skipped_retweet"] > 0:
                logger.info(
                    f"📊 Skipped {results['skipped_too_old']} tweets older than "
                    f"{QUOTE_RETWEET_MAX_TWEET_AGE_HOURS:g}h, {results['skipped_retweet']} retweets"
                )

            return results

        except Exception as e:
            error_msg = f"Error in check_and_quote_tweets: {e}"
            logger.error(f"❌ {error_msg}")
            return {"success": False, "error": error_msg}

    # 引用候補の優先順（小さいほど先）
    TIER_MEAT_IN_PHOTO = 0  # 写真に肉が写っている
    TIER_MEAT = 1  # 本文が肉の話題
    TIER_DEDICATED_COMMENT = 2  # 肉ではないが、専用コメントのある食べ物（寿司・餃子など）
    TIER_NOT_QUOTABLE = 3  # それ以外（引用しない）

    def _candidate_tier(self, score_info: Dict[str, Any], from_photo: List[str], exclude_meat: bool = False) -> int:
        """スコア情報と写真から分かったキーワードから、引用候補の優先順を決める

        exclude_meat: 肉が主役ではないと判定した候補。写真に肉が写っていても肉の話題にしない
        （score_info も肉のキーワードを除いて計算したものを渡す）
        """
        if not score_info["is_food_related"]:
            return self.TIER_NOT_QUOTABLE
        if not exclude_meat and self.content_generator.PHOTO_MEAT_KEYWORD in from_photo:
            return self.TIER_MEAT_IN_PHOTO
        if score_info["is_meat_topic"]:
            return self.TIER_MEAT
        if self.content_generator.has_dedicated_quote_comment(score_info["matched_keywords"]):
            return self.TIER_DEDICATED_COMMENT
        return self.TIER_NOT_QUOTABLE

    def _rank_candidates(
        self,
        tweets: List[Any],
        search_tweet_ids: set[Any],
        photo_keywords: Dict[Any, List[str]],
        not_meat_ids: Optional[set[Any]] = None,
    ) -> List[Any]:
        """引用候補を「写真に肉 → 本文が肉の話題 → 専用コメントのある食べ物 → それ以外」の順に並べ替える

        検索APIの投稿（フォロー外の人）は、順位にかかわらずフォロー中タイムラインの投稿すべての後ろにする
        （同じ順位の中だけで後ろにしていたときは、タイムラインの寿司より知らない人の肉が先に選ばれ、
        10/24〜11/5の引用9件のうち6件がフォロー外になった）。それ以外は元の並び（新しい順）を保つ。
        not_meat_ids の候補（肉が主役ではないと判定したもの）は肉の話題に入れない。
        """
        not_meat_ids = not_meat_ids or set()

        def sort_key(tweet: Any) -> tuple[bool, int]:
            from_photo = photo_keywords.get(tweet.id, [])
            exclude_meat = tweet.id in not_meat_ids
            score_info = self.content_generator.get_food_keyword_score(tweet.text, from_photo, exclude_meat)
            return (tweet.id in search_tweet_ids, self._candidate_tier(score_info, from_photo, exclude_meat))

        return sorted(tweets, key=sort_key)

    def _check_photos(
        self,
        candidates: List[Any],
        search_tweet_ids: set[Any],
        results: Dict[str, Any],
        food_photo_ids: Optional[set[Any]] = None,
        time_hints: Optional[Dict[Any, Tuple[Optional[str], Optional[str]]]] = None,
    ) -> Dict[Any, List[str]]:
        """写真付きの候補の写真（先頭から PHOTO_CHECK_MAX_PHOTOS 枚まで）を見て、写真から分かったキーワードを返す（ツイートID → キーワード）

        写真に肉が写っていれば PHOTO_MEAT_KEYWORD を、料理名・肉の種類が分かればそのキーワードを入れる。
        食べ物の写真でなかった候補・判定できなかった候補・写真のない候補はキーに含めない
        （本文だけのルールで扱う）。見るのは1回の実行で PHOTO_CHECK_MAX_PER_RUN 件まで。
        food_photo_ids を渡すと、料理の写真と判定した候補のIDを入れる（セリフの選び方を分けるのに使う）。
        time_hints を渡すと、判定できた候補の（食事の種類, 写真の昼夜）を入れる（時間帯の一言に使う）。
        """
        photo_keywords: Dict[Any, List[str]] = {}
        if not self.photo_checker.enabled:
            return photo_keywords

        dish_keywords = self.content_generator.photo_dish_keywords
        attempts = 0
        for tweet in candidates:
            photo_urls = getattr(tweet, "photo_urls", None) or []
            if not photo_urls:
                continue
            if attempts >= PHOTO_CHECK_MAX_PER_RUN:
                break
            attempts += 1

            verdict = self.photo_checker.check(photo_urls, dish_keywords, tweet.text)
            if verdict is None:
                results["photo_unavailable"] += 1
                continue

            results["photo_checked"] += 1
            if verdict.is_food and food_photo_ids is not None:
                food_photo_ids.add(tweet.id)
            if time_hints is not None:
                time_hints[tweet.id] = (verdict.meal, verdict.light)
            keywords = list(verdict.dishes)
            if verdict.is_food:
                # 何の肉かは料理名と同じ扱い（肉のキーワードにある表記だけ。「羊肉」「その他の肉」は足さない）
                meat_keywords = set(self.content_generator.MEAT_KEYWORDS)
                keywords += [kind for kind in verdict.meats if kind in meat_keywords and kind not in keywords]
            if verdict.shows_meat:
                keywords.append(self.content_generator.PHOTO_MEAT_KEYWORD)
            source = "search" if tweet.id in search_tweet_ids else "timeline"
            logger.info(
                f"📷 Photo check: tweet={tweet.id} source={source} food={verdict.is_food} "
                f"meat={verdict.shows_meat} meats={verdict.meats} dishes={verdict.dishes} "
                f"meal={verdict.meal} light={verdict.light} model={verdict.model}"
            )
            if keywords:
                photo_keywords[tweet.id] = keywords

        return photo_keywords

    def _check_meat_focus(
        self, candidates: List[Any], photo_keywords: Dict[Any, List[str]], results: Dict[str, Any]
    ) -> tuple[set[Any], set[Any]]:
        """肉の話題に入る候補について肉が主役かを Jev に聞き、（主役ではなかった候補, 主役だった候補）のIDを返す

        判定できなかった候補とキーが未設定のときはどちらにも含めない（タイムラインの投稿は従来どおり
        肉の話題として扱い、フォロー外の投稿は引用しない）。
        聞くのは並び順の先頭から、1回の実行で MEAT_FOCUS_CHECK_MAX_PER_RUN 件まで。
        """
        not_meat_ids: set[Any] = set()
        meat_main_ids: set[Any] = set()
        if not self.jev_checker.enabled:
            return not_meat_ids, meat_main_ids

        attempts = 0
        for tweet in candidates:
            from_photo = photo_keywords.get(tweet.id, [])
            score_info = self.content_generator.get_food_keyword_score(tweet.text, from_photo)
            if self._candidate_tier(score_info, from_photo) > self.TIER_MEAT:
                continue
            if attempts >= MEAT_FOCUS_CHECK_MAX_PER_RUN:
                break
            attempts += 1

            # Jev の画像入力は試験的な機能で、複数枚は確かめていないので1枚目だけを見せる
            photo_urls = getattr(tweet, "photo_urls", None) or []
            verdict = judge_meat_focus(
                self.jev_checker, str(tweet.id), tweet.text, photo_urls[0] if photo_urls else None
            )
            if verdict is None:
                results["meat_focus_unavailable"] += 1
                continue
            results["meat_focus_checked"] += 1
            if verdict.is_meat_main:
                meat_main_ids.add(tweet.id)
            else:
                not_meat_ids.add(tweet.id)

        results["not_meat_main"] = len(not_meat_ids)
        return not_meat_ids, meat_main_ids

    def _fitting_comment(
        self,
        tweet: Any,
        posted_at: Optional[datetime],
        from_photo: List[str],
        score_info: Dict[str, Any],
        results: Dict[str, Any],
        exclude_meat: bool = False,
        food_photo: bool = True,
        time_hint: Tuple[Optional[str], Optional[str]] = (None, None),
    ) -> Optional[str]:
        """投稿の内容と食い違わないセリフを返す。合うものがなければ None

        料理の写真がある投稿（food_photo）はテンプレートから選ぶ。テンプレートのセリフは目の前の料理への
        反応として書いてあるためである。ただし肉の話題で、まだ使っていない専用コメントがないとき
        （汎用の文言になるとき）は、WRITE_INSTEAD_OF_GENERIC_CHANCE の確率で投稿に合わせたセリフを書かせる。
        書いたセリフが使えなければテンプレートから選ぶ。写真がない・写真が料理ではない・写真を見ていない投稿には、
        投稿に合わせたセリフを書かせる（_written_comment。肉の話題の投稿だけで、それ以外は呼び出し側で
        引用しない）。本番ペルソナのファイルがない環境では書かせず、
        テンプレートから選ぶ。

        テンプレートのセリフはキーワードの一致で選んでいて、文の意味は見ていない（「豚肉なのに『やきとり』と
        呼ぶ」という投稿に、鶏肉と言い切る焼き鳥のセリフを付けたことがあった）。選んだセリフを Claude に見せ、
        食い違っていたら汎用の文言で選び直す。汎用の文言は肉のセリフなので、肉の話題でなければ選び直さない。
        キーが未設定の環境では照合せず、選んだセリフをそのまま使う。キーがあるのに判定できなかったとき
        （API失敗・クレジット切れ）は results["comment_check_unavailable"] を増やして None を返す。
        time_hint は写真の判定で分かった（食事の種類, 写真の昼夜）で、時間帯の一言を付けるかどうかに使う。
        """
        meal, light = time_hint
        if not self.photo_checker.enabled:
            return self.content_generator.generate_quote_comment(
                tweet.text, posted_at, from_photo, exclude_meat=exclude_meat, meal=meal, light=light
            )

        photo_urls = getattr(tweet, "photo_urls", None) or []

        if not food_photo and self.persona is not None:
            return self._written_comment(tweet, photo_urls, score_info, results)

        if self._should_write_instead_of_generic(score_info):
            logger.info(f"✍️ No unused dedicated comment, writing one instead of a generic line: tweet={tweet.id}")
            written = self._written_comment(tweet, photo_urls, score_info, results)
            if written is not None or results["comment_check_unavailable"] > 0:
                return written
            # 書いたセリフが使えなかったときは、テンプレートから選ぶ（下の流れ）

        comment = self.content_generator.generate_quote_comment(
            tweet.text, posted_at, from_photo, exclude_meat=exclude_meat, meal=meal, light=light
        )

        # 1本目は選ばれたセリフ、2本目は専用コメントを使わない汎用の文言
        for attempt in range(2):
            if attempt == 1:
                if not score_info["is_meat_topic"]:
                    return None
                comment = self.content_generator.generate_quote_comment(
                    tweet.text,
                    posted_at,
                    from_photo,
                    use_dedicated=False,
                    exclude_meat=exclude_meat,
                    meal=meal,
                    light=light,
                )
            results["comment_checks"] += 1
            verdict = self.photo_checker.comment_fits(comment, tweet.text, photo_urls)
            if verdict is None:
                results["comment_check_unavailable"] += 1
                return None
            logger.info(
                f"🗣️ Comment check: tweet={tweet.id} source=template fits={verdict.fits} reason={verdict.reason}"
            )
            if verdict.fits:
                return comment
        return None

    def _should_write_instead_of_generic(self, score_info: Dict[str, Any]) -> bool:
        """料理の写真がある肉の話題で、汎用の文言の代わりにセリフを書かせるか

        汎用の文言は11種類しかなく、専用コメントのない肉料理（豚丼・もつ鍋など）が続くと同じ返事に偏る。
        「肉ね！」だけの短い返しもキャラクターの味なので、一部は汎用の文言のまま残す。
        """
        if self.persona is None or not score_info["is_meat_topic"]:
            return False
        if self.content_generator.has_unused_dedicated_comment(score_info["matched_keywords"]):
            return False
        return random.random() < WRITE_INSTEAD_OF_GENERIC_CHANCE

    def _written_comment(
        self, tweet: Any, photo_urls: List[str], score_info: Dict[str, Any], results: Dict[str, Any]
    ) -> Optional[str]:
        """投稿に合わせたセリフを書かせて返す。使えるものが書けなければ None

        料理の写真がない投稿と、料理の写真があっても汎用の文言しか選べない肉の話題の投稿で使う。

        書いたセリフは、形（1行・短い・絵文字やURLなし）とNGワード、投稿との照合、Jev の投稿直前チェック
        （ペルソナとの一致を含む）を通ったときだけ使う。書き直しはしない。Claude に書かせられなかったとき・
        照合できなかったときは results["comment_check_unavailable"] を増やす（その回は引用しない）。
        """
        written = self.photo_checker.write_comment(
            tweet.text,
            self.persona or [],
            self.content_generator.quote_comment_examples(),
            photo_urls,
            recent_comments=self.content_generator.recent_quote_lines(),
        )
        if written is None:
            results["comment_check_unavailable"] += 1
            return None
        results["written_comments"] += 1

        problem = self.content_generator.written_quote_comment_problem(written.text)
        if problem:
            results["written_comment_rejected"] += 1
            logger.info(f"✍️ Written comment rejected: tweet={tweet.id} reason={problem} text={written.text!r}")
            return None

        comment = self.content_generator.decorate_quote_comment(written.text, score_info["is_meat_topic"])
        logger.info(f"✍️ Written comment: tweet={tweet.id} model={written.model} text={comment}")

        results["comment_checks"] += 1
        verdict = self.photo_checker.comment_fits(comment, tweet.text, photo_urls)
        if verdict is None:
            results["comment_check_unavailable"] += 1
            return None
        logger.info(f"🗣️ Comment check: tweet={tweet.id} source=written fits={verdict.fits} reason={verdict.reason}")
        if not verdict.fits:
            results["written_comment_rejected"] += 1
            return None

        # 書いたセリフはテンプレートと違って人が読んでいないので、Jev の投稿直前チェックで口調も確かめる。
        # 警告が出たとき・チェックできなかったときは使わない（キー未設定の環境ではチェックせずに使う）
        safety = post_safety.evaluate_post(
            self.jev_checker,
            comment,
            route="quote_written",
            persona_path=post_safety.PERSONA_FILE,
            block_on_problem=True,
        )
        if safety.decision in ("warn", "unchecked"):
            results["written_comment_rejected"] += 1
            logger.info(f"✍️ Written comment rejected: tweet={tweet.id} reason=post safety {safety.label}")
            return None
        return comment

    def _restore_rate_limit_state(self) -> None:
        """DBの引用RT履歴から、直近の投稿をレート制限の状態（最終投稿時刻・1時間内の投稿）に反映する"""
        window = timedelta(minutes=max(60, self.min_interval_minutes))
        for quote in self.db_manager.get_quotes_since(datetime.now() - window):
            quoted_at = quote["quoted_at"]
            if self.last_quote_time is None or quoted_at > self.last_quote_time:
                self.last_quote_time = quoted_at
            if quoted_at not in self.quotes_in_last_hour:
                self.quotes_in_last_hour.append(quoted_at)
            if (
                quote["priority_score"] >= self.high_priority_score
                and quoted_at not in self.high_priority_quotes_in_hour
            ):
                self.high_priority_quotes_in_hour.append(quoted_at)
        self.quotes_in_last_hour.sort()
        self.high_priority_quotes_in_hour.sort()

    def _can_quote_now(self) -> bool:
        """現在Quote Tweetが可能かどうかチェック"""
        now = datetime.now()

        # 最小間隔チェック
        if self.last_quote_time:
            time_since_last = now - self.last_quote_time
            if time_since_last < timedelta(minutes=self.min_interval_minutes):
                return False

        # 1時間あたりの制限チェック
        one_hour_ago = now - timedelta(hours=1)
        self.quotes_in_last_hour = [qt for qt in self.quotes_in_last_hour if qt > one_hour_ago]

        return len(self.quotes_in_last_hour) < self.max_quotes_per_hour

    def _can_quote_high_priority(self) -> bool:
        """高優先度Quote Tweetが可能かどうかチェック"""
        now = datetime.now()
        one_hour_ago = now - timedelta(hours=1)

        # 高優先度ツイートの履歴をクリーンアップ
        self.high_priority_quotes_in_hour = [qt for qt in self.high_priority_quotes_in_hour if qt > one_hour_ago]

        return len(self.high_priority_quotes_in_hour) < self.high_priority_limit

    def _fetch_timeline_with_retry(self) -> Optional[List[Any]]:
        """リトライ機能付きタイムライン取得（指数的バックオフ）"""
        max_retries = MAX_TIMELINE_FETCH_RETRIES
        base_delay = API_RETRY_DELAY_SECONDS

        for attempt in range(max_retries + 1):
            try:
                timeline_tweets = self.twitter_client.get_home_timeline(max_results=20)
                if timeline_tweets is not None:
                    return timeline_tweets

                logger.warning(f"⚠️ Timeline fetch returned None (attempt {attempt + 1}/{max_retries + 1})")

            except Exception as e:
                error_msg = f"Timeline fetch error (attempt {attempt + 1}/{max_retries + 1}): {e}"
                logger.warning(f"⚠️ {error_msg}")

                if attempt < max_retries:
                    # attempt==0のときは即座にリトライ、1回目以降で指数バックオフを適用
                    if attempt > 0:
                        delay = base_delay * (API_BACKOFF_MULTIPLIER ** (attempt - 1))
                        logger.info(f"⏰ Retrying after {delay} seconds...")
                        time.sleep(delay)
                else:
                    logger.error(f"❌ Timeline fetch failed after {max_retries + 1} attempts")
                    return None

        return None

    def _build_food_search_query(self) -> str:
        """食（お肉＋食・レストラン統合）キーワードから検索APIのクエリを組み立てる"""
        keywords = self.content_generator.all_food_keywords
        query_terms = " OR ".join(keywords)
        return f"({query_terms}) -is:retweet -is:reply lang:ja"

    def _fetch_search_candidates(self, max_results: int = 10) -> List[Any]:
        """
        検索APIによる食関連ツイートの候補取得（フォロー数に依存しないハイブリッド探索の補完）

        フォロー中タイムラインとは異なり必須の経路ではないため、失敗しても
        致命的エラーとはせず、空リストを返してタイムライン側の結果のみで続行する。
        """
        try:
            query = self._build_food_search_query()
            tweets = self.twitter_client.search_recent_food_tweets(query, max_results=max_results)
            return tweets or []
        except Exception as e:
            logger.warning(f"⚠️ Search candidate fetch failed (continuing with timeline only): {e}")
            return []

    def _is_own_tweet(self, tweet: Any) -> bool:
        """自分のツイートかどうかチェック（遅延初期化でRate Limit対策）"""
        try:
            # ドライランモードの場合は自分のツイート判定をスキップ
            if self.dry_run:
                logger.debug("🎭 Dry run mode: skipping own tweet check")
                return False

            # 遅延初期化: 必要な時のみユーザーIDを取得
            if self.my_user_id is None and not self._user_id_fetch_attempted:
                self._user_id_fetch_attempted = True
                self.my_user_id = self._cache_my_user_id()

            if self.my_user_id is None:
                # ユーザーIDが取得できない場合は自分のツイート判定をスキップ
                logger.debug("🔍 User ID unavailable, skipping own tweet check")
                return False

            # キャッシュされたユーザーIDと比較（API呼び出しなし）
            if hasattr(tweet, "author_id") and tweet.author_id is not None:
                tweet_author_id = str(tweet.author_id)
            else:
                tweet_author_id = ""
            return tweet_author_id == self.my_user_id
        except Exception:
            return False

    @staticmethod
    def _author_key(tweet: Any) -> Optional[str]:
        """同じ相手かを比べるためのアカウント名（小文字）。分からなければ None"""
        author_username = getattr(tweet, "author_username", None)
        return author_username.lower() if author_username else None

    @staticmethod
    def _posted_at(tweet: Any) -> Optional[datetime]:
        """ツイートの投稿時刻（タイムゾーン付き）。APIが返すdatetime以外は「分からない」としてNoneを返す"""
        created_at = getattr(tweet, "created_at", None)
        if not isinstance(created_at, datetime):
            return None
        if created_at.tzinfo is None:
            return created_at.replace(tzinfo=timezone.utc)
        return created_at

    def _get_mock_timeline(self) -> List[Any]:
        """ドライラン用のモックタイムラインデータを生成"""
        from types import SimpleNamespace

        now = datetime.now(timezone.utc)

        mock_tweets = [
            SimpleNamespace(
                id="mock_tweet_1",
                text=(
                    """本日も元気いっぱい11:00よりオープンです！もうご賞味頂けましたか⁉︎
数量限定でさらに肉感アップしての登場です。ランチタイムならライス＆豚汁付き
是非ご賞味くださいませ。#akiba"""
                ),
                author_id="mock_user_1",
                author_username="mock_user_1",
                created_at=now - timedelta(minutes=10),
            ),
            SimpleNamespace(
                id="mock_tweet_2",
                text="今日は良い天気ですね〜お散歩日和です",
                author_id="mock_user_2",
                author_username="mock_user_2",
                created_at=now - timedelta(minutes=20),
            ),
            SimpleNamespace(
                id="mock_tweet_3",
                text="美味しいステーキを食べました🥩とても柔らかくて最高でした！",
                author_id="mock_user_3",
                author_username="mock_user_3",
                created_at=now - timedelta(minutes=30),
            ),
            SimpleNamespace(
                id="mock_tweet_4",
                text="プログラミングの勉強中です。Pythonは楽しいですね",
                author_id="mock_user_4",
                author_username="mock_user_4",
                created_at=now - timedelta(minutes=40),
            ),
            SimpleNamespace(
                id="mock_tweet_5",
                text="焼肉パーティーしました🍖みんなでワイワイ楽しかった〜",
                author_id="mock_user_5",
                author_username="mock_user_5",
                created_at=now - timedelta(minutes=50),
            ),
            SimpleNamespace(
                id="mock_tweet_6",
                text="寿司ランチに行ってきました！美味しかった〜",
                author_id="mock_user_6",
                author_username="mock_user_6",
                created_at=now - timedelta(minutes=60),
            ),
            SimpleNamespace(
                id="mock_tweet_7",
                text="カレーライス作りました！スパイシーで美味しい",
                author_id="mock_user_7",
                author_username="mock_user_7",
                created_at=now - timedelta(minutes=70),
            ),
        ]

        return mock_tweets

    def _cleanup_old_processed_tweets(self) -> None:
        """古い処理済みツイートIDを削除（メモリ管理・スレッドセーフ）"""
        with self._processed_tweets_lock:
            # 上限を超えた場合、最も古いエントリから削除
            while len(self.processed_tweets) > MAX_PROCESSED_TWEETS:
                oldest_tweet_id = next(iter(self.processed_tweets))
                del self.processed_tweets[oldest_tweet_id]
                logger.debug(f"🧹 Removed old processed tweet: {oldest_tweet_id}")

            # 処理済みツイート数が上限の90%に達した場合に警告ログを出力（初回のみ）
            count = len(self.processed_tweets)
            threshold_reached = count >= int(MAX_PROCESSED_TWEETS * CLEANUP_WARNING_THRESHOLD)

        if threshold_reached and not self._warning_logged:
            logger.warning(f"⚠️ Processed tweets approaching limit: {count}/{MAX_PROCESSED_TWEETS}")
            self._warning_logged = True
        elif not threshold_reached and self._warning_logged:
            # 閾値を下回った場合はフラグをリセット
            self._warning_logged = False

    def cleanup_old_processed_tweets(self) -> None:
        """パブリックなクリーンアップメソッド（後方互換性）"""
        self._cleanup_old_processed_tweets()

    def get_status(self) -> Dict[str, Any]:
        """現在のステータス情報を取得"""
        self._restore_rate_limit_state()
        can_quote = self._can_quote_now()

        next_available = None
        if not can_quote:
            now = datetime.now()
            # 最小間隔制限の解除時刻
            min_interval_time = None
            if self.last_quote_time:
                min_interval_time = self.last_quote_time + timedelta(minutes=self.min_interval_minutes)

            # 1時間制限の解除時刻
            hour_limit_time = None
            if (
                hasattr(self, "quotes_in_last_hour")
                and self.quotes_in_last_hour
                and len(self.quotes_in_last_hour) >= self.max_quotes_per_hour
            ):
                oldest_quote_time = self.quotes_in_last_hour[0]
                hour_limit_time = oldest_quote_time + timedelta(hours=1)

            # 解除時刻候補のうち、未来のもののみを比較
            candidates = [t for t in [min_interval_time, hour_limit_time] if t and t > now]
            if candidates:
                next_available = max(candidates)

        return {
            "can_quote_now": can_quote,
            "last_quote_time": self.last_quote_time.isoformat() if self.last_quote_time else None,
            "next_available_time": next_available.isoformat() if next_available else None,
            "processed_tweets_count": len(self.processed_tweets),
            "quotes_in_last_hour": len(self.quotes_in_last_hour),
            "max_quotes_per_hour": self.max_quotes_per_hour,
            "min_interval_minutes": self.min_interval_minutes,
            "priority_system": {
                "min_priority_score": self.min_priority_score,
                "high_priority_limit": self.high_priority_limit,
                "high_priority_quotes_in_hour": len(self.high_priority_quotes_in_hour),
                "can_quote_high_priority": self._can_quote_high_priority(),
            },
        }


# テスト用関数
def test_auto_quote_retweeter(dry_run: bool = True) -> None:
    """Auto Quote Retweeter のテスト実行"""
    print(f"🐻 {BOT_NAME} Auto Quote Retweeter test starting...")

    try:
        # データベース接続
        with DatabaseManager() as db_manager:
            # Auto Quote Retweeter 作成（ドライランモード対応）
            retweeter = AutoQuoteRetweeter(db_manager, dry_run=dry_run)

            if dry_run:
                print("🎭 Running in DRY RUN mode")
            else:
                print("⚠️ Running in LIVE mode")

            # ステータス表示
            status = retweeter.get_status()
            print(f"📊 Status: {status}")

            # テスト実行
            print("🔄 Running test...")
            results = retweeter.check_and_quote_tweets()
            print(f"✅ Test results: {results}")

    except Exception as e:
        print(f"❌ Test failed: {e}")


if __name__ == "__main__":
    test_auto_quote_retweeter(dry_run=True)  # デフォルトはドライラン
