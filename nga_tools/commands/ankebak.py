from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from time import perf_counter
from typing import Literal

from nga_tools.backup.archive import (
    backup_local_work_kind,
    backup_thread,
    backup_thread_sub,
    maintain_archived_media,
    maintain_thread_backup,
)
from nga_tools.backup.image_validation import (
    ImageValidationCache,
    use_image_validation_cache,
)
from nga_tools.commands.forum import sync_default_forum_watch
from nga_tools.commands.network import configure_network_limits_from_args
from nga_tools.commands.thread_batch import run_thread_config_batch
from nga_tools.commands.types import CommandArgs, optional_bool, optional_int
from nga_tools.config import AppConfig, get_config
from nga_tools.console import WarningCategory, report_info, report_warning
from nga_tools.core.paths import batch_timing_log_path
from nga_tools.forum.ankebak_state import (
    AnkebakStateStore,
    AnkebakThreadState,
    ankebak_target_key,
)
from nga_tools.forum.thread_configs import (
    NGAThreadConfigs,
    ThreadConfig,
    thread_config_aid,
    thread_config_tid,
)
from nga_tools.forum.timing import ForumSyncTimingSnapshot
from nga_tools.timing import write_batch_timing_summary
from nga_tools.ngaclient.client import (
    ForumThread,
    NGAPageError,
    is_thread_status_abnormal_error,
)
from nga_tools.ngaclient.session import ThreadLocalAPISessionPool, use_api_session
from nga_tools.ngaclient.api_runtime import use_api_runtime
from nga_tools.core.image_download_runtime import (
    use_audio_download_runtime,
    use_image_download_runtime,
)
from nga_tools.core.sqlite import use_backup_sqlite_concurrency
from nga_tools.backup.image_index_writer import use_image_index_writer
from nga_tools.backup.image_store_metrics import use_image_store_metrics
from nga_tools.backup.image_store import use_image_download_coordination
from nga_tools.backup.image_store_runtime import (
    effective_image_store_workers,
    use_image_store_runtime,
)


AnkebakMode = Literal["full", "sub", "maintenance"]


@dataclass(frozen=True)
class AnkebakJob:
    thread_config: ThreadConfig
    mode: AnkebakMode | None
    fresh_thread: ForumThread | None
    planning_error: Exception | None = None


def _worker_count(args: CommandArgs, default_worker_count: int) -> int:
    worker_arg = optional_int(args, "workers")
    return default_worker_count if worker_arg is None else worker_arg


def _jobs_for_threads(
    thread_configs: list[ThreadConfig],
    fresh_threads: tuple[ForumThread, ...],
    states: dict[str, AnkebakThreadState],
    *,
    now: datetime,
    full_backup_interval_hours: int,
) -> tuple[list[AnkebakJob], int]:
    fresh_by_tid = {thread["tid"]: thread for thread in fresh_threads}
    jobs: list[AnkebakJob] = []
    skipped_count = 0

    for thread_config in thread_configs:
        tid = thread_config_tid(thread_config)
        aid = thread_config_aid(thread_config)
        state = states.get(ankebak_target_key(tid, aid))
        fresh_thread = fresh_by_tid.get(tid)
        if (
            fresh_thread is not None
            and aid is not None
            and fresh_thread["authorid"] != aid
        ):
            fresh_thread = None

        if state is None or state.full_backup_schedule_decision(
            now,
            full_backup_interval_hours,
        ).should_run:
            jobs.append(AnkebakJob(thread_config, "full", fresh_thread))
            continue

        if fresh_thread is not None and not state.forum_signature_matches(
            fresh_thread
        ):
            jobs.append(AnkebakJob(thread_config, "sub", fresh_thread))
            continue

        try:
            local_work = backup_local_work_kind(tid, aid, now=now)
        except Exception as error:
            jobs.append(
                AnkebakJob(
                    thread_config,
                    None,
                    fresh_thread,
                    planning_error=error,
                )
            )
            continue
        if local_work == "refresh":
            jobs.append(AnkebakJob(thread_config, "sub", fresh_thread))
        elif local_work == "maintenance":
            jobs.append(AnkebakJob(thread_config, "maintenance", fresh_thread))
        else:
            skipped_count += 1

    return jobs, skipped_count


