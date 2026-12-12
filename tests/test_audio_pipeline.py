from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from nga_tools.backup.archive_store import ThreadArchiveStore
from nga_tools.backup.audio_pipeline import maintain_archived_audio
from nga_tools.backup.audio_store import AudioDownloadTask
from nga_tools.backup.processing_state import AudioProcessingState, PendingMediaRetry
from nga_tools.console import use_warning_log
from nga_tools.core.downloads import DownloadSummary
from nga_tools.timing import use_timing_log


def _audio_url(name: str) -> str:
    return (
        "https://img.nga.178.com/attachments/"
        f"mon_202607/15/{name}.mp3"
    )


def _page(content: str, *, pid: int = 1001) -> dict[str, object]:
    return {
        "currentPage": 1,
        "totalPage": 1,
        "result": [{"lou": 1, "pid": pid, "content": content}],
    }


def _successful_downloads(
    tasks: list[AudioDownloadTask],
    **_kwargs: object,
) -> DownloadSummary:
    return {
        "succeeded": [
            {
                "url": task["url"],
                "save_path": f"/audio/{index}.mp3",
                "success": True,
            }
            for index, task in enumerate(tasks)
        ],
        "failed": [],
    }


def test_audio_pipeline_scans_all_versions_then_only_new_versions(
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "output"
    store = ThreadArchiveStore(output_root / "123_456")
    first_url = _audio_url("first")
    second_url = _audio_url("second")
    third_url = _audio_url("third")
    store.ingest.upsert_page(
        1,
        _page(f'<audio src="{first_url}"></audio>'),
        observed_at="2026-07-15T00:00:00+00:00",
    )
    store.ingest.upsert_page(
        1,
        _page(f'<audio src="{second_url}"></audio>'),
        observed_at="2026-07-15T01:00:00+00:00",
    )

    with patch(
        "nga_tools.backup.audio_pipeline.download_audio_tasks",
        side_effect=_successful_downloads,
    ) as download_mock:
        first_result = maintain_archived_audio(123, 456, store, force=False)

    assert first_result.full_scan
    assert first_result.scanned_post_versions == 2
    assert first_result.discovered_urls == 2
    assert {task["url"] for task in download_mock.call_args.args[0]} == {
        first_url,
        second_url,
    }
    first_snapshot = store.state.read_backup_processing_snapshot()
    assert first_snapshot.audio_state is not None
    assert (
        first_snapshot.audio_state.processed_max_post_version_id
        == store.posts.max_post_version_id()
    )

    store.ingest.upsert_page(
        1,
        _page(f'<audio src="{third_url}"></audio>'),
        observed_at="2026-07-15T02:00:00+00:00",
    )
    with patch(
        "nga_tools.backup.audio_pipeline.download_audio_tasks",
        side_effect=_successful_downloads,
    ) as download_mock:
        second_result = maintain_archived_audio(123, 456, store, force=False)

    assert not second_result.full_scan
    assert second_result.scanned_post_versions == 1
    assert download_mock.call_args.args[0] == [{"url": third_url}]


def test_audio_pipeline_current_state_skips_all_noop_work(
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "output"
    store = ThreadArchiveStore(output_root / "123_456")
    store.ingest.upsert_page(
        1,
        _page("plain text"),
        observed_at="2026-07-15T00:00:00+00:00",
    )
    maintain_archived_audio(123, 456, store, force=False)
    before = store.state.read_backup_processing_snapshot()
    assert before.audio_state is not None
    timing_path = tmp_path / "audio-noop.timing.log"

    with (
        patch.object(
            store.posts,
            "read_post_version_contents",
            side_effect=AssertionError("unexpected version scan"),
        ),
        patch(
            "nga_tools.backup.audio_pipeline.audio_mappings_for_urls",
            side_effect=AssertionError("unexpected mapping lookup"),
        ),
        patch(
            "nga_tools.backup.audio_pipeline.download_audio_tasks",
            side_effect=AssertionError("unexpected download"),
        ),
        patch.object(
            store.state,
            "commit_audio_processing_state",
            side_effect=AssertionError("unexpected state commit"),
        ),
        use_timing_log(
            timing_path,
            task_name="audio noop",
        ) as timing_log,
    ):
        assert timing_log is not None
        result = maintain_archived_audio(
            123,
            456,
            store,
            force=False,
            processing_snapshot=before,
        )

    after = store.state.read_backup_processing_snapshot()
    timing_text = timing_log.path.read_text(encoding="utf-8")
    assert result.committed
    assert not result.full_scan
    assert result.scanned_post_versions == 0
    assert after.audio_state is not None
    assert after.audio_state.completed_at == before.audio_state.completed_at
    assert "标签：音频引用扫描模式，值：hit\n" in timing_text
    assert "阶段：历史帖子版本音频引用扫描，开始时间：" not in timing_text
    assert "阶段：音频本地映射校验，开始时间：" not in timing_text
    assert "阶段：音频处理状态提交，开始时间：" not in timing_text


def test_audio_extractor_upgrade_recovers_new_domain_without_bypassing_backoff(
    tmp_path: Path,
) -> None:
    store = ThreadArchiveStore(tmp_path / "output" / "123_456")
    old = _audio_url("delayed")
    alias = old.replace("img.nga.178.com", "img.nga.cn")
    new_url = _audio_url("new").replace("img.nga.178.com", "img.nga.cn")
    first_seen = "2026-07-25T00:00:00+00:00"
    store.ingest.upsert_page(
        1,
        _page(f'<audio src="{alias}"></audio><audio src="{new_url}"></audio>'),
        observed_at=first_seen,
    )
    store.ingest.upsert_page(
        1, _page("更新后的正文"), observed_at="2026-07-26T00:00:00+00:00"
    )
    old_state = AudioProcessingState(
        format_version=1,
        extractor_version=1,
        processed_max_post_version_id=store.posts.max_post_version_id(),
        completed_at=first_seen,
    )
    now = datetime.now(timezone.utc)
    pending = PendingMediaRetry(old, now, "http_4xx", 404)
    assert store.state.commit_audio_processing_state(old_state, (pending,))
    with patch(
        "nga_tools.backup.audio_pipeline.download_audio_tasks",
        side_effect=_successful_downloads,
    ) as downloads:
        result = maintain_archived_audio(123, 456, store, force=False)
    assert result.full_scan
    assert result.scanned_post_versions == 2
    assert downloads.call_args.args[0] == [{"url": new_url}]
    snapshot = store.state.read_backup_processing_snapshot()
    assert snapshot.audio_state is not None
    assert snapshot.audio_state.extractor_version > old_state.extractor_version
    assert snapshot.pending_audio_retries == (pending,)


def test_audio_aliases_share_download_and_pending_record(tmp_path: Path) -> None:
    store = ThreadArchiveStore(tmp_path / "output" / "123_456")
    old = _audio_url("song")
    alias = old.replace("img.nga.178.com", "img.nga.cn")
    store.ingest.upsert_page(
        1,
        _page(f'<audio src="{old}"></audio><audio src="{alias}"></audio>'),
        observed_at="2026-07-25T00:00:00+00:00",
    )
    with patch(
        "nga_tools.backup.audio_pipeline.download_audio_tasks",
        side_effect=_successful_downloads,
    ) as downloads:
        result = maintain_archived_audio(123, 456, store, force=False)
    assert result.attempted_urls == 1
    assert len(downloads.call_args.args[0]) == 1
    state = store.state.read_backup_processing_snapshot().audio_state
    assert state is not None
    queued = PendingMediaRetry(old, datetime.now(timezone.utc), "http_4xx", 404)
    assert store.state.commit_audio_processing_state(
        state, (queued, PendingMediaRetry(alias, None, None, None))
    )
    with patch("nga_tools.backup.audio_pipeline.download_audio_tasks") as downloads:
        maintain_archived_audio(123, 456, store, force=False)
        downloads.assert_not_called()
        assert store.state.read_backup_processing_snapshot().pending_audio_retries == (queued,)
        with patch(
            "nga_tools.backup.audio_pipeline.audio_mappings_for_urls",
            return_value={old: object()},
        ):
            maintain_archived_audio(123, 456, store, force=True)
        downloads.assert_not_called()
        assert not store.state.read_backup_processing_snapshot().pending_audio_retries


def test_audio_pipeline_persists_failure_and_force_retries_it(
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "output"
    store = ThreadArchiveStore(output_root / "123_456")
    url = _audio_url("missing")
    store.ingest.upsert_page(
        1,
        _page(f'<audio src="{url}"></audio>'),
        observed_at="2026-07-15T00:00:00+00:00",
    )

    failed: DownloadSummary = {
        "succeeded": [],
        "failed": [
            {
                "url": url,
                "save_path": "",
                "success": False,
                "failure_kind": "http_4xx",
                "http_status": 404,
            }
        ],
    }
    warning_path = tmp_path / "warnings.log"
    with (
        patch(
            "nga_tools.backup.audio_pipeline.download_audio_tasks",
            return_value=failed,
        ),
        use_warning_log(warning_path),
        use_timing_log(tmp_path / "audio.log", task_name="音频失败") as timing,
    ):
        maintain_archived_audio(123, 456, store, force=False)

    assert timing is not None
    assert "指标：音频下载失败/http_4xx，值：1" in timing.path.read_text(encoding="utf-8")
    assert "HTTP 404" in warning_path.read_text(encoding="utf-8")
    snapshot = store.state.read_backup_processing_snapshot()
    assert len(snapshot.pending_audio_retries) == 1
    retry = snapshot.pending_audio_retries[0]
    assert retry.url == url
    assert retry.failure_kind == "http_4xx"
    assert retry.http_status == 404
    assert retry.last_attempt_at is not None
    assert retry.last_attempt_at.tzinfo is not None

    with (
        patch(
            "nga_tools.backup.audio_pipeline.datetime.datetime"
        ) as datetime_mock,
        patch(
            "nga_tools.backup.audio_pipeline.download_audio_tasks",
            side_effect=_successful_downloads,
        ) as download_mock,
    ):
        datetime_mock.now.return_value = datetime(
            2026,
            7,
            15,
            tzinfo=timezone.utc,
        )
        maintain_archived_audio(123, 456, store, force=True)

    assert download_mock.call_args.args[0] == [{"url": url}]
    assert store.state.read_backup_processing_snapshot().pending_audio_retries == ()
