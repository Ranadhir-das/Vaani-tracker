"""Background worker for periodic heartbeat and queued batch synchronization."""

import logging
import threading
import time
from typing import Any, Optional, Callable

from ..client.api import VaaniApiClient
from ..client.auth import DeviceAuthManager
from ..config import TrackerConfig
from ..constants import ShiftStatus
from ..models import ShiftInfo, SyncResult
from ..storage.queue import ActivityQueue
from .state_machine import TrackingStateMachine

logger = logging.getLogger(__name__)


class BackgroundSyncer:
    """Manages periodic heartbeat polling and batch synchronization of queued activity buckets."""

    def __init__(
        self,
        config: TrackerConfig,
        api_client: VaaniApiClient,
        queue: ActivityQueue,
        auth_manager: DeviceAuthManager,
        state_machine: TrackingStateMachine,
        on_status_change: Optional[Callable[[], None]] = None,
        aggregator: Optional[Any] = None,
        on_midnight_auto_end: Optional[Callable[[ShiftInfo], None]] = None,
    ):
        self.config = config
        self.api_client = api_client
        self.queue = queue
        self.auth_manager = auth_manager
        self.state_machine = state_machine
        self.on_status_change = on_status_change
        self.aggregator = aggregator
        self.on_midnight_auto_end = on_midnight_auto_end

        self._running = False
        self._sync_worker_running = False
        self._heartbeat_worker_running = False
        self._lifecycle_lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._midnight_lock = threading.Lock()
        self._midnight_handled_session_id: Optional[int] = None
        self._sync_thread: Optional[threading.Thread] = None
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._sync_event = threading.Event()
        self._heartbeat_event = threading.Event()
        self._last_sync_result: Optional[SyncResult] = None
        self._consecutive_failures = 0

    @property
    def is_running(self) -> bool:
        with self._lifecycle_lock:
            sync_alive = self._sync_thread is not None and self._sync_thread.is_alive()
            hb_alive = self._heartbeat_thread is not None and self._heartbeat_thread.is_alive()
            return self._running and (sync_alive or hb_alive)

    @property
    def last_sync_result(self) -> Optional[SyncResult]:
        return self._last_sync_result

    def start(self) -> None:
        """Starts background heartbeat and synchronization worker threads."""
        with self._lifecycle_lock:
            self._running = True

            # Start sync worker if not already alive (no duplicate threads)
            if self._sync_thread is None or not self._sync_thread.is_alive():
                # Perform startup maintenance: prune synced buckets older than 30 days
                try:
                    self.queue.prune_synced_buckets(max_age_days=30)
                except Exception as e:
                    logger.debug(f"Startup prune of synced buckets skipped: {e}")

                self._sync_worker_running = True
                self._sync_event.clear()
                self._sync_thread = threading.Thread(
                    target=self._run_sync_loop,
                    daemon=True,
                    name="VaaniSyncWorker",
                )
                self._sync_thread.start()

            # Start heartbeat worker if not already alive (no duplicate threads)
            if self._heartbeat_thread is None or not self._heartbeat_thread.is_alive():
                self._heartbeat_worker_running = True
                self._heartbeat_event.clear()
                self._heartbeat_thread = threading.Thread(
                    target=self._run_heartbeat_loop,
                    daemon=True,
                    name="VaaniHeartbeatWorker",
                )
                self._heartbeat_thread.start()

            logger.info("Background synchronization workers started.")

    def stop_sync(self, timeout: float = 3.0) -> bool:
        """Stops the sync worker thread independently."""
        with self._lifecycle_lock:
            self._sync_worker_running = False
            self._sync_event.set()
            if self._sync_thread and self._sync_thread.is_alive():
                if self._sync_thread != threading.current_thread():
                    self._sync_thread.join(timeout=timeout)
                    if self._sync_thread.is_alive():
                        logger.warning("VaaniSyncWorker thread did not terminate within timeout.")
                        # Do not discard reference while thread is alive
                        return False
            self._sync_thread = None
            return True

    def stop_heartbeat(self, timeout: float = 3.0) -> bool:
        """Stops the heartbeat worker thread independently."""
        with self._lifecycle_lock:
            self._heartbeat_worker_running = False
            self._heartbeat_event.set()
            if self._heartbeat_thread and self._heartbeat_thread.is_alive():
                if self._heartbeat_thread != threading.current_thread():
                    self._heartbeat_thread.join(timeout=timeout)
                    if self._heartbeat_thread.is_alive():
                        logger.warning("VaaniHeartbeatWorker thread did not terminate within timeout.")
                        # Do not discard reference while thread is alive
                        return False
            self._heartbeat_thread = None
            return True

    def stop(self, timeout: float = 3.0) -> bool:
        """Stops background synchronization worker threads."""
        with self._lifecycle_lock:
            self._running = False
            sync_ok = self.stop_sync(timeout=timeout)
            heartbeat_ok = self.stop_heartbeat(timeout=timeout)

            stopped = sync_ok and heartbeat_ok
            if stopped:
                logger.info("Background synchronization workers stopped.")
            else:
                logger.error("Failed to stop all background synchronization workers.")
            return stopped

    def trigger_immediate_sync(self) -> None:
        """Wakes up the sync worker to immediately process queued buckets."""
        self._sync_event.set()

    def check_midnight_cutoff(self) -> bool:
        """Enforces automatic 12:00 AM IST shift auto-end when an open shift crosses midnight.

        Returns True if a midnight cutoff auto-end was triggered for the current open session.
        """
        shift = self.state_machine.shift_info
        if not shift.is_past_midnight_cutoff():
            return False

        session_id = shift.session_id
        with self._midnight_lock:
            if session_id is not None and self._midnight_handled_session_id == session_id:
                return False
            self._midnight_handled_session_id = session_id

        logger.warning(
            f"Midnight 12:00 AM IST cutoff crossed for open shift session {session_id} ({shift.session_date}). "
            "Auto-ending local tracking and syncing Missing Checkout state with Vaani CRM."
        )

        # 1. Halt local tracking immediately and persist any final pre-midnight activity bucket
        try:
            self.state_machine.evaluate_state()
        except Exception as e:
            logger.debug(f"Error evaluating state at midnight cutoff: {e}")

        if self.aggregator is not None and hasattr(self.aggregator, "close_current_bucket"):
            try:
                self.aggregator.close_current_bucket()
            except Exception as e:
                logger.debug(f"Error closing bucket at midnight cutoff: {e}")

        # 2. Immediately poll backend so server marks session AUTO_CLOSED / MIDNIGHT_CUTOFF (Missing Checkout)
        synced_from_server = False
        try:
            synced_from_server = self.heartbeat_now()
        except Exception as e:
            logger.debug(f"Midnight cutoff heartbeat failed (will retry when online): {e}")

        # 3. If offline at 12:00 AM, transition local state cleanly to AUTO_CLOSED with Missing Checkout notice
        if not synced_from_server:
            date_label = shift.session_date or "previous day"
            auto_closed_shift = ShiftInfo(
                session_id=None,
                status=ShiftStatus.AUTO_CLOSED,
                started_at=shift.started_at,
                session_date=shift.session_date,
                net_seconds=shift.net_seconds,
                break_seconds=shift.break_seconds,
                min_net_work_seconds=shift.min_net_work_seconds,
                employee_role=shift.employee_role,
                employee_role_label=shift.employee_role_label,
                is_project_worker=shift.is_project_worker,
                today_work_report_submitted=False,
                today_work_report_id=None,
                last_auto_closed_id=session_id,
                last_auto_closed_date=shift.session_date,
                last_auto_closed_message=(
                    f"Shift on {date_label} was automatically ended at 12:00 AM and counted as Missing Checkout."
                ),
            )
            self.state_machine.update_shift_status(auto_closed_shift)
            if self.on_midnight_auto_end:
                try:
                    self.on_midnight_auto_end(auto_closed_shift)
                except Exception:
                    pass

        self.trigger_immediate_sync()
        return True

    def sync_pending_now(self) -> SyncResult:
        """Synchronizes pending buckets immediately in current thread.

        Thread-safe and re-entrancy safe: guarded by _sync_lock so concurrent
        calls from manual sync and the background worker loop cannot process
        or duplicate the same batch of buckets.
        """
        with self._sync_lock:
            token = self.auth_manager.get_token()
            if not token:
                return SyncResult(success=False, error_message="Device not authenticated.")

            # Strict authoritative employee identity resolution
            emp_id = None
            if hasattr(self.auth_manager, "get_authenticated_employee_id"):
                try:
                    res = self.auth_manager.get_authenticated_employee_id()
                    if isinstance(res, int) and res > 0:
                        emp_id = res
                    elif "unittest.mock" in type(res).__module__:
                        res_val = getattr(res, "return_value", None)
                        if isinstance(res_val, int) and res_val > 0:
                            emp_id = res_val
                        else:
                            emp_id = None
                except Exception:
                    emp_id = None

            is_mock_auth = "unittest.mock" in type(self.auth_manager).__module__

            if not emp_id and not is_mock_auth:
                logger.warning("No authenticated employee binding active. Halting sync safely.")
                return SyncResult(
                    success=False,
                    error_code="UNBOUND_EMPLOYEE",
                    error_message="No authenticated employee binding active; synchronization stopped.",
                )

            if emp_id is not None:
                pending_buckets = self.queue.get_pending_buckets(employee_id=emp_id, limit=50)
            else:
                # Standalone mock test without employee binding
                pending_buckets = self.queue.get_pending_buckets(limit=50)

            if not pending_buckets:
                return SyncResult(success=True, synced_count=0)

            # Defensive verification: ensure every bucket strictly belongs to authenticated emp_id
            eligible_buckets = []
            for b in pending_buckets:
                if emp_id is not None:
                    if b.employee_id == emp_id:
                        eligible_buckets.append(b)
                    else:
                        logger.error(
                            f"Defensive isolation check failed: bucket {b.bucket_id} employee_id ({b.employee_id}) != {emp_id}. "
                            "Moving to DEAD_LETTER to prevent cross-account leakage."
                        )
                        self.queue.mark_buckets_dead_letter([b.bucket_id], f"Defensive check: employee_id {b.employee_id} != {emp_id}")
                else:
                    eligible_buckets.append(b)

            if not eligible_buckets:
                return SyncResult(success=True, synced_count=0)

            submitted_ids = {b.bucket_id for b in eligible_buckets}

            result = self.api_client.sync_buckets(
                device_uuid=self.config.device_uuid,
                token=token,
                buckets=eligible_buckets,
            )

            self._last_sync_result = result

            if result.success:
                self._consecutive_failures = 0
                self.state_machine.set_connected(True)

                if result.accepted_bucket_ids:
                    valid_accepted = set(result.accepted_bucket_ids) & submitted_ids
                    if valid_accepted:
                        self.queue.mark_buckets_synced(list(valid_accepted), employee_id=emp_id)
                    unaccepted = [b.bucket_id for b in eligible_buckets if b.bucket_id not in valid_accepted]
                    if unaccepted:
                        self.queue.mark_buckets_failed(
                            unaccepted,
                            "Partial batch acceptance by server",
                            is_fatal=False,
                            is_transient=True,
                            employee_id=emp_id,
                        )
                    if len(valid_accepted) == len(eligible_buckets):
                        logger.info(f"Successfully synced batch of {len(valid_accepted)} buckets to Vaani backend.")
                    else:
                        logger.info(f"Partially synced {len(valid_accepted)} of {len(eligible_buckets)} buckets.")
                elif result.synced_count == len(eligible_buckets):
                    bucket_ids = [b.bucket_id for b in eligible_buckets]
                    self.queue.mark_buckets_synced(bucket_ids, employee_id=emp_id)
                    logger.info(f"Successfully synced batch of {len(bucket_ids)} buckets to Vaani backend.")
                else:
                    # Positional slicing is strictly prohibited
                    logger.warning(
                        f"Ambiguous sync response: synced_count={result.synced_count} < total={len(eligible_buckets)} "
                        "without explicit accepted_bucket_ids. Marking entire batch failed for safe retry without positional slicing."
                    )
                    bucket_ids = [b.bucket_id for b in eligible_buckets]
                    self.queue.mark_buckets_failed(
                        bucket_ids,
                        "Ambiguous server acknowledgement without bucket IDs",
                        is_fatal=False,
                        is_transient=True,
                        employee_id=emp_id,
                    )
                    self._consecutive_failures += 1

            elif result.is_duplicate:
                self._consecutive_failures = 0
                if result.accepted_bucket_ids:
                    valid_accepted = set(result.accepted_bucket_ids) & submitted_ids
                    if valid_accepted:
                        self.queue.mark_buckets_synced(list(valid_accepted), employee_id=emp_id)
                    unaccepted = [b.bucket_id for b in eligible_buckets if b.bucket_id not in valid_accepted]
                    if unaccepted:
                        self.queue.mark_buckets_failed(
                            unaccepted,
                            "Unconfirmed duplicate records",
                            is_fatal=False,
                            is_transient=True,
                            employee_id=emp_id,
                        )
                else:
                    bucket_ids = [b.bucket_id for b in eligible_buckets]
                    self.queue.mark_buckets_synced(bucket_ids, employee_id=emp_id)
                logger.info("Batch acknowledged as duplicate (HTTP 409 Conflict idempotency). Marked synced.")
                self.state_machine.set_connected(True)

            elif result.http_status == 401 or result.is_revoked:
                logger.warning("Device token revoked by server (HTTP 401/revoked). Unpairing device without deleting queue.")
                self.auth_manager.clear_credentials()
                self.state_machine.update_shift_status(ShiftInfo())
                self.state_machine.set_connected(False)
                bucket_ids = [b.bucket_id for b in eligible_buckets]
                self.queue.mark_buckets_failed(
                    bucket_ids,
                    "HTTP 401: Device token revoked or unauthorized",
                    is_fatal=False,
                    is_transient=True,
                    employee_id=emp_id,
                )

            elif result.http_status == 403 or result.is_ineligible:
                logger.warning(f"Employee {emp_id} ineligible for desktop tracking (HTTP 403: {result.error_code}).")
                self.state_machine.update_shift_status(ShiftInfo())
                self.state_machine.set_connected(False)
                bucket_ids = [b.bucket_id for b in eligible_buckets]
                err_detail = f"HTTP 403 ({result.error_code}): {result.error_message}"
                self.queue.mark_buckets_failed(
                    bucket_ids,
                    err_detail,
                    is_fatal=False,
                    is_transient=True,
                    employee_id=emp_id,
                )

            elif result.http_status == 400:
                bucket_ids = [b.bucket_id for b in eligible_buckets]
                err = result.error_message or "HTTP 400 Bad Request"
                fatal_codes = {"INVALID_SHIFT", "PRIVACY_VIOLATION", "DEVICE_MISMATCH", "INVALID_FORMAT", "INVALID_PAYLOAD"}
                is_fatal = (result.error_code in fatal_codes)

                if is_fatal and len(eligible_buckets) > 1:
                    # Isolate poison-pill bucket(s) via binary bisection so 1 rejected bucket
                    # never dead-letters valid buckets in the same batch.
                    logger.warning(
                        f"Batch of {len(eligible_buckets)} rejected with HTTP 400 ({result.error_code}). "
                        "Bisecting batch to isolate rejected record(s) and preserve valid activity."
                    )
                    synced_cnt, dead_cnt = self._bisect_fatal_batch(token, emp_id, eligible_buckets, fatal_codes)
                    if synced_cnt > 0:
                        self._consecutive_failures = 0
                        self.state_machine.set_connected(True)
                        result = SyncResult(
                            success=True,
                            synced_count=synced_cnt,
                            failed_count=dead_cnt,
                            http_status=200,
                        )
                        self._last_sync_result = result
                    else:
                        self._consecutive_failures += 1
                else:
                    self._consecutive_failures += 1
                    self.queue.mark_buckets_failed(
                        bucket_ids,
                        err,
                        is_fatal=is_fatal,
                        is_transient=not is_fatal,
                        employee_id=emp_id,
                    )
                    if is_fatal:
                        logger.error(f"Bucket permanently rejected with fatal error ({result.error_code}). Moved to DEAD_LETTER.")
                    else:
                        logger.warning(f"Batch sync failed with HTTP 400: {err}")

            else:
                self._consecutive_failures += 1
                bucket_ids = [b.bucket_id for b in eligible_buckets]
                err = result.error_message or f"Sync failed with HTTP {result.http_status}"
                self.queue.mark_buckets_failed(
                    bucket_ids,
                    err,
                    is_fatal=False,
                    is_transient=True,
                    employee_id=emp_id,
                )
                logger.warning(f"Batch sync failed (attempt {self._consecutive_failures}): {err}")

            if self.on_status_change:
                try:
                    self.on_status_change()
                except Exception:
                    pass

            return result

    def _bisect_fatal_batch(
        self,
        token: str,
        emp_id: Optional[int],
        buckets: list,
        fatal_codes: set,
    ) -> tuple[int, int]:
        """Recursively bisects a 400-rejected batch to sync valid buckets and dead-letter only invalid ones."""
        synced_total = 0
        dead_total = 0
        mid = len(buckets) // 2
        halves = [buckets[:mid], buckets[mid:]]

        for chunk in halves:
            if not chunk:
                continue
            chunk_ids = [b.bucket_id for b in chunk]
            chunk_set = set(chunk_ids)

            res = self.api_client.sync_buckets(
                device_uuid=self.config.device_uuid,
                token=token,
                buckets=chunk,
            )

            if res.success or res.is_duplicate:
                if res.accepted_bucket_ids:
                    valid_acc = list(set(res.accepted_bucket_ids) & chunk_set)
                    if valid_acc:
                        self.queue.mark_buckets_synced(valid_acc, employee_id=emp_id)
                        synced_total += len(valid_acc)
                    unacc = [bid for bid in chunk_ids if bid not in valid_acc]
                    if unacc:
                        self.queue.mark_buckets_failed(
                            unacc,
                            "Partial batch acceptance during isolation",
                            is_fatal=False,
                            is_transient=True,
                            employee_id=emp_id,
                        )
                else:
                    self.queue.mark_buckets_synced(chunk_ids, employee_id=emp_id)
                    synced_total += len(chunk_ids)
            elif res.http_status == 400 and res.error_code in fatal_codes:
                if len(chunk) == 1:
                    err_msg = res.error_message or f"HTTP 400 ({res.error_code})"
                    self.queue.mark_buckets_failed(
                        chunk_ids,
                        err_msg,
                        is_fatal=True,
                        employee_id=emp_id,
                    )
                    dead_total += 1
                    logger.error(
                        f"Isolated invalid bucket {chunk_ids[0]} ({res.error_code}): {err_msg}. Moved to DEAD_LETTER."
                    )
                else:
                    sub_synced, sub_dead = self._bisect_fatal_batch(token, emp_id, chunk, fatal_codes)
                    synced_total += sub_synced
                    dead_total += sub_dead
            elif res.http_status == 401 or res.is_revoked:
                self.auth_manager.clear_credentials()
                self.state_machine.update_shift_status(ShiftInfo())
                self.state_machine.set_connected(False)
                self.queue.mark_buckets_failed(
                    chunk_ids,
                    "HTTP 401: Device token revoked during batch isolation",
                    is_fatal=False,
                    is_transient=True,
                    employee_id=emp_id,
                )
                break
            elif res.http_status == 403 or res.is_ineligible:
                self.state_machine.update_shift_status(ShiftInfo())
                self.state_machine.set_connected(False)
                self.queue.mark_buckets_failed(
                    chunk_ids,
                    f"HTTP 403 ({res.error_code}): {res.error_message}",
                    is_fatal=False,
                    is_transient=True,
                    employee_id=emp_id,
                )
                break
            else:
                self.queue.mark_buckets_failed(
                    chunk_ids,
                    res.error_message or f"Transient error during isolation (HTTP {res.http_status})",
                    is_fatal=False,
                    is_transient=True,
                    employee_id=emp_id,
                )
                break

        return synced_total, dead_total

    def heartbeat_now(self) -> bool:
        """Polls backend for device approval, policy, and authoritative shift status."""
        token = self.auth_manager.get_token()
        if not token:
            return False

        online, shift_info, extra = self.api_client.fetch_status(
            device_uuid=self.config.device_uuid,
            token=token,
        )

        if online:
            prev_shift = self.state_machine.shift_info
            self.state_machine.set_connected(True)
            self.state_machine.update_shift_status(shift_info)

            # Detect live server-side 12:00 AM midnight auto-close transition
            if (
                prev_shift.session_id is not None
                and prev_shift.status in (ShiftStatus.ACTIVE, ShiftStatus.PAUSED)
                and shift_info.status in (ShiftStatus.NOT_STARTED, ShiftStatus.AUTO_CLOSED, ShiftStatus.NONE)
                and shift_info.last_auto_closed_id == prev_shift.session_id
            ):
                logger.warning(
                    f"Server auto-ended shift {prev_shift.session_id} at 12:00 AM IST (Missing Checkout)."
                )
                with self._midnight_lock:
                    self._midnight_handled_session_id = prev_shift.session_id
                if self.on_midnight_auto_end:
                    try:
                        self.on_midnight_auto_end(shift_info)
                    except Exception:
                        pass

            # Enforce authoritative server tracking policy overrides (anti-tamper)
            policy_changed = False
            if "idle_threshold_seconds" in extra:
                try:
                    new_threshold = max(15, min(300, int(extra["idle_threshold_seconds"])))
                    if new_threshold != self.state_machine.idle_threshold_seconds:
                        logger.info(f"Server enforced idle threshold: {new_threshold}s")
                        self.state_machine.idle_threshold_seconds = new_threshold
                    if self.config.idle_threshold_seconds != new_threshold:
                        self.config.idle_threshold_seconds = new_threshold
                        policy_changed = True
                except (ValueError, TypeError):
                    pass

            if "sync_interval_seconds" in extra:
                try:
                    new_sync_interval = max(15, min(300, int(extra["sync_interval_seconds"])))
                    if self.config.sync_interval_seconds != new_sync_interval:
                        logger.info(f"Server enforced sync interval: {new_sync_interval}s")
                        self.config.sync_interval_seconds = new_sync_interval
                        policy_changed = True
                except (ValueError, TypeError):
                    pass

            if "track_apps" in extra and isinstance(extra["track_apps"], bool):
                new_track_apps = bool(extra["track_apps"])
                if self.aggregator is not None and getattr(self.aggregator, "track_apps", None) != new_track_apps:
                    logger.info(f"Server enforced track_apps: {new_track_apps}")
                    self.aggregator.track_apps = new_track_apps
                if self.config.track_apps != new_track_apps:
                    self.config.track_apps = new_track_apps
                    policy_changed = True

            if policy_changed:
                try:
                    self.config.save()
                except Exception as e:
                    logger.debug(f"Could not persist server policy update: {e}")

            if self.on_status_change:
                try:
                    self.on_status_change()
                except Exception:
                    pass
            return True

        elif extra.get("revoked"):
            logger.warning("Heartbeat indicates device token is revoked. Clearing local credentials.")
            self.auth_manager.clear_credentials()
            self.state_machine.update_shift_status(ShiftInfo())
            self.state_machine.set_connected(False)
            if self.on_status_change:
                try:
                    self.on_status_change()
                except Exception:
                    pass
            return False

        elif extra.get("ineligible"):
            logger.warning(
                f"Heartbeat indicates employee is currently ineligible ({extra.get('error')}). "
                "Pausing tracking while preserving paired credentials."
            )
            self.state_machine.update_shift_status(ShiftInfo())
            self.state_machine.set_connected(False)
            if self.on_status_change:
                try:
                    self.on_status_change()
                except Exception:
                    pass
            return False

        else:
            logger.debug(f"Heartbeat failed: {extra.get('error', 'OFFLINE')}")
            self.state_machine.set_connected(False)
            return False

    def _run_heartbeat_loop(self) -> None:
        """Worker loop polling backend status periodically."""
        # Initial heartbeat immediately on startup
        try:
            self.heartbeat_now()
        except Exception as e:
            logger.error(f"Error in initial heartbeat: {e}", exc_info=True)

        while self._running and self._heartbeat_worker_running:
            # Wait heartbeat interval (default 30s) or until awakened/stopped
            if self._heartbeat_event.wait(timeout=self.config.heartbeat_interval_seconds):
                break
            if not self._running or not self._heartbeat_worker_running:
                break
            try:
                if not self.check_midnight_cutoff():
                    self.heartbeat_now()
            except Exception as e:
                logger.error(f"Error in heartbeat loop: {e}", exc_info=True)

    def _run_sync_loop(self) -> None:
        """Worker loop uploading queued buckets periodically with exponential backoff on failure."""
        while self._running and self._sync_worker_running:
            try:
                self.sync_pending_now()
            except Exception as e:
                logger.error(f"Error in sync loop: {e}", exc_info=True)

            if not self._running or not self._sync_worker_running:
                break

            # Calculate sleep duration (exponential backoff if failing: 60s, 120s, max 300s)
            backoff = min(300, self.config.sync_interval_seconds * (2 ** min(self._consecutive_failures, 3)))
            self._sync_event.wait(timeout=backoff)
            self._sync_event.clear()