@dataclass
class _AutoBackupTiming:
    started_at: datetime
    wall_start: float
    stage: str = "网络初始化"
    forum_seconds: float | None = None
    forum_timing: ForumSyncTimingSnapshot | None = None
    planning_start: float | None = None
    planning_seconds: float | None = None
    water_level_seconds: float | None = None
    batch_start: float | None = None
    summary_written: bool = False

    def mark_summary_written(self) -> None:
        self.summary_written = True

    def write_without_batch(
        self,
        retention_days: int,
        *,
        error: BaseException | None = None,
        reason: str | None = None,
    ) -> None:
        now = perf_counter()
        planning = self.planning_seconds
        if planning is None and self.planning_start is not None:
            planning = now - self.planning_start
        write_batch_timing_summary(
            batch_timing_log_path(),
            task_name="backup auto",
            started_at=self.started_at,
            wall_seconds=now - self.wall_start,
            total_threads=0 if self.batch_start is None else None,
            snapshots=(),
            thread_failure_categories=Counter(),
            retention_days=retention_days,
            forum_sync_seconds=self.forum_seconds,
            forum_sync_timing=self.forum_timing,
            planning_seconds=planning,
            water_level_seconds=self.water_level_seconds,
            batch_execution_seconds=(
                0.0 if self.batch_start is None else now - self.batch_start
            ),
            command_failure=None if error is None else (self.stage, error),
            no_jobs_reason=reason,
        )


def backup_auto(args: CommandArgs) -> None:
    timing = _AutoBackupTiming(datetime.now().astimezone(), perf_counter())
    app_config = get_config()
    try:
        app_config = configure_network_limits_from_args(args)
        no_jobs_reason = _run_backup_auto(args, app_config, timing)
    except (Exception, KeyboardInterrupt) as error:
        if timing.summary_written:
            raise
        report_warning(
            WarningCategory.TASK_FAILURE,
            f"智能备份在{timing.stage}阶段失败，异常类型为 {type(error).__name__}。",
        )
        if app_config.timing_log_enabled:
            try:
                timing.write_without_batch(
                    app_config.timing_log_retention_days, error=error
                )
            except Exception as log_error:
                error.add_note(f"写入批量计时摘要失败：{log_error}")
        raise
    if no_jobs_reason is not None:
        report_info(no_jobs_reason)
        if app_config.timing_log_enabled:
            timing.write_without_batch(
                app_config.timing_log_retention_days, reason=no_jobs_reason
            )


