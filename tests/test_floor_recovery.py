from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from nga_tools.backup import archive
from nga_tools.backup.archive_store import ThreadArchiveStore
from nga_tools.commands.ankebak import backup_auto
from nga_tools.commands.forum import DefaultForumSyncResult
from nga_tools.forum.ankebak_state import AnkebakStateStore
from nga_tools.forum.thread_configs import NGAThreadConfigs
from nga_tools.ngaclient.client import NGAPageError, PageData
from nga_tools.timing import use_timing_log
from tests.test_floor_map import FakeClient


def _post(lou: int, pid: int, uid: int = 456) -> dict[str, object]:
    return {"lou": lou, "pid": pid, "author": {"uid": uid}, "content": f"正文{pid}"}


class _RecoveryClient(FakeClient):
    def __init__(self) -> None:
        self.original = [_post(10, 1001), _post(12, 1003)]
        self.author = [_post(1, 1001), _post(3, 1003)]
        self.vrows = 4
        self.error: Exception | None = None
        super().__init__({1: {"result": self.original}})

    def get_page(self, tid: int, aid: int | None, page: int) -> PageData:
        if aid is None:
            if self.error is not None:
                raise self.error
            return super().get_page(tid, aid, page)
        return {
            "totalPage": 1,
            "currentPage": page,
            "vrows": self.vrows,
            "result": self.author,
        }

    def clear_page_cache(self) -> int:
        return 0


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> _RecoveryClient:
    client = _RecoveryClient()
    monkeypatch.setattr(archive, "NGAClient", lambda: client)
    return client


@pytest.fixture
def store(tmp_path: Path) -> ThreadArchiveStore:
    return ThreadArchiveStore(tmp_path / "output" / "123_456")


@pytest.mark.parametrize("full", [True, False])
def test_recovery_rolls_back_map_and_body_together(
    client: _RecoveryClient, store: ThreadArchiveStore, full: bool
) -> None:
    archive.backup_thread(123, 456)
    before = store.state.read_backup_processing_snapshot()
    previous_map = store.floor_maps.read_floor_map()
    client.original.insert(1, _post(11, 2002, -1))
    with store.write_connection() as connection:
        connection.execute(
            """
            CREATE TRIGGER fail_metadata BEFORE INSERT ON post_latest_metadata
            WHEN NEW.pid = 2002
            BEGIN SELECT RAISE(ABORT, '模拟正文元数据写入失败'); END
            """
        )
    with pytest.raises(sqlite3.IntegrityError, match="模拟正文元数据写入失败"):
        if full:
            archive.backup_thread(123, 456, force_processing=True)
        else:
            archive.maintain_thread_backup(123, 456)

    after = store.state.read_backup_processing_snapshot()
    assert after.change_state == before.change_state
    assert after.pending_missing_floor_retries == before.pending_missing_floor_retries
    assert store.floor_maps.read_floor_map() == previous_map
    assert [r["lou"] for r in store.posts.read_latest_post_records()] == [1, 3]

    with store.write_connection() as connection:
        connection.execute("DROP TRIGGER fail_metadata")
    archive.maintain_thread_backup(123, 456)
    assert not store.state.read_backup_processing_snapshot().pending_missing_floor_retries
    assert [r["lou"] for r in store.posts.read_latest_post_records()] == [1, 2, 3]


@pytest.mark.parametrize("force", [False, True])
def test_missing_body_with_recovered_map_is_retried(
    client: _RecoveryClient, store: ThreadArchiveStore, force: bool
) -> None:
    archive.backup_thread(123, 456)
    with store.write_connection() as connection, connection:
        connection.execute(
            "UPDATE floor_map_entries SET original_pid = 2002 WHERE author_lou = 2"
        )
    store.state.replace_pending_missing_floor_retries(())
    assert archive.backup_local_work_kind(123, 456) == "maintenance"
    client.original.insert(1, _post(11, 2002, -1))
    if force:
        archive.backup_thread(123, 456, force_processing=True)
    else:
        archive.maintain_thread_backup(123, 456)
    floor_map = store.floor_maps.read_floor_map()
    assert floor_map is not None
    assert floor_map.entries[1]["original_pid"] == 2002
    assert [r["pid"] for r in store.posts.read_latest_post_records()] == [
        1001, 2002, 1003
    ]
    assert not store.floor_maps.read_repairable_recovered_missing_floor_entries()
    assert archive.backup_local_work_kind(123, 456) is None


def test_missing_body_without_remote_content_stays_pending(
    client: _RecoveryClient, store: ThreadArchiveStore
) -> None:
    archive.backup_thread(123, 456)
    with store.write_connection() as connection, connection:
        connection.execute(
            "UPDATE floor_map_entries SET original_pid = 2002 WHERE author_lou = 2"
        )
    store.state.replace_pending_missing_floor_retries(())
    client.page_calls.clear()
    archive.maintain_thread_backup(123, 456)
    assert client.page_calls == [1]
    floor_map = store.floor_maps.read_floor_map()
    assert floor_map is not None
    assert floor_map.entries[1] == {"author_lou": 2, "original_lou": 11, "pid": None}
    pending = store.state.read_backup_processing_snapshot().pending_missing_floor_retries
    assert [retry.author_lou for retry in pending] == [2]


