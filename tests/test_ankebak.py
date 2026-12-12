from __future__ import annotations

import io
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
import requests
from rich.console import Console

from nga_tools import config as config_module
from nga_tools.backup.image_pipeline import ImageDownloadOutcome
from nga_tools.backup.archive_store import ThreadArchiveStore
from nga_tools.cli import dispatch_command
from nga_tools.commands.ankebak import _jobs_for_threads, backup_auto
from nga_tools.commands.forum import DefaultForumSyncResult
from nga_tools.config import use_config_override
from nga_tools.console import (
    ConsoleReporter,
    WarningCategory,
    report_warning,
    use_reporter,
)
from nga_tools.forum.ankebak_state import (
    AnkebakStateStore,
    ankebak_target_key,
)
from nga_tools.forum.thread_configs import NGAThreadConfigs, ThreadConfig
from nga_tools.ngaclient.client import ForumThread, NGAPageError
from nga_tools.storage import UnsupportedStorageFormatError
from nga_tools.timing import record_timing_label, record_timing_metric, time_section


def _thread_config(tid: int = 101, aid: int | None = 201) -> ThreadConfig:
    thread_config: ThreadConfig = {
        "thread_name": f"thread-{tid}",
        "tid": tid,
    }
    if aid is not None:
        thread_config["aid"] = aid
    return thread_config


def test_hidden_archive_rebuilds_media_and_retries_without_recording_success(
    tmp_path: Path,
) -> None:
    image = "https://img.nga.cn/attachments/mon_202607/22/avatar.png"
    audio = "https://img.nga.cn/attachments/mon_202607/22/track.mp3"
    archive = ThreadArchiveStore(tmp_path / "output/101_201")
    archive.ingest.upsert_page(
        1,
        {"totalPage": 1, "result": [{
            "lou": 0, "pid": 123,
            "content": f'[img]{image}[/img]<audio src="{audio}"></audio>',
        }]},
    )
    with (
        patch("nga_tools.commands.ankebak.sync_default_forum_watch",
              return_value=DefaultForumSyncResult((), 0, 0, 0, 0, 0)),
        patch.object(NGAThreadConfigs, "get_thread_configs", return_value=[_thread_config()]),
        patch("nga_tools.commands.ankebak.backup_thread",
              side_effect=NGAPageError(1, "帖子被设为隐藏")),
        patch("nga_tools.backup.archive_image_processing._download_images",
              side_effect=[
                  ImageDownloadOutcome(0, [{
                      "url": image, "success": False, "save_path": "",
                      "failure_kind": "timeout",
                  }]),
                  ImageDownloadOutcome(1, []),
              ]) as images,
        patch("nga_tools.backup.audio_pipeline.download_audio_tasks",
              return_value={"failed": [], "succeeded": []}) as audios,
        _captured_reporter(),
    ):
        backup_auto({"workers": 1})
        first = archive.state.read_backup_processing_snapshot()
        assert [item.url for item in first.pending_image_retries] == [image]
        assert first.image_state is not None and first.audio_state is not None
        backup_auto({"workers": 1})
        second = archive.state.read_backup_processing_snapshot()

    assert not second.pending_image_retries
    assert second.image_state == first.image_state
    assert second.audio_state == first.audio_state
    assert images.call_args_list == [call(101, 201, [{"url": image}])] * 2
    assert audios.call_count == 1
    assert audios.call_args.args[0] == [{"url": audio}]
    assert not AnkebakStateStore().load_states()


def _forum_thread(
    tid: int = 101,
    aid: int = 201,
    *,
    replies: int = 100,
    lastpost: int = 2000,
) -> ForumThread:
    return {
        "tid": tid,
        "fid": 784,
        "subject": "测试帖",
        "author": "楼主",
        "authorid": aid,
        "postdate": 1000,
        "lastpost": lastpost,
        "replies": replies,
        "forumname": "测试版面",
    }


@contextmanager
def _captured_reporter() -> Iterator[io.StringIO]:
    output = io.StringIO()
    console = Console(
        file=output,
        force_terminal=False,
        color_system=None,
        width=120,
    )
    with use_reporter(ConsoleReporter(console)):
        yield output