def _run_backup_auto(
    args: CommandArgs,
    app_config: AppConfig,
    timing: _AutoBackupTiming,
) -> str | None:
    timing.stage = "论坛同步"
    forum_sync_start = perf_counter()
    try:
        forum_result = sync_default_forum_watch(args)
    finally:
        timing.forum_seconds = perf_counter() - forum_sync_start
    timing.forum_timing = forum_result.timing

    timing.stage = "读取帖子配置"
    thread_configs = NGAThreadConfigs().get_thread_configs()
    if not thread_configs:
        return "没有找到任何帖子配置。"

    timing.planning_start = perf_counter()
    timing.stage = "水位读取"
    now = datetime.now().astimezone()
    state_store = AnkebakStateStore()

    water_level_start = perf_counter()
    states = state_store.load_states()
    timing.water_level_seconds = perf_counter() - water_level_start

    timing.stage = "任务选择"
    jobs, skipped_count = _jobs_for_threads(
        thread_configs,
        forum_result.fresh_threads,
        states,
        now=now,
        full_backup_interval_hours=(
            app_config.ankebak_full_backup_interval_hours
        ),
    )
    mode_counts: dict[AnkebakMode, int] = {
        "full": 0,
        "sub": 0,
        "maintenance": 0,
    }
    for job in jobs:
        if job.mode is not None:
            mode_counts[job.mode] += 1
    planning_failure_count = sum(
        job.planning_error is not None for job in jobs
    )
    report_info(
        f"ankebak任务选择：配置{len(thread_configs)}个，"
        f"本轮新鲜主题{len(forum_result.fresh_threads)}个；"
        f"概率/到期完整备份{mode_counts['full']}个，"
        f"增量备份{mode_counts['sub']}个，"
        f"本地维护{mode_counts['maintenance']}个，"
        f"本地检查失败{planning_failure_count}个，"
        f"无变化跳过{skipped_count}个。"
    )
    timing.planning_seconds = perf_counter() - timing.planning_start
    if not jobs:
        return "没有需要执行的ankebak任务。"

    timing.stage = "批次初始化"
    jobs_by_target = {
        ankebak_target_key(
            thread_config_tid(job.thread_config),
            thread_config_aid(job.thread_config),
        ): job
        for job in jobs
    }
    validation_cache = ImageValidationCache()
    session_pool = ThreadLocalAPISessionPool()
    write_json = optional_bool(args, "write_json")
    worker_count = _worker_count(args, app_config.backup_configs_workers)
    actual_worker_count = min(worker_count, len(jobs))
    image_store_workers = effective_image_store_workers(
        actual_worker_count,
        app_config.image_concurrency,
    )

    def action(thread_config: ThreadConfig) -> None:
        tid = thread_config_tid(thread_config)
        aid = thread_config_aid(thread_config)
        job = jobs_by_target[ankebak_target_key(tid, aid)]
        if job.planning_error is not None:
            raise job.planning_error
        with (
            use_api_session(session_pool.session()),
            use_image_validation_cache(validation_cache),
        ):
            try:
                if job.mode == "full":
                    backup_thread(
                        tid,
                        aid,
                        write_json=write_json,
                        schedule_missing_floor_retries=True,
                    )
                elif job.mode == "sub":
                    backup_thread_sub(
                        tid,
                        aid,
                        write_json=write_json,
                        allow_unchanged_author_fast_path=True,
                        schedule_missing_floor_retries=True,
                    )
                else:
                    maintain_thread_backup(
                        tid,
                        aid,
                        schedule_missing_floor_retries=True,
                    )
            except NGAPageError as error:
                if is_thread_status_abnormal_error(error):
                    maintain_archived_media(tid, aid)
                raise

        state_store.record_success(
            tid=tid,
            aid=aid,
            forum_thread=job.fresh_thread,
            completed_at=datetime.now().astimezone(),
            full_backup=job.mode == "full",
        )

    with (
        session_pool,
        use_api_runtime(app_config.api_concurrency),
        use_image_download_runtime(app_config.image_concurrency),
        use_audio_download_runtime(app_config.audio_concurrency),
        use_image_store_runtime(image_store_workers),
        use_backup_sqlite_concurrency(actual_worker_count),
        use_image_index_writer(),
        use_image_store_metrics(),
        use_image_download_coordination(),
    ):
        timing.stage = "批次执行"
        timing.batch_start = perf_counter()
        run_thread_config_batch(
            action=action,
            progress_text="正在执行智能备份",
            failure_text="ankebak失败",
            summary_name="ankebak",
            worker_count=worker_count,
            write_timing_log=True,
            timing_log_enabled=app_config.timing_log_enabled,
            timing_log_retention_days=app_config.timing_log_retention_days,
            task_name="backup auto",
            write_batch_timing_log=True,
            thread_configs=[job.thread_config for job in jobs],
            command_started_at=timing.started_at,
            command_wall_start=timing.wall_start,
            forum_sync_seconds=timing.forum_seconds,
            forum_sync_timing=timing.forum_timing,
            planning_seconds=timing.planning_seconds,
            water_level_seconds=timing.water_level_seconds,
            on_summary_written=timing.mark_summary_written,
        )
    return None
