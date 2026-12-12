from __future__ import annotations

import datetime
import re
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NamedTuple, Optional, TypedDict, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import nga_tools.config as config
from nga_tools.backup.archive_schema import require_current_archive_schema
from nga_tools.backup.archive_store import ARCHIVE_DB_FILENAME
from nga_tools.backup.archive_posts import postdate_from_json
from nga_tools.forum.thread_configs import (
    NGAThreadConfigs,
    ThreadConfig,
    thread_config_aid,
    thread_config_name,
    thread_config_tid,
)
from nga_tools.web.errors import WebConflict, WebNotFound
from nga_tools.web.sqlite_access import open_readonly_connection
from nga_tools.word_count import DEFAULT_MIN_BODY_CHARS, WORD_COUNT_VERSION

ThreadStatus = Literal["ready", "invalid"]
ThreadSummaryDetail = Literal["light", "full"]
PostDate = int | str

_THREAD_DIR_RE = re.compile(r"^(\d+)_(all|\d+)$")


class ThreadSummary(TypedDict):
    tid: int
    aid: Optional[int]
    aidKey: str
    dirName: str
    status: ThreadStatus
    message: Optional[str]
    statsLoaded: bool
    threadName: Optional[str]
    subject: Optional[str]
    author: Optional[str]
    link: Optional[str]
    replies: Optional[int]
    postdate: Optional[int]
    lastpost: Optional[int]
    postCount: Optional[int]
    bodyWordCount: Optional[int]
    bodyChineseCharCount: Optional[int]
    bodyWordPostCount: Optional[int]
    minLou: Optional[int]
    maxLou: Optional[int]
    pageCount: Optional[int]
    updatedAt: Optional[str]
    authorUpdatedAt: Optional[PostDate]
    hasWarnings: bool



class PostVersionThreadSummary(ThreadSummary):
    multiVersionFloorCount: int



class PostVersionThreadSummariesResult(TypedDict):
    items: list[PostVersionThreadSummary]



@dataclass(frozen=True)


class ArchiveStats:
    post_count: int
    body_word_count: Optional[int]
    body_chinese_char_count: Optional[int]
    body_word_post_count: Optional[int]
    min_lou: Optional[int]
    max_lou: Optional[int]
    page_count: int
    author_updated_at: Optional[PostDate]
    multi_version_floor_count: int


class _FileStamp(NamedTuple):
    inode: int
    changed_ns: int
    modified_ns: int
    size: int


def _file_stamp(path: Path) -> _FileStamp | None:
    try:
        info = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return _FileStamp(info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size)


@dataclass(slots=True)
class CachedArchiveStats:
    database: _FileStamp
    wal: _FileStamp | None
    stats: ArchiveStats | None = None
    multi_version_floor_count: int | None = None
    metadata: ThreadConfig | None = None
    warnings: _FileStamp | None = None
    summary: ThreadSummary | None = None

    def matches(self, database: _FileStamp, wal: _FileStamp | None) -> bool:
        # 只读连接创建的空 WAL 只影响显示的更新时间。
        return self.database == database and (
            self.wal == wal
            or ((self.wal is None or not self.wal.size) and (wal is None or not wal.size))
        )


class ThreadNotFoundError(WebNotFound):
    pass



class ThreadUnavailableError(WebConflict):
    pass



def aid_key(aid: Optional[int]) -> str:
    return "all" if aid is None else str(aid)



def parse_aid_key(value: str) -> Optional[int]:
    if value == "all":
        return None
    try:
        aid = int(value)
    except ValueError as error:
        raise ValueError("aid_key必须是all或整数。") from error
    if aid < 0:
        raise ValueError("aid_key不能为负数。")
    return aid



def parse_thread_dir_name(name: str) -> Optional[tuple[int, Optional[int], str]]:
    match = _THREAD_DIR_RE.fullmatch(name)
    if match is None:
        return None
    tid = int(match.group(1))
    raw_aid_key = match.group(2)
    return tid, parse_aid_key(raw_aid_key), raw_aid_key