class AnkebakStateStoreTest:
    def test_default_store_read_does_not_create_database(
        self,
        tmp_path: Path,
    ) -> None:
        output_dir = tmp_path / "output"
        with patch(
            "nga_tools.forum.ankebak_state.get_config",
            return_value=SimpleNamespace(output_dir=str(output_dir)),
        ):
            store = AnkebakStateStore()
            assert store.load_states() == {}

        assert store.db_path == output_dir / "backup_state.sqlite3"
        assert not store.db_path.exists()
        assert not (output_dir / "forum_threads.sqlite3").exists()

    def test_missing_state_table_is_readonly_until_next_write(
        self,
        tmp_path: Path,
    ) -> None:
        store = AnkebakStateStore(tmp_path / "backup_state.sqlite3")
        completed_at = datetime(2026, 7, 11, 12, tzinfo=timezone.utc)
        store.record_success(
            tid=101,
            aid=201,
            forum_thread=_forum_thread(),
            completed_at=completed_at,
            full_backup=True,
        )
        with sqlite3.connect(store.db_path) as connection:
            connection.execute("DROP TABLE ankebak_thread_state")
            connection.commit()

        with pytest.raises(UnsupportedStorageFormatError):
            store.load_states()
        with sqlite3.connect(store.db_path) as connection:
            table_before_write = connection.execute(
                """
                SELECT 1 FROM sqlite_schema
                WHERE type = 'table' AND name = 'ankebak_thread_state'
                """
            ).fetchone()
        assert table_before_write is None

        store.record_success(
            tid=101,
            aid=201,
            forum_thread=_forum_thread(),
            completed_at=completed_at,
            full_backup=True,
        )
        assert ankebak_target_key(101, 201) in store.load_states()

    def test_records_forum_signature_and_full_success_timestamps(
        self,
        tmp_path: Path,
    ) -> None:
        store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")
        completed_at = datetime(2026, 7, 11, 12, tzinfo=timezone.utc)

        store.record_success(
            tid=101,
            aid=201,
            forum_thread=_forum_thread(),
            completed_at=completed_at,
            full_backup=True,
        )

        state = store.load_states()[ankebak_target_key(101, 201)]
        assert state.forum_replies == 100
        assert state.forum_lastpost == 2000
        assert state.last_backup_success_at == completed_at
        assert state.last_full_backup_success_at == completed_at
        assert state.forum_signature_matches(_forum_thread())

    def test_incremental_success_preserves_full_timestamp(self, tmp_path: Path) -> None:
        store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")
        first = datetime(2026, 7, 1, tzinfo=timezone.utc)
        second = datetime(2026, 7, 2, tzinfo=timezone.utc)
        store.record_success(
            tid=101,
            aid=201,
            forum_thread=_forum_thread(),
            completed_at=first,
            full_backup=True,
        )
        store.record_success(
            tid=101,
            aid=201,
            forum_thread=_forum_thread(replies=101, lastpost=3000),
            completed_at=second,
            full_backup=False,
        )

        state = store.load_states()[ankebak_target_key(101, 201)]
        assert state.last_backup_success_at == second
        assert state.last_full_backup_success_at == first
        assert state.forum_replies == 101
        assert state.forum_lastpost == 3000

    def test_state_without_full_success_runs_full_immediately(
        self,
        tmp_path: Path,
    ) -> None:
        store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")
        completed_at = datetime(2026, 7, 11, tzinfo=timezone.utc)
        store.record_success(
            tid=101,
            aid=201,
            forum_thread=_forum_thread(),
            completed_at=completed_at,
            full_backup=False,
        )

        state = store.load_states()[ankebak_target_key(101, 201)]
        decision = state.full_backup_schedule_decision(completed_at, 168)

        assert decision.should_run
        assert decision.reason == "missing_timestamp"