@pytest.mark.parametrize("mode", ["full", "exact", "candidate"])
@pytest.mark.parametrize(
    "error",
    [NGAPageError(None, "帖子被设为隐藏"), RuntimeError("原帖抓取失败")],
)
def test_original_page_errors_reach_batch_without_changing_retry_history(
    client: _RecoveryClient, store: ThreadArchiveStore, mode: str, error: Exception
) -> None:
    if mode == "candidate":
        client.original[1] = _post(13, 1003)
    archive.backup_thread(123, 456)
    before = store.state.read_backup_processing_snapshot()
    client.error = error
    with pytest.raises(type(error)) as raised:
        if mode == "full":
            archive.backup_thread(123, 456, force_processing=True)
        else:
            archive.maintain_thread_backup(123, 456)
    assert raised.value is error
    after = store.state.read_backup_processing_snapshot()
    assert after.pending_missing_floor_retries == before.pending_missing_floor_retries
    assert after.floor_state == before.floor_state
    assert after.change_state == before.change_state


@pytest.mark.parametrize("candidate", [False, True])
def test_hidden_thread_during_recovery_does_not_advance_success(
    client: _RecoveryClient, store: ThreadArchiveStore, candidate: bool
) -> None:
    if candidate:
        client.original[1] = _post(13, 1003)
    archive.backup_thread(123, 456)
    watermark = AnkebakStateStore()
    watermark.record_success(
        tid=123,
        aid=456,
        forum_thread=None,
        completed_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        full_backup=True,
    )
    before = watermark.load_states()
    client.error = NGAPageError(None, "帖子被设为隐藏")
    with (
        patch(
            "nga_tools.commands.ankebak.sync_default_forum_watch",
            return_value=DefaultForumSyncResult((), 0, 0, 0, 0, 0),
        ),
        patch.object(
            NGAThreadConfigs,
            "get_thread_configs",
            return_value=[{"thread_name": "测试", "tid": 123, "aid": 456}],
        ),
    ):
        backup_auto({"workers": 1})
    assert watermark.load_states() == before
    warning = (store.thread_folder / "warnings.log").read_text(encoding="utf-8")
    assert "帖子被设为隐藏" in warning
    summary = next(store.thread_folder.parent.glob("batch_timing-*.log"))
    assert "补楼抓取失败：1" in summary.read_text(encoding="utf-8")


def test_tail_waits_for_new_anchor_without_rebuilding_or_advancing_retries(
    client: _RecoveryClient, store: ThreadArchiveStore, tmp_path: Path
) -> None:
    client.vrows = 5
    client.original.insert(1, _post(11, 2002, -1))
    archive.backup_thread(123, 456)
    before = store.state.read_backup_processing_snapshot().pending_missing_floor_retries
    assert [r.author_lou for r in before] == [4]
    assert archive.backup_local_work_kind(123, 456) is None
    client.page_calls.clear()
    with (
        patch("nga_tools.backup.archive_processing.build_floor_map") as build,
        use_timing_log(tmp_path / "timing.log", task_name="测试") as timing,
    ):
        archive.backup_thread_sub(123, 456)
        build.assert_not_called()
    assert timing is not None
    text = timing.path.read_text(encoding="utf-8")
    assert "指标：本次重试缺失楼数，值：0" in text
    assert "指标：缺少定位点楼数，值：1" in text
    assert not client.page_calls
    assert store.state.read_backup_processing_snapshot().pending_missing_floor_retries == before
    client.vrows = 6
    client.author.append(_post(5, 1005))
    client.original.extend([_post(13, 2004, -1), _post(14, 1005)])
    archive.backup_thread_sub(123, 456, schedule_missing_floor_retries=True)
    assert not store.state.read_backup_processing_snapshot().pending_missing_floor_retries
    assert [r["pid"] for r in store.posts.read_latest_post_records()] == [
        1001, 2002, 1003, 2004, 1005
    ]


def test_exact_retry_works_alongside_unlocatable_tail(
    client: _RecoveryClient, store: ThreadArchiveStore, tmp_path: Path
) -> None:
    client.vrows = 5
    archive.backup_thread(123, 456)
    before = store.state.read_backup_processing_snapshot().pending_missing_floor_retries
    assert [r.author_lou for r in before] == [2, 4]
    assert archive.backup_local_work_kind(123, 456) == "maintenance"
    client.original.insert(1, _post(11, 2002, -1))
    with use_timing_log(tmp_path / "timing.log", task_name="测试") as timing:
        archive.maintain_thread_backup(123, 456)
    assert timing is not None
    text = timing.path.read_text(encoding="utf-8")
    assert "指标：本次重试缺失楼数，值：1" in text
    assert "指标：缺少定位点楼数，值：1" in text
    assert "incremental_exact" in text
    assert store.state.read_backup_processing_snapshot().pending_missing_floor_retries == before[1:]
    assert archive.backup_local_work_kind(123, 456) is None


def test_candidate_fallback_records_one_retry(
    client: _RecoveryClient, tmp_path: Path
) -> None:
    client.original[1] = _post(13, 1003)
    archive.backup_thread(123, 456)
    assert archive.backup_local_work_kind(123, 456) == "maintenance"
    with use_timing_log(tmp_path / "timing.log", task_name="测试") as timing:
        archive.maintain_thread_backup(123, 456)
    assert timing is not None
    text = timing.path.read_text(encoding="utf-8")
    assert "full_fallback_candidate" in text
    assert text.count("指标：本次重试缺失楼数，值：1") == 1