def load_thread_metadata() -> dict[tuple[int, str], ThreadConfig]:
    metadata: dict[tuple[int, str], ThreadConfig] = {}
    for item in NGAThreadConfigs().get_thread_configs():
        metadata[(thread_config_tid(item), aid_key(thread_config_aid(item)))] = item
    return metadata



def _optional_str_metadata(
    metadata: Optional[ThreadConfig],
    key: str,
) -> Optional[str]:
    if metadata is None:
        return None
    value = metadata.get(key)
    return value if isinstance(value, str) and value else None



def _optional_int_metadata(
    metadata: Optional[ThreadConfig],
    key: str,
) -> Optional[int]:
    if metadata is None:
        return None
    value = metadata.get(key)
    if type(value) is int:
        return value
    return None



def _metadata_name(metadata: Optional[ThreadConfig]) -> Optional[str]:
    if metadata is None:
        return None
    try:
        return thread_config_name(metadata)
    except ValueError:
        return None



def _read_archive_stats(db_path: Path) -> ArchiveStats:
    with closing(open_readonly_connection(db_path)) as connection:
        require_current_archive_schema(connection, db_path)
        stats = cast(
            tuple[int, int | None, int | None, int, int, int, int, int],
            connection.execute(
                """
                WITH ranked AS (
                    SELECT
                        lou,
                        word_count_version = :version AS counted,
                        word_count_chinese_with_punctuation >= :min_chars AS body,
                        word_count_chinese_chars,
                        word_count_chinese_with_punctuation,
                        ROW_NUMBER() OVER (
                            PARTITION BY lou ORDER BY last_seen_at DESC, id DESC
                        ) AS position
                    FROM post_versions
                )
                SELECT
                    COUNT(*) FILTER (WHERE position = 1),
                    MIN(lou),
                    MAX(lou),
                    COUNT(*) FILTER (WHERE position = 2),
                    COUNT(*) FILTER (WHERE position = 1 AND counted),
                    COUNT(*) FILTER (WHERE position = 1 AND counted AND body),
                    COALESCE(SUM(word_count_chinese_chars)
                        FILTER (WHERE position = 1 AND counted AND body), 0),
                    COALESCE(SUM(word_count_chinese_with_punctuation)
                        FILTER (WHERE position = 1 AND counted AND body), 0)
                FROM ranked
                """,
                {"version": WORD_COUNT_VERSION, "min_chars": DEFAULT_MIN_BODY_CHARS},
            ).fetchone(),
        )
        post_count, min_lou, max_lou, multi_count, counted, body_count, chars, words = stats
        latest_post = cast(
            tuple[str | None] | None,
            connection.execute(
                """
                SELECT m.postdate_json
                FROM post_versions AS p
                LEFT JOIN post_latest_metadata AS m ON m.pid = p.pid AND m.lou = p.lou
                WHERE p.lou = ?
                ORDER BY p.last_seen_at DESC, p.id DESC
                LIMIT 1
                """,
                (max_lou,),
            ).fetchone(),
        )
        page_count = cast(
            tuple[int],
            connection.execute("SELECT COUNT(*) FROM archive_pages").fetchone(),
        )[0]

    return ArchiveStats(
        post_count=post_count,
        body_word_count=words if counted == post_count else None,
        body_chinese_char_count=chars if counted == post_count else None,
        body_word_post_count=body_count if counted == post_count else None,
        min_lou=min_lou,
        max_lou=max_lou,
        page_count=page_count,
        author_updated_at=postdate_from_json(latest_post[0]) if latest_post else None,
        multi_version_floor_count=multi_count,
    )


def _latest_mtime(*files: _FileStamp | None) -> Optional[str]:
    latest = max((f.modified_ns for f in files if f is not None), default=None)
    if latest is None:
        return None
    return datetime.datetime.fromtimestamp(
        latest / 1_000_000_000, datetime.timezone.utc
    ).isoformat()


def _link_with_authorid(link: str, tid: int, aid: int) -> str:
    parts = urlsplit(link)
    query_items = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "authorid"
    ]
    if not any(key == "tid" for key, _value in query_items):
        query_items.insert(0, ("tid", str(tid)))
    query_items.append(("authorid", str(aid)))
    path = parts.path or "/read.php"
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            path,
            urlencode(query_items),
            parts.fragment,
        )
    )