class AnkebakJobSelectionTest:
    def test_missing_state_runs_immediate_full_backup(self, tmp_path: Path) -> None:
        store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")

        jobs, skipped = _jobs_for_threads(
            [_thread_config()],
            (_forum_thread(),),
            store.load_states(),
            now=datetime(2026, 7, 11, tzinfo=timezone.utc),
            full_backup_interval_hours=168,
        )

        assert [job.mode for job in jobs] == ["full"]
        assert skipped == 0

    def test_unchanged_signature_skips_until_full_is_due(
        self,
        tmp_path: Path,
    ) -> None:
        store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")
        completed_at = datetime(2026, 7, 10, tzinfo=timezone.utc)
        store.record_success(
            tid=101,
            aid=201,
            forum_thread=_forum_thread(),
            completed_at=completed_at,
            full_backup=True,
        )

        with patch(
            "nga_tools.commands.ankebak.backup_local_work_kind",
            return_value=None,
        ):
            jobs, skipped = _jobs_for_threads(
                [_thread_config()],
                (_forum_thread(),),
                store.load_states(),
                now=completed_at + timedelta(hours=24),
                full_backup_interval_hours=168,
            )

        assert jobs == []
        assert skipped == 1

    def test_unchanged_signature_can_run_full_before_deadline(
        self,
        tmp_path: Path,
    ) -> None:
        store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")
        completed_at = datetime(2026, 7, 11, 12, tzinfo=timezone.utc)
        store.record_success(
            tid=101,
            aid=201,
            forum_thread=_forum_thread(),
            completed_at=completed_at,
            full_backup=True,
        )

        jobs, skipped = _jobs_for_threads(
            [_thread_config()],
            (_forum_thread(),),
            store.load_states(),
            now=completed_at + timedelta(hours=120),
            full_backup_interval_hours=168,
        )

        assert [job.mode for job in jobs] == ["full"]
        assert skipped == 0

    def test_changed_signature_uses_incremental_backup(self, tmp_path: Path) -> None:
        store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")
        completed_at = datetime(2026, 7, 10, tzinfo=timezone.utc)
        store.record_success(
            tid=101,
            aid=201,
            forum_thread=_forum_thread(),
            completed_at=completed_at,
            full_backup=True,
        )

        jobs, skipped = _jobs_for_threads(
            [_thread_config()],
            (_forum_thread(replies=101, lastpost=3000),),
            store.load_states(),
            now=completed_at + timedelta(hours=24),
            full_backup_interval_hours=168,
        )

        assert [job.mode for job in jobs] == ["sub"]
        assert skipped == 0

    def test_changed_signature_uses_incremental_backup_for_whole_thread(
        self,
        tmp_path: Path,
    ) -> None:
        store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")
        completed_at = datetime(2026, 7, 10, tzinfo=timezone.utc)
        store.record_success(
            tid=101,
            aid=None,
            forum_thread=_forum_thread(),
            completed_at=completed_at,
            full_backup=True,
        )
        fresh_thread = _forum_thread(replies=101, lastpost=3000)

        with patch(
            "nga_tools.commands.ankebak.backup_local_work_kind",
            return_value=None,
        ):
            jobs, skipped = _jobs_for_threads(
                [_thread_config(aid=None)],
                (fresh_thread,),
                store.load_states(),
                now=completed_at + timedelta(hours=24),
                full_backup_interval_hours=168,
            )

        assert [job.mode for job in jobs] == ["sub"]
        assert jobs[0].fresh_thread == fresh_thread
        assert skipped == 0

    def test_local_pending_work_runs_without_fresh_forum_thread(
        self,
        tmp_path: Path,
    ) -> None:
        store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")
        completed_at = datetime(2026, 7, 10, tzinfo=timezone.utc)
        store.record_success(
            tid=101,
            aid=201,
            forum_thread=_forum_thread(),
            completed_at=completed_at,
            full_backup=True,
        )

        with patch(
            "nga_tools.commands.ankebak.backup_local_work_kind",
            return_value="maintenance",
        ):
            jobs, skipped = _jobs_for_threads(
                [_thread_config()],
                (),
                store.load_states(),
                now=completed_at + timedelta(hours=24),
                full_backup_interval_hours=168,
            )

        assert [job.mode for job in jobs] == ["maintenance"]
        assert skipped == 0


