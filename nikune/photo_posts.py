"""
写真付きの独り言（写真とセリフの組）を選ぶ

写真とセリフの組は、非公開スプレッドシートの photo_posts タブを TSV に書き出したもの
（data/photo_posts.tsv）、写真は data/photos/ に置く。どちらも gitignore 対象。
ファイルがない環境では写真付きの投稿はせず、従来どおり文だけの独り言になる。

TSV の列（ヘッダー行あり）:
    - photo: 写真のファイル名（data/photos/ の中の名前）
    - text:  セリフ（署名の🐻は投稿時に付く）
    - slot:  出す枠（config/settings.py の PHOTO_POST_SLOTS の名前。「朝」「夜」）
    - from / until: 出してよい期間（YYYY-MM-DD、両端を含む。空なら制限なし）
"""

import csv
import logging
from datetime import date, datetime
from pathlib import Path
from typing import AbstractSet, List, NamedTuple, Optional, Sequence

from config.settings import PHOTO_POST_SLOTS

logger = logging.getLogger(__name__)

PHOTO_POSTS_FILE = "data/photo_posts.tsv"
PHOTO_DIR = "data/photos"


class PhotoPost(NamedTuple):
    """写真とセリフの1組"""

    photo: str
    text: str
    slot: str
    start: Optional[date] = None
    until: Optional[date] = None
    directory: str = PHOTO_DIR

    @property
    def path(self) -> Path:
        return Path(self.directory) / self.photo


def current_slot(now: datetime) -> Optional[str]:
    """今が写真を出す回ならその枠の名前を返す（そうでなければ None）"""
    for name, (weekdays, hours) in PHOTO_POST_SLOTS.items():
        if now.weekday() in weekdays and now.hour in hours:
            return name
    return None


def load_photo_posts(file: str = PHOTO_POSTS_FILE, directory: str = PHOTO_DIR) -> List[PhotoPost]:
    """TSV を読む。書き方に誤りがある行は警告を出して飛ばす（ほかの行は使う）"""
    if not Path(file).exists():
        return []

    posts: List[PhotoPost] = []
    with open(file, encoding="utf-8", newline="") as f:
        for number, row in enumerate(csv.DictReader(f, delimiter="\t"), start=2):
            photo, text, slot = ((row.get(key) or "").strip() for key in ("photo", "text", "slot"))
            if not (photo or text or slot):
                continue
            try:
                start, until = (
                    date.fromisoformat(value) if (value := (row.get(key) or "").strip()) else None
                    for key in ("from", "until")
                )
            except ValueError:
                logger.warning(f"⚠️ Photo post row {number} skipped: from/until must be YYYY-MM-DD")
                continue
            # 写真はフォルダ直下の名前だけを受け付ける（"../" などで別の場所のファイルを投稿しない）
            if not photo or not text or slot not in PHOTO_POST_SLOTS or Path(photo).name != photo:
                logger.warning(f"⚠️ Photo post row {number} skipped: invalid photo, text or slot")
                continue
            posts.append(PhotoPost(photo, text, slot, start, until, directory))
    return posts


def pick_photo_post(posts: Sequence[PhotoPost], now: datetime, posted: AbstractSet[str]) -> Optional[PhotoPost]:
    """
    今の枠で出す1組を選ぶ。なければ None

    同じ写真は1回しか使わない。期限（until）のある組を期限の近い順に先に出し、残りはシートの上から順に出す。
    """
    slot = current_slot(now)
    today = now.date()
    candidates = []
    for post in posts:
        if post.slot != slot or post.photo in posted:
            continue
        if (post.start and today < post.start) or (post.until and today > post.until):
            continue
        if not post.path.is_file():
            logger.warning(f"⚠️ Photo file not found, skipped: {post.photo}")
            continue
        candidates.append(post)
    if not candidates:
        return None

    chosen = min(candidates, key=lambda post: post.until or date.max)  # 同順位なら上の行
    logger.info(f"📸 Photo post selected: slot={slot} photo={chosen.photo} ({len(candidates) - 1} left)")
    return chosen