def _thread_link(
    metadata: Optional[ThreadConfig],
    *,
    tid: int,
    aid: Optional[int],
) -> str:
    link = _optional_str_metadata(metadata, "link")
    if link is None:
        try:
            base_url = config.get_config().base_url
        except (FileNotFoundError, ValueError):
            base_url = "https://bbs.nga.cn"
        link = f"{base_url.rstrip('/')}/read.php?tid={tid}"
    if aid is None:
        return link
    return _link_with_authorid(link, tid, aid)



def _thread_summary_for_folder(
    thread_folder: Path,
    metadata: Optional[ThreadConfig],
    *,
    detail: ThreadSummaryDetail = "full",
    cache: dict[Path, CachedArchiveStats] | None = None,
) -> Optional[ThreadSummary]:
    parsed = parse_thread_dir_name(thread_folder.name)
    if parsed is None:
        return None

    tid, aid, raw_aid_key = parsed
    db_path = thread_folder / ARCHIVE_DB_FILENAME
    wal_path = Path(str(db_path) + "-wal")
    database = _file_stamp(db_path)
    wal = _file_stamp(wal_path)
    warnings = _file_stamp(thread_folder / "warnings.log")
    cached = None
    if cache is not None and database is not None:
        cached = cache.get(thread_folder)
        if cached is None or not cached.matches(database, wal):
            cached = CachedArchiveStats(database, wal)
            cache[thread_folder] = cached
        elif (
            detail == "full"
            and cached.summary is not None
            and cached.wal == wal
            and cached.metadata == metadata
            and cached.warnings == warnings
        ):
            return cached.summary.copy()

    status: ThreadStatus = "invalid"
    message: Optional[str] = None
    stats_loaded = False
    post_count: Optional[int] = None
    body_word_count: Optional[int] = None
    body_chinese_char_count: Optional[int] = None
    body_word_post_count: Optional[int] = None
    min_lou: Optional[int] = None
    max_lou: Optional[int] = None
    page_count: Optional[int] = None
    author_updated_at: Optional[PostDate] = None

    if database is not None:
        if detail == "light":
            status = "ready"
        else:
            try:
                stats = cached.stats if cached is not None else None
                if stats is None:
                    stats = _read_archive_stats(db_path)
                    if wal is None:
                        created = _file_stamp(wal_path)
                        if created is not None and created.size == 0:
                            wal = created
                    if cached is not None:
                        cached.stats = stats
                        cached.multi_version_floor_count = stats.multi_version_floor_count
                stats_loaded = True
                post_count = stats.post_count
                body_word_count = stats.body_word_count
                body_chinese_char_count = stats.body_chinese_char_count
                body_word_post_count = stats.body_word_post_count
                min_lou = stats.min_lou
                max_lou = stats.max_lou
                page_count = stats.page_count
                author_updated_at = stats.author_updated_at
                status = "ready"
            except (sqlite3.Error, RuntimeError, ValueError) as error:
                status = "invalid"
                message = f"archive.sqlite3无法读取：{error}"
    elif (thread_folder / "json").is_dir():
        return None
    else:
        status = "invalid"
        message = "未找到archive.sqlite3。"

    summary: ThreadSummary = {
        "tid": tid,
        "aid": aid,
        "aidKey": raw_aid_key,
        "dirName": thread_folder.name,
        "status": status,
        "message": message,
        "statsLoaded": stats_loaded,
        "threadName": _metadata_name(metadata),
        "subject": _optional_str_metadata(metadata, "subject"),
        "author": _optional_str_metadata(metadata, "author"),
        "link": _thread_link(metadata, tid=tid, aid=aid),
        "replies": _optional_int_metadata(metadata, "replies"),
        "postdate": _optional_int_metadata(metadata, "postdate"),
        "lastpost": _optional_int_metadata(metadata, "lastpost"),
        "postCount": post_count,
        "bodyWordCount": body_word_count,
        "bodyChineseCharCount": body_chinese_char_count,
        "bodyWordPostCount": body_word_post_count,
        "minLou": min_lou,
        "maxLou": max_lou,
        "pageCount": page_count,
        "updatedAt": _latest_mtime(database, wal, warnings),
        "authorUpdatedAt": author_updated_at,
        "hasWarnings": warnings is not None,
    }
    if cached is not None and stats_loaded:
        cached.wal = wal
        cached.summary = summary.copy()
        cached.metadata = metadata.copy() if metadata is not None else None
        cached.warnings = warnings
    return summary