def test_backup_auto_isolates_planning_failure_and_omits_success_detail(
    tmp_path: Path,
) -> None:
    store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")
    completed_at = datetime.fromisoformat(
        (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(
            timespec="milliseconds"
        )
    )
    bad_config = _thread_config(tid=101, aid=201)
    good_config = _thread_config(tid=102, aid=202)
    for tid, aid in ((101, 201), (102, 202)):
        store.record_success(
            tid=tid,
            aid=aid,
            forum_thread=_forum_thread(tid=tid, aid=aid),
            completed_at=completed_at,
            full_backup=True,
        )

    def local_work_side_effect(
        tid: int,
        aid: int | None,
        *,
        now: datetime,
    ) -> str:
        del aid, now
        if tid == 101:
            raise sqlite3.DatabaseError("corrupt archive")
        return "maintenance"

    app_config = SimpleNamespace(
        api_concurrency=4,
        image_concurrency=16,
        audio_concurrency=8,
        backup_configs_workers=1,
        timing_log_enabled=False,
        timing_log_retention_days=7,
        ankebak_full_backup_interval_hours=168,
    )
    forum_result = DefaultForumSyncResult((), 0, 0, 0, 0, 0)
    with (
        patch(
            "nga_tools.commands.ankebak.configure_network_limits_from_args",
            return_value=app_config,
        ),
        patch(
            "nga_tools.commands.ankebak.sync_default_forum_watch",
            return_value=forum_result,
        ),
        patch("nga_tools.commands.ankebak.NGAThreadConfigs") as configs_cls,
        patch(
            "nga_tools.commands.ankebak.AnkebakStateStore",
            return_value=store,
        ),
        patch(
            "nga_tools.commands.ankebak.backup_local_work_kind",
            side_effect=local_work_side_effect,
        ),
        patch("nga_tools.commands.ankebak.maintain_thread_backup") as maintain,
        _captured_reporter() as output,
    ):
        configs_cls.return_value.get_thread_configs.return_value = [
            bad_config,
            good_config,
        ]
        with pytest.raises(SystemExit) as context:
            backup_auto({"workers": 1})

    assert context.value.code == 1
    maintain.assert_called_once_with(
        102,
        202,
        schedule_missing_floor_retries=True,
    )
    states = store.load_states()
    assert states[ankebak_target_key(101, 201)].last_backup_success_at == completed_at
    assert states[ankebak_target_key(102, 202)].last_backup_success_at > completed_at
    output_text = output.getvalue()
    assert "概率/到期完整备份0个" in output_text
    assert "本地检查失败1个" in output_text
    assert "本地维护完成：" not in output_text
    assert "批量ankebak完成：成功1个，失败1个。" in output_text


@pytest.mark.parametrize("enabled", [True, False])
def test_backup_auto_logs_forum_failure_before_starting_threads(enabled: bool) -> None:
    app_config = replace(config_module.load_config(), timing_log_enabled=enabled)
    error = requests.Timeout("筛查超时 Cookie: ngaPassportCid=secret")
    with (
        use_config_override(app_config),
        patch("nga_tools.commands.ankebak.sync_default_forum_watch", side_effect=error),
        patch("nga_tools.commands.ankebak.run_thread_config_batch") as run_batch,
        _captured_reporter() as output,
        pytest.raises(requests.Timeout) as exc_info,
    ):
        dispatch_command({"command": "backup", "action": "auto"})

    assert exc_info.value is error
    assert "任务失败1条" in output.getvalue()
    run_batch.assert_not_called()
    logs = list(Path(app_config.output_dir).glob("batch_timing-*.log"))
    assert len(logs) == int(enabled)
    if enabled:
        summary = logs[0].read_text(encoding="utf-8")
        assert "状态：失败" in summary
        assert "失败阶段：论坛同步" in summary
        assert "命令异常：Timeout，详情：筛查超时" in summary
        assert "secret" not in summary
        assert "批次执行：0.000s" in summary


@pytest.mark.parametrize(
    ("stage", "error"),
    [
        ("_run_thread_configs_parallel", RuntimeError("线程池初始化失败")),
        ("_run_thread_configs_parallel", KeyboardInterrupt()),
        ("_print_thread_batch_summary", RuntimeError("打印汇总失败")),
    ],
)
def test_backup_auto_preserves_one_log_on_batch_interruption(
    stage: str, error: BaseException
) -> None:
    app_config = replace(config_module.load_config(), timing_log_enabled=True)
    with (
        use_config_override(app_config),
        patch(
            "nga_tools.commands.ankebak.sync_default_forum_watch",
            return_value=DefaultForumSyncResult((), 0, 0, 0, 0, 0),
        ),
        patch.object(
            NGAThreadConfigs,
            "get_thread_configs",
            return_value=[_thread_config(), _thread_config(102, 202)],
        ),
        patch("nga_tools.commands.ankebak.backup_thread"),
        patch(f"nga_tools.commands.thread_batch.{stage}", side_effect=error),
        _captured_reporter(),
        pytest.raises(type(error)) as caught,
    ):
        backup_auto({"workers": 2})
    assert caught.value is error
    (log,) = Path(app_config.output_dir).glob("batch_timing-*.log")
    summary = log.read_text(encoding="utf-8")
    if stage == "_print_thread_batch_summary":
        assert "帖子：总数2，成功2，失败0" in summary
    else:
        assert "帖子：批次中断，未完成统计" in summary
        assert "失败阶段：批次执行" in summary
        assert f"命令异常：{type(error).__name__}" in summary


@pytest.mark.parametrize("has_config", [True, False])
def test_backup_auto_logs_no_jobs(has_config: bool) -> None:
    app_config = replace(config_module.load_config(), timing_log_enabled=True)
    with (
        use_config_override(app_config),
        patch(
            "nga_tools.commands.ankebak.sync_default_forum_watch",
            return_value=DefaultForumSyncResult((), 0, 0, 0, 0, 0),
        ),
        patch("nga_tools.commands.ankebak.NGAThreadConfigs") as configs,
        patch("nga_tools.commands.ankebak._jobs_for_threads", return_value=([], 1)),
        patch("nga_tools.commands.ankebak.run_thread_config_batch") as run_batch,
        _captured_reporter() as output,
    ):
        configs.return_value.get_thread_configs.return_value = (
            [_thread_config()] if has_config else []
        )
        backup_auto({})

    run_batch.assert_not_called()
    (path,) = Path(app_config.output_dir).glob("batch_timing-*.log")
    summary = path.read_text(encoding="utf-8")
    reason = "没有需要执行的ankebak任务。" if has_config else "没有找到任何帖子配置。"
    assert reason in output.getvalue()
    assert f"无任务原因：{reason}" in summary
    assert "帖子：总数0，成功0，失败0" in summary
    assert "状态：完成（无任务）" in summary
    assert "批次执行：0.000s" in summary


def test_backup_auto_retains_failure_detail_and_reports_partial_errors() -> None:
    app_config = replace(config_module.load_config(), timing_log_enabled=True)
    root = Path(app_config.output_dir)
    thread = root / "101_201"

    def fail(*args: object, **kwargs: object) -> None:
        record_timing_label("缺失楼修补路径", "incremental_fetch_failed")
        with time_section("缺失楼定点原帖抓取"):
            raise RuntimeError("抓取超时 nga_passport_cid=secret")

    def recover(*args: object, **kwargs: object) -> None:
        record_timing_metric("音频下载失败/http_4xx", 2)
        record_timing_metric("图片下载失败/image_validation", 1)
        report_warning(
            WarningCategory.AUDIO_DOWNLOAD,
            "校验未通过 https://img.nga.cn/a.mp3?token=private（HTTP 404）",
        )
        with pytest.raises(ValueError), time_section("图片引用清单增量更新"):
            raise ValueError("改为完整重建")

    with (
        use_config_override(app_config),
        patch(
            "nga_tools.commands.ankebak.sync_default_forum_watch",
            return_value=DefaultForumSyncResult((), 0, 0, 0, 0, 0),
        ),
        patch("nga_tools.commands.ankebak.NGAThreadConfigs") as configs,
        patch("nga_tools.commands.ankebak.backup_thread") as backup,
        _captured_reporter() as output,
    ):
        configs.return_value.get_thread_configs.return_value = [_thread_config()]
        backup.side_effect = fail
        with pytest.raises(SystemExit) as exc_info:
            backup_auto({})
        assert exc_info.value.code == 1
        assert not AnkebakStateStore().load_states()
        (first_summary,) = root.glob("batch_timing-*.log")
        (first_log,) = thread.glob("timing-*.log")
        backup.side_effect = recover
        backup_auto({})

    (second_summary,) = set(root.glob("batch_timing-*.log")) - {first_summary}
    (second_log,) = set(thread.glob("timing-*.log")) - {first_log}
    first = first_summary.read_text(encoding="utf-8")
    second = second_summary.read_text(encoding="utf-8")
    assert "补楼抓取失败：1" in first
    assert "线程异常：1" in first
    assert "预期图片下载失败：1\n- image_validation: 1" in second
    assert "预期音频下载失败：2\n- http_4xx: 2" in second
    assert "- 图片引用清单增量更新: 1" in second
    failed_log = first_log.read_text(encoding="utf-8")
    assert failed_log.count("抓取超时") == 1
    assert "RuntimeError" in failed_log
    assert "secret" not in failed_log
    assert "secret" not in output.getvalue()
    for path in (second_log, thread / "warnings.log"):
        text = path.read_text(encoding="utf-8")
        assert "抓取超时" not in text
        assert "校验未通过 https://img.nga.cn/a.mp3（HTTP 404）" in text
        assert "private" not in text


def test_backup_auto_completes_backups_after_author_screening_status_error(
    tmp_path: Path,
) -> None:
    app_config = replace(
        config_module.load_config(),
        output_dir=str(tmp_path / "output"),
        thread_config_file=str(tmp_path / "thread_configs.json"),
        api_concurrency=2,
        image_concurrency=1,
        audio_concurrency=1,
        timing_log_enabled=False,
    )
    existing_config = {
        **_thread_config(tid=103, aid=203),
        "description": "保留已有配置",
    }
    Path(app_config.thread_config_file).write_text(
        json.dumps({"ThreadList": [existing_config]}, ensure_ascii=False),
        encoding="utf-8",
    )
    watch_path = tmp_path / "forum_watch_configs.json"
    watch_path.write_text(
        json.dumps(
            {
                "ForumWatchList": [
                    {
                        "watch_name": "测试版面",
                        "fid": 784,
                        "pages": 1,
                        "min_replies": 1,
                        "min_author_lous": 1,
                        "keywords": ["测试帖"],
                        "name_template": "thread-{tid}",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    page_requests: list[tuple[int, int]] = []

    def request(
        _session: requests.Session,
        method: str,
        url: str,
        **kwargs: object,
    ) -> requests.Response:
        assert method == "POST"
        data = kwargs["data"]
        assert isinstance(data, dict)
        if "__lib=subject" in url:
            payload: dict[str, object] = {
                "code": 0,
                "fid": 784,
                "forumname": "测试版面",
                "currentPage": 1,
                "totalPage": 1,
                "perPage": 2,
                "total": 2,
                "result": {
                    "data": [
                        _forum_thread(tid=101, aid=201),
                        _forum_thread(tid=102, aid=202),
                    ]
                },
            }
        else:
            assert "__lib=post" in url
            tid, aid = int(data["tid"]), int(data["authorid"])
            page_requests.append((tid, aid))
            if tid == 101:
                payload = {"code": 2048, "msg": "帖子审核未通过"}
            else:
                assert (tid, aid) in {(102, 202), (103, 203)}
                payload = {
                    "code": 0,
                    "currentPage": 1,
                    "totalPage": 1,
                    "vrows": 1,
                    "result": [
                        {
                            "lou": 1,
                            "pid": tid * 10 + 1,
                            "authorid": aid,
                            "postdate": 1000,
                            "content": "正常备份正文",
                        }
                    ],
                }
        response = requests.Response()
        response.status_code = 200
        response.encoding = "utf-8"
        response._content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return response

    with (
        use_config_override(app_config),
        patch("requests.sessions.Session.request", autospec=True, side_effect=request),
        _captured_reporter() as output,
    ):
        backup_auto({"watch_config": str(watch_path), "workers": 1})

        configs = NGAThreadConfigs().get_thread_configs()
        assert {config["tid"] for config in configs} == {102, 103}
        assert next(config for config in configs if config["tid"] == 103) == existing_config
        states = AnkebakStateStore().load_states()
        assert set(states) == {
            ankebak_target_key(102, 202),
            ankebak_target_key(103, 203),
        }
        for tid, aid in ((102, 202), (103, 203)):
            archive = ThreadArchiveStore(Path(app_config.output_dir) / f"{tid}_{aid}")
            records = archive.posts.read_latest_post_records()
            assert len(records) == 1
            post = records[0]["post"]
            assert post is not None
            assert post["content"] == "正常备份正文"

    assert sorted(page_requests) == [(101, 201), (102, 202), (102, 202), (103, 203)]
    assert "帖子审核未通过" in output.getvalue()
    assert "批量ankebak完成：成功2个，失败0个。" in output.getvalue()


@pytest.mark.parametrize(
    ("error_code", "status_message"),
    [(44, "此帖子被锁定"), (2048, "帖子审核未通过")],
)
def test_backup_auto_keeps_abnormal_thread_watermark_and_completes_others(
    tmp_path: Path,
    error_code: int,
    status_message: str,
) -> None:
    store = AnkebakStateStore(tmp_path / "forum_threads.sqlite3")
    completed_at = datetime.fromisoformat(
        (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(
            timespec="milliseconds"
        )
    )
    abnormal_config = _thread_config(tid=101, aid=201)
    good_config = _thread_config(tid=102, aid=202)
    for tid, aid in ((101, 201), (102, 202)):
        store.record_success(
            tid=tid,
            aid=aid,
            forum_thread=_forum_thread(tid=tid, aid=aid),
            completed_at=completed_at,
            full_backup=True,
        )

    app_config = SimpleNamespace(
        api_concurrency=4,
        image_concurrency=16,
        audio_concurrency=8,
        backup_configs_workers=1,
        timing_log_enabled=False,
        timing_log_retention_days=7,
        ankebak_full_backup_interval_hours=168,
    )
    forum_result = DefaultForumSyncResult((), 0, 0, 0, 0, 0)

    def maintain_side_effect(
        tid: int,
        aid: int | None,
        *,
        schedule_missing_floor_retries: bool,
    ) -> None:
        assert schedule_missing_floor_retries is True
        if tid == 101:
            raise NGAPageError(error_code, status_message)
        assert (tid, aid) == (102, 202)

    with (
        patch(
            "nga_tools.commands.ankebak.configure_network_limits_from_args",
            return_value=app_config,
        ),
        patch(
            "nga_tools.commands.ankebak.sync_default_forum_watch",
            return_value=forum_result,
        ),
        patch("nga_tools.commands.ankebak.NGAThreadConfigs") as configs_cls,
        patch(
            "nga_tools.commands.ankebak.AnkebakStateStore",
            return_value=store,
        ),
        patch(
            "nga_tools.commands.ankebak.backup_local_work_kind",
            return_value="maintenance",
        ),
        patch(
            "nga_tools.commands.ankebak.maintain_thread_backup",
            side_effect=maintain_side_effect,
        ) as maintain,
        _captured_reporter() as output,
    ):
        configs_cls.return_value.get_thread_configs.return_value = [
            abnormal_config,
            good_config,
        ]
        backup_auto({"workers": 1})

    maintain.assert_has_calls(
        [
            call(101, 201, schedule_missing_floor_retries=True),
            call(102, 202, schedule_missing_floor_retries=True),
        ]
    )
    states = store.load_states()
    assert states[ankebak_target_key(101, 201)].last_backup_success_at == completed_at
    assert states[ankebak_target_key(102, 202)].last_backup_success_at > completed_at
    output_text = output.getvalue()
    assert "批量ankebak完成：成功1个，状态异常1个，失败0个。" in output_text