def scan_thread_summaries(
    output_dir: Path,
    metadata_by_key: dict[tuple[int, str], ThreadConfig],
    *,
    detail: ThreadSummaryDetail = "full",
    cache: dict[Path, CachedArchiveStats] | None = None,
) -> list[ThreadSummary]:
    if not output_dir.is_dir():
        if cache is not None:
            cache.clear()
        return []
    active: set[Path] = set()

    summaries: list[ThreadSummary] = []
    for thread_folder in sorted(output_dir.iterdir(), key=lambda path: path.name):
        if not thread_folder.is_dir():
            continue
        parsed = parse_thread_dir_name(thread_folder.name)
        if parsed is None:
            continue
        tid, _aid, raw_aid_key = parsed
        summary = _thread_summary_for_folder(
            thread_folder,
            metadata_by_key.get((tid, raw_aid_key)),
            detail=detail,
            cache=cache,
        )
        if summary is not None:
            summaries.append(summary)
            if cache is not None and summary["status"] == "ready":
                active.add(thread_folder)

    if cache is not None:
        for path in cache.keys() - active:
            del cache[path]
    return sorted(
        summaries,
        key=lambda item: (item["updatedAt"] or "", item["dirName"]),
        reverse=True,
    )



def _read_multi_version_floor_count(thread_folder: Path) -> int | None:
    archive_db_path = thread_folder / ARCHIVE_DB_FILENAME
    if not archive_db_path.is_file():
        return None
    try:
        with closing(open_readonly_connection(archive_db_path)) as connection:
            row = connection.execute(
                """
                SELECT COUNT(*)
                FROM (
                    SELECT lou
                    FROM post_versions
                    GROUP BY lou
                    HAVING COUNT(*) > 1
                )
                """
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or type(row[0]) is not int:
        return None
    return row[0]



def read_post_version_thread_summaries(
    output_dir: Path,
    metadata_by_key: dict[tuple[int, str], ThreadConfig],
    *,
    multi_version_only: bool = False,
    detail: ThreadSummaryDetail = "full",
    cache: dict[Path, CachedArchiveStats] | None = None,
) -> PostVersionThreadSummariesResult:
    items: list[PostVersionThreadSummary] = []
    if cache is None:
        cache = {}
    for summary in scan_thread_summaries(
        output_dir, metadata_by_key, detail=detail, cache=cache
    ):
        if summary["status"] != "ready":
            continue
        thread_folder = output_dir / summary["dirName"]
        cached = cache.get(thread_folder)
        multi_version_floor_count = cached.multi_version_floor_count if cached else None
        if multi_version_floor_count is None:
            multi_version_floor_count = _read_multi_version_floor_count(thread_folder)
            if cached is not None:
                cached.multi_version_floor_count = multi_version_floor_count
            if multi_version_floor_count is None:
                multi_version_floor_count = 0
        if multi_version_only and multi_version_floor_count == 0:
            continue
        item = cast(PostVersionThreadSummary, dict(summary))
        item["multiVersionFloorCount"] = multi_version_floor_count
        items.append(item)
    return {"items": items}



def read_thread_summary(
    output_dir: Path,
    metadata_by_key: dict[tuple[int, str], ThreadConfig],
    tid: int,
    raw_aid_key: str,
) -> ThreadSummary:
    parse_aid_key(raw_aid_key)
    thread_folder = output_dir / f"{tid}_{raw_aid_key}"
    if not thread_folder.is_dir():
        raise ThreadNotFoundError("未找到对应备份目录。")
    summary = _thread_summary_for_folder(
        thread_folder,
        metadata_by_key.get((tid, raw_aid_key)),
    )
    if summary is None:
        raise ThreadNotFoundError("未找到对应备份目录。")
    return summary
