from __future__ import annotations

import threading
import time
import math
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from uuid import uuid4

from .bridge_client import BridgeClient
from .config import WatchdogConfig
from .nt_process import NTProcessManager
from .state_store import StateStore
from .telegram_notifier import TelegramNotifier


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RecoveryManager:
    def __init__(
        self,
        config: WatchdogConfig,
        bridge: BridgeClient,
        process_manager: NTProcessManager,
        state_store: StateStore,
        notifier: Optional[TelegramNotifier] = None,
    ) -> None:
        self.config = config
        self.bridge = bridge
        self.process_manager = process_manager
        self.state_store = state_store
        self.notifier = notifier or TelegramNotifier(config)
        self.runtime_state = self.state_store.load_runtime_state()
        self.post_reconnect_delay_sec = 15
        self.post_startup_enable_delay_sec = 3
        self.strategy_enable_retry_delay_sec = 5
        self._manual_lock = threading.Lock()

    def _persist_runtime(self) -> None:
        self.state_store.save_runtime_state(self.runtime_state)

    def _mark_strategy_enable_pending(self, reason: str, attempts: int = 0) -> None:
        self.runtime_state["strategy_enable_pending"] = {
            "reason": reason,
            "attempts": attempts,
            "updated_utc": _utc_now(),
        }
        self._persist_runtime()

    def _clear_strategy_enable_pending(self) -> None:
        if "strategy_enable_pending" in self.runtime_state:
            self.runtime_state.pop("strategy_enable_pending", None)
            self._persist_runtime()

    def _get_incident_id(self) -> str:
        incident_id = self.runtime_state.get("last_incident_id", "")
        if incident_id:
            return incident_id
        incident_id = uuid4().hex[:10]
        self.runtime_state["last_incident_id"] = incident_id
        self._persist_runtime()
        return incident_id

    def _clear_incident(self) -> str:
        old = self.runtime_state.get("last_incident_id", "")
        self.runtime_state["last_incident_id"] = ""
        self.runtime_state["reconnect_failures"] = 0
        self._persist_runtime()
        return old

    def _has_open_positions(self, runtime_snapshot: Dict[str, Any]) -> bool:
        positions = runtime_snapshot.get("positions", [])
        if not isinstance(positions, list):
            return False
        for pos in positions:
            qty = pos.get("quantity", 0)
            side = str(pos.get("side", "Flat"))
            if qty and side.lower() != "flat":
                return True
        return False

    def _can_restart_now(self) -> bool:
        return self._restart_cooldown_remaining() <= 0

    def _restart_cooldown_remaining(self) -> int:
        restarts = self.runtime_state.get("restarts", [])
        if not isinstance(restarts, list):
            restarts = []
        restarts = self.state_store.prune_restart_history(restarts)
        self.runtime_state["restarts"] = restarts
        if restarts:
            last = datetime.fromisoformat(restarts[-1].replace("Z", "+00:00"))
            completed = self.runtime_state.get("last_restart_completed_utc")
            if isinstance(completed, str) and completed:
                try:
                    last = max(last, datetime.fromisoformat(completed.replace("Z", "+00:00")))
                except ValueError:
                    pass
            elapsed = (datetime.now(timezone.utc) - last).total_seconds()
            attempts = max(1, int(self.runtime_state.get("restart_recovery_attempts", 0) or 0))
            base = max(1, int(self.config.restart_cooldown_sec))
            cap = max(base, int(getattr(self.config, "recovery_retry_max_sec", 1800) or 1800))
            cooldown = min(base * (2 ** min(attempts - 1, 30)), cap)
            return max(0, math.ceil(cooldown - elapsed))
        return 0

    def _mark_restart(self) -> None:
        restarts = self.runtime_state.get("restarts", [])
        if not isinstance(restarts, list):
            restarts = []
        restarts = self.state_store.prune_restart_history(restarts)
        restarts.append(_utc_now())
        self.runtime_state["restarts"] = restarts
        self.runtime_state["restart_recovery_attempts"] = int(
            self.runtime_state.get("restart_recovery_attempts", 0) or 0
        ) + 1
        self._persist_runtime()

    def _mark_restart_completed(self) -> None:
        self.runtime_state["last_restart_completed_utc"] = _utc_now()
        self._persist_runtime()

    def _notify(
        self,
        event_type: str,
        details: Dict[str, Any],
        incident_id: str = "",
        dedupe_key: str = "",
    ) -> Dict[str, Any]:
        resolved_incident_id = incident_id or self._get_incident_id()
        # Callers that want retries to share a cooldown bucket pass an explicit
        # dedupe_key; otherwise fall back to reason/event_type.
        resolved_dedupe = dedupe_key or str(details.get("reason", "") or event_type)
        if self._is_in_cooldown(resolved_dedupe):
            event = {
                "kind": "notification",
                "event_type": event_type,
                "incident_id": resolved_incident_id,
                "sent": None,
                "skipped": True,
                "reason": "cooldown",
            }
            self.state_store.append_event(event)
            return {"alert_sent": None, "alert_error": "", "alert_skipped": True}

        sent = self.notifier.notify_event(event_type, resolved_incident_id, details)
        err = str(getattr(self.notifier, "last_error", "") or "")
        # Only start the cooldown window on a successful send — otherwise a
        # transient Telegram outage would suppress every retry until the
        # cooldown expires, masking the incident entirely.
        if sent:
            self._record_notification_sent(resolved_dedupe)
        event = {
            "kind": "notification",
            "event_type": event_type,
            "incident_id": resolved_incident_id,
            "sent": bool(sent),
        }
        if not sent and err:
            event["error"] = err
        self.state_store.append_event(event)
        return {"alert_sent": bool(sent), "alert_error": err if not sent else ""}

    def _is_in_cooldown(self, dedupe_key: str) -> bool:
        cooldown = int(getattr(self.config, "notification_cooldown_sec", 0) or 0)
        if cooldown <= 0:
            return False
        state = self.runtime_state.get("notification_state", {})
        if not isinstance(state, dict):
            return False
        raw = state.get(dedupe_key)
        if not isinstance(raw, str):
            return False
        try:
            ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            return False
        return (datetime.now(timezone.utc) - ts).total_seconds() < cooldown

    def _record_notification_sent(self, dedupe_key: str) -> None:
        state = self.runtime_state.get("notification_state", {})
        if not isinstance(state, dict):
            state = {}
        state[dedupe_key] = _utc_now()
        self.runtime_state["notification_state"] = state
        self._persist_runtime()

    def _store_last_good_snapshot(self, runtime_snapshot: Dict[str, Any], health: Dict[str, Any]) -> None:
        if not runtime_snapshot or runtime_snapshot.get("error"):
            return
        payload = {
            "saved_utc": _utc_now(),
            "health": health,
            **runtime_snapshot,
        }
        self.state_store.save_snapshot(payload)

    @staticmethod
    def _strategy_counts(runtime_snapshot: Dict[str, Any]) -> tuple[int, int]:
        strategy_runtime = runtime_snapshot.get("strategy_runtime", {})
        if not isinstance(strategy_runtime, dict):
            return 0, 0
        total = int(strategy_runtime.get("total_count", 0) or 0)
        active = int(strategy_runtime.get("active_count", 0) or 0)
        return total, active

    def _wait_for_bridge(self, bridge_wait_sec: int) -> bool:
        deadline = time.time() + max(0, bridge_wait_sec)
        while time.time() < deadline:
            health = self.bridge.safe_health()
            if str(health.get("status", "")).lower() == "ok":
                return True
            time.sleep(2)
        return False

    def _enable_strategies_after_startup(self, reason: str, bridge_wait_sec: int) -> Dict[str, Any]:
        bridge_up = self._wait_for_bridge(bridge_wait_sec)
        if bridge_up:
            # Short settle so broker account subscription finishes before
            # enable_all. Empirically 3s is enough; was 15s.
            time.sleep(self.post_startup_enable_delay_sec)
            # Dismiss benign startup dialogs ("window outside viewable
            # range", license prompts) that would block subsequent UIA
            # automation like enable_all.
            dismiss = self.bridge.dismiss_blocking_dialogs()
            if dismiss.get("dismissed", 0):
                self.state_store.append_event(
                    {
                        "kind": "dialogs_dismissed",
                        "dismissed": dismiss.get("dismissed", 0),
                        "clicked": dismiss.get("clicked", []),
                        "trigger": reason,
                    }
                )

        # Retry enable_all up to 3 times. Two failure modes:
        #   (1) Grid empty (checkbox_count=0) - NT hasn't populated
        #       Strategies tab yet. Retry after short delay.
        #   (2) Partial miss - UIA toggled some rows but runtime_snapshot
        #       still shows active_count<total_count (e.g. virtualized row
        #       not in tree when scanned, or Space keypress lost). Retry.
        strat_result: Dict[str, Any] = {}
        total = 0
        active = 0
        for attempt in range(3):
            # Dismiss any dialog that popped after boot (esp. "window
            # outside viewable range" - NT may show it late). Always call,
            # cheap no-op when no dialog present.
            self.bridge.dismiss_blocking_dialogs()
            strat_result = self.bridge.enable_all_strategies()
            checkbox_count = int(strat_result.get("checkbox_count", 0) or 0)
            # Verify via runtime_snapshot - UIA-based toggled count can
            # miss virtualized rows silently.
            snap = self.bridge.safe_runtime_snapshot()
            sr = snap.get("strategy_runtime", {}) if isinstance(snap, dict) else {}
            total = int(sr.get("total_count", 0) or 0)
            active = int(sr.get("active_count", 0) or 0)
            if total > 0 and active >= total:
                break
            if attempt < 2:
                time.sleep(self.strategy_enable_retry_delay_sec)

        toggled = int(strat_result.get("toggled", 0) or 0)
        self.state_store.append_event(
            {
                "kind": "strategies_enable",
                "toggled": toggled,
                "checkbox_count": strat_result.get("checkbox_count", 0),
                "details": strat_result,
                "trigger": reason,
            }
        )
        return {
            "bridge_up": bridge_up,
            "strategies_toggled": toggled,
            "strategies_active": bool(total > 0 and active >= total),
            "strategy_total": total,
            "strategy_active": active,
            "strategies_result": strat_result,
        }

    def bootstrap_start(self, bridge_wait_sec: Optional[int] = None) -> Dict[str, Any]:
        incident_id = uuid4().hex[:10]
        reason = "process_not_running"
        retry_at = str(self.runtime_state.get("nt_launch_retry_at_utc", "") or "")
        if retry_at:
            try:
                retry_time = datetime.fromisoformat(retry_at.replace("Z", "+00:00"))
                remaining = math.ceil((retry_time - datetime.now(timezone.utc)).total_seconds())
            except Exception:
                remaining = 0
            if remaining > 0:
                self._append_backoff_event(
                    "nt_launch",
                    int(self.runtime_state.get("nt_launch_failures", 0) or 0),
                    remaining,
                )
                return {
                    "state": "degraded",
                    "action": "start_retry_wait",
                    "reason": "nt_launch_backoff",
                    "incident_id": incident_id,
                    "sleep_override_sec": remaining,
                }
        if not self.process_manager.start():
            failures = int(self.runtime_state.get("nt_launch_failures", 0) or 0) + 1
            base = max(1, int(self.config.nt_launch_retry_base_sec))
            cap = max(base, int(self.config.nt_launch_retry_max_sec))
            delay = min(base * (2 ** min(failures - 1, 30)), cap)
            retry_at = datetime.fromtimestamp(time.time() + delay, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.runtime_state["nt_launch_failures"] = failures
            self.runtime_state["nt_launch_retry_at_utc"] = retry_at
            self._persist_runtime()
            self.state_store.append_event({
                "kind": "process_start", "status": "failed", "reason": reason,
                "failure_count": failures, "retry_delay_sec": delay, "retry_at_utc": retry_at,
            })
            self._append_backoff_event("nt_launch", failures, delay)
            return {
                "state": "degraded",
                "action": "start_failed",
                "reason": reason,
                "incident_id": incident_id,
                "bridge_up": False,
                "strategies_toggled": 0,
                "sleep_override_sec": delay,
                "launch_failures": failures,
            }

        self.runtime_state.pop("nt_launch_failures", None)
        self.runtime_state.pop("nt_launch_retry_at_utc", None)
        self._persist_runtime()
        self.state_store.append_event({"kind": "process_start", "status": "success", "reason": reason})
        notify_meta = self._notify(
            "process_started",
            {"status": "recovering", "action": "start_nt", "reason": reason},
            incident_id=incident_id,
        )
        restore_meta = self._enable_strategies_after_startup(
            reason=reason,
            bridge_wait_sec=max(30, int(bridge_wait_sec if bridge_wait_sec is not None else self.config.startup_grace_sec)),
        )
        if restore_meta.get("strategies_active"):
            self._clear_strategy_enable_pending()
        else:
            self._mark_strategy_enable_pending(reason, attempts=1)
        result = {
            "state": "recovering",
            "action": "start_nt",
            "reason": reason,
            "incident_id": incident_id,
            "bridge_up": restore_meta["bridge_up"],
            "strategies_toggled": restore_meta["strategies_toggled"],
            "strategies_active": restore_meta["strategies_active"],
        }
        result.update(notify_meta)
        return result

    def _attempt_reconnect(self, runtime_snapshot: Dict[str, Any], extra_event: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Run a single reconnect attempt and log the outcome as a reconnect_attempt event.

        Returns a dict with keys: success, open_positions, bridge_unreachable, details.
        `extra_event` is merged into the logged event (e.g. to record a reason tag).
        """
        open_positions = self._has_open_positions(runtime_snapshot)
        reconnect_result = self.bridge.recover_reconnect(
            flatten_first=open_positions,
            connection_names=self.config.connection_names,
        )
        success = bool(reconnect_result.get("success"))
        err_text = str(reconnect_result.get("error", "") or "").lower()
        # Bridge transport failure (NT dead, bridge not listening) is not a reconnect-logic
        # failure — callers should skip escalation and wait for the bootstrap path.
        bridge_unreachable = (not success) and any(
            marker in err_text
            for marker in ("urlopen error", "winerror 10061", "connection refused", "actively refused")
        )
        event = {
            "kind": "reconnect_attempt",
            "success": success,
            "open_positions": open_positions,
            "bridge_unreachable": bridge_unreachable,
            "details": reconnect_result,
        }
        if extra_event:
            event.update(extra_event)
        self.state_store.append_event(event)
        return {
            "success": success,
            "open_positions": open_positions,
            "bridge_unreachable": bridge_unreachable,
            "details": reconnect_result,
        }

    def _degraded_notify(
        self,
        *,
        event_type: str,
        status: str,
        reason: str,
        incident_id: str,
        action: str = "notify_only",
        state: str = "degraded",
        log_event: bool = False,
    ) -> Dict[str, Any]:
        """Build a degraded/notify-only result dict and fire a notification.

        Consolidates the three near-identical result-building blocks used by the
        no_connections branches and the restart-circuit-breaker branch.
        """
        result = {
            "state": state,
            "action": action,
            "reason": reason,
            "incident_id": incident_id,
        }
        if log_event:
            self.state_store.append_event(result)
        notify_meta = self._notify(
            event_type,
            {"status": status, "action": action, "reason": reason},
        )
        result.update(notify_meta)
        return result

    def _no_connections_retry_remaining(self) -> int:
        """Return remaining exponential cooldown before a no-connections retry."""
        attempts = int(self.runtime_state.get("no_connections_recovery_attempts", 0) or 0)
        if attempts <= 0:
            return 0
        base = max(0, int(getattr(self.config, "no_connections_recovery_cooldown_sec", 0) or 0))
        if base <= 0:
            return 0
        cap = max(base, int(getattr(self.config, "recovery_retry_max_sec", 1800) or 1800))
        cooldown = min(base * (2 ** min(attempts - 1, 30)), cap)
        now = datetime.now(timezone.utc)
        raw = self.runtime_state.get("last_no_connections_recovery_utc", "")
        if isinstance(raw, str) and raw:
            try:
                ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                return max(0, math.ceil(cooldown - (now - ts).total_seconds()))
            except Exception:
                pass
        return 0

    def _record_no_connections_recovery_attempt(self) -> None:
        self.runtime_state["last_no_connections_recovery_utc"] = _utc_now()
        self._persist_runtime()

    def _retry_delay(self, failure_count: int, base_sec: int) -> int:
        base = max(1, int(base_sec))
        cap = max(base, int(getattr(self.config, "recovery_retry_max_sec", 1800) or 1800))
        return min(base * (2 ** min(max(0, failure_count - 1), 30)), cap)

    @staticmethod
    def _retry_at(delay_sec: int) -> str:
        return datetime.fromtimestamp(time.time() + max(0, delay_sec), timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    def _append_backoff_event(
        self, retry_type: str, attempt: int, delay_sec: int, **extra: Any
    ) -> None:
        self.state_store.append_event(
            {
                "kind": "recovery_backoff",
                "retry_type": retry_type,
                "attempt": attempt,
                "delay_sec": delay_sec,
                "retry_at_utc": self._retry_at(delay_sec),
                **extra,
            }
        )

    def handle_cycle(self, health: Dict[str, Any], runtime_snapshot: Dict[str, Any]) -> Dict[str, Any]:
        self.runtime_state = self.state_store.load_runtime_state()

        status = str(health.get("status", "down")).lower()
        reasons = health.get("reasons", [])
        reason_str = ",".join(reasons) if isinstance(reasons, list) else str(reasons)

        if status == "ok":
            healthy_since = self.runtime_state.get("recovery_healthy_since_utc")
            if not isinstance(healthy_since, str) or not healthy_since:
                healthy_since = _utc_now()
                self.runtime_state["recovery_healthy_since_utc"] = healthy_since
            try:
                healthy_elapsed = (
                    datetime.now(timezone.utc)
                    - datetime.fromisoformat(healthy_since.replace("Z", "+00:00"))
                ).total_seconds()
            except (TypeError, ValueError):
                healthy_elapsed = 0
            prior_incident = self.runtime_state.get("last_incident_id", "")
            self.runtime_state["reconnect_failures"] = 0
            self.runtime_state.pop("bridge_unreachable_failures", None)
            self.runtime_state.pop("no_connections_recovery_attempts", None)
            strategy_enable_info = {}
            pending_strategy_enable = self.runtime_state.get("strategy_enable_pending")
            if isinstance(pending_strategy_enable, dict):
                attempts = int(pending_strategy_enable.get("attempts", 0) or 0) + 1
                reason = str(pending_strategy_enable.get("reason") or "pending_strategy_enable")
                strategy_enable_info = self._enable_strategies_after_startup(reason=reason, bridge_wait_sec=5)
                if strategy_enable_info.get("strategies_active"):
                    self._clear_strategy_enable_pending()
                    runtime_snapshot = self.bridge.safe_runtime_snapshot()
                else:
                    self._mark_strategy_enable_pending(reason, attempts=attempts)
            elif not runtime_snapshot.get("error"):
                total, active = self._strategy_counts(runtime_snapshot)
                if total > 0 and active < total:
                    reason = "inactive_strategies_detected"
                    strategy_enable_info = self._enable_strategies_after_startup(reason=reason, bridge_wait_sec=5)
                    if strategy_enable_info.get("strategies_active"):
                        self._clear_strategy_enable_pending()
                        runtime_snapshot = self.bridge.safe_runtime_snapshot()
                    else:
                        self._mark_strategy_enable_pending(reason, attempts=1)
            if not self.runtime_state.get("strategy_enable_pending"):
                self._store_last_good_snapshot(runtime_snapshot, health)
                stable_sec = max(1, int(getattr(self.config, "recovery_healthy_reset_sec", 300) or 300))
                restart_attempts = int(self.runtime_state.get("restart_recovery_attempts", 0) or 0)
                if healthy_elapsed >= stable_sec and restart_attempts > 0:
                    self.runtime_state["restart_recovery_attempts"] = 0
                    self.runtime_state.pop("last_restart_completed_utc", None)
                    self.state_store.append_event(
                        {
                            "kind": "recovery_backoff_reset",
                            "reason": "sustained_healthy",
                            "healthy_duration_sec": int(healthy_elapsed),
                            "previous_restart_attempts": restart_attempts,
                        }
                    )
            else:
                # Inactive strategies mean the recovery is still incomplete.
                self.runtime_state.pop("recovery_healthy_since_utc", None)
            self._persist_runtime()
            if prior_incident:
                # Log the resolution as an event but skip the Telegram send — a
                # prior reconnect_success / restart_success already notified that
                # recovery worked; a second "resolved" message is noise.
                self.state_store.append_event(
                    {
                        "kind": "notification",
                        "event_type": "incident_resolved",
                        "incident_id": prior_incident,
                        "sent": None,
                        "skipped": True,
                        "reason": "suppressed_after_success",
                    }
                )
                self._clear_incident()
            result = {"state": "healthy", "action": "none", "reason": "ok"}
            if strategy_enable_info:
                result["strategy_enable"] = strategy_enable_info
            return result

        incident_id = self._get_incident_id()
        # Any degraded cycle breaks the continuous healthy window. Preserve
        # restart attempt count until health has stayed good long enough.
        if self.runtime_state.pop("recovery_healthy_since_utc", None) is not None:
            self._persist_runtime()

        # RDP-disconnect-induced UI freeze: a disconnected RDP session detaches the
        # virtual display driver, which suspends WPF Direct3D rendering. Main thread
        # hangs while market data still flows. Before the normal reconnect/restart
        # escalation, try redirecting any disconnected RDP session to the console —
        # that re-binds the GPU and rendering resumes without touching NT.
        ui_stuck = status == "stuck" and isinstance(reasons, list) and "main_thread_unresponsive" in reasons
        if ui_stuck and hasattr(self.process_manager, "try_redirect_session_to_console"):
            redirected = self.process_manager.try_redirect_session_to_console()
            self.state_store.append_event({"kind": "rdp_redirect", "success": redirected, "incident_id": incident_id})
            if redirected:
                return self._degraded_notify(
                    event_type="rdp_redirect_attempted",
                    status=status,
                    reason="ui_thread_unresponsive_redirected",
                    incident_id=incident_id,
                    action="rdp_redirect",
                )
            # Fall through to the normal reconnect/restart flow if redirect failed.

        no_connections = isinstance(reasons, list) and "no_connections_detected" in reasons
        no_connections_wait = self._no_connections_retry_remaining() if no_connections else 0
        if no_connections and no_connections_wait > 0:
            result = self._degraded_notify(
                event_type="no_connections_detected",
                status=status,
                reason="no_connections_detected_cooldown",
                incident_id=incident_id,
                log_event=True,
            )
            result["sleep_override_sec"] = no_connections_wait
            return result

        # Safety policy: if there are no NT connections, attempt reconnect only.
        # Do not escalate to process restart from this reason alone.
        if no_connections:
            attempts = int(self.runtime_state.get("no_connections_recovery_attempts", 0) or 0) + 1
            self.runtime_state["no_connections_recovery_attempts"] = attempts
            self._record_no_connections_recovery_attempt()
            attempt = self._attempt_reconnect(runtime_snapshot, extra_event={"reason": "no_connections_detected"})
            self.runtime_state["reconnect_failures"] = 0
            if attempt["success"]:
                self._persist_runtime()
                time.sleep(self.post_reconnect_delay_sec)
                strat_result = self.bridge.enable_all_strategies()
                self.state_store.append_event(
                    {
                        "kind": "strategies_enable",
                        "toggled": strat_result.get("toggled", 0),
                        "checkbox_count": strat_result.get("checkbox_count", 0),
                        "details": strat_result,
                    }
                )
                notify_meta = self._notify(
                    "reconnect_success",
                    {
                        "status": status,
                        "action": "reconnect",
                        "reason": "no_connections_reconnect_success",
                        "strategies_toggled": strat_result.get("toggled", 0),
                    },
                )
                result = {
                    "state": "recovering",
                    "action": "reconnect",
                    "reason": "no_connections_reconnect_success",
                    "incident_id": incident_id,
                    "strategies_toggled": strat_result.get("toggled", 0),
                }
                result.update(notify_meta)
                return result

            # Keep restart path disabled for no-connections incidents.
            self._persist_runtime()
            result = self._degraded_notify(
                event_type="no_connections_detected",
                status=status,
                reason="no_connections_reconnect_failed",
                incident_id=incident_id,
                log_event=True,
            )
            result["sleep_override_sec"] = self._retry_delay(
                attempts,
                int(getattr(self.config, "no_connections_recovery_cooldown_sec", 300) or 300),
            )
            self._append_backoff_event(
                "no_connections_reconnect",
                attempts,
                result["sleep_override_sec"],
            )
            return result

        # A launched NT process is not recovery. Wait for the full restart-round
        # cooldown before starting another reconnect/restart sequence.
        if self.runtime_state.get("restart_recovery_attempts", 0) and self.runtime_state.get("last_restart_completed_utc"):
            remaining = self._restart_cooldown_remaining()
            if remaining > 0:
                self._append_backoff_event(
                    "restart_round",
                    int(self.runtime_state.get("restart_recovery_attempts", 0) or 0),
                    remaining,
                    configured_delay_sec=self._retry_delay(
                        int(self.runtime_state.get("restart_recovery_attempts", 0) or 0),
                        int(self.config.restart_cooldown_sec),
                    ),
                )
                return {
                    "state": "degraded",
                    "action": "restart_backoff_wait",
                    "reason": "restart_recovery_backoff",
                    "incident_id": incident_id,
                    "sleep_override_sec": remaining,
                }

        attempt = self._attempt_reconnect(runtime_snapshot)
        reconnect_ok = attempt["success"]
        if attempt["bridge_unreachable"]:
            # The bridge may be unreachable while NT is still running. Back off
            # these repeated checks too, and keep the counter across watchdog restarts.
            failures = int(self.runtime_state.get("bridge_unreachable_failures", 0) or 0) + 1
            self.runtime_state["bridge_unreachable_failures"] = failures
            self._persist_runtime()
            result = {
                "state": "degraded",
                "action": "wait_for_bridge",
                "reason": "bridge_unreachable",
                "incident_id": incident_id,
                "sleep_override_sec": self._retry_delay(failures, self.config.poll_interval_sec),
            }
            self._append_backoff_event("bridge_unreachable", failures, result["sleep_override_sec"])
            return result
        if reconnect_ok:
            self.runtime_state["reconnect_failures"] = 0
            self.runtime_state.pop("bridge_unreachable_failures", None)
            self._persist_runtime()
            # Give NT time for account/broker subscription to finish after the
            # connection reports Connected — strategy activation fails silently
            # when account isn't yet fully bound.
            time.sleep(self.post_reconnect_delay_sec)
            # After a successful reconnect, re-enable any strategies that went offline
            # when the broker dropped. Idempotent — already-enabled rows are skipped.
            strat_result = self.bridge.enable_all_strategies()
            self.state_store.append_event(
                {
                    "kind": "strategies_enable",
                    "toggled": strat_result.get("toggled", 0),
                    "checkbox_count": strat_result.get("checkbox_count", 0),
                    "details": strat_result,
                }
            )
            notify_meta = self._notify(
                "reconnect_success",
                {
                    "status": status,
                    "action": "reconnect",
                    "reason": reason_str or "reconnect_success",
                    "strategies_toggled": strat_result.get("toggled", 0),
                },
            )
            result = {
                "state": "recovering",
                "action": "reconnect",
                "reason": "reconnect_success",
                "incident_id": incident_id,
                "strategies_toggled": strat_result.get("toggled", 0),
            }
            result.update(notify_meta)
            return result

        failures = int(self.runtime_state.get("reconnect_failures", 0)) + 1
        self.runtime_state.pop("bridge_unreachable_failures", None)
        self.runtime_state["reconnect_failures"] = failures
        self._persist_runtime()

        if failures < self.config.reconnect_attempt_limit:
            # Exponential backoff: double the sleep each failure, capped at 8x the poll interval.
            # Base cadence stays poll_interval_sec (60s); after failures=1 sleep extra 60s → total 2m,
            # failures=2 extra 180s → total 4m. Prevents log/alert noise on permanently-bad creds.
            base = self.config.poll_interval_sec
            extra = min(base * (2 ** (failures - 1) - 1), base * 7)
            sleep_override = base + extra
            notify_meta = self._notify(
                "reconnect_retrying",
                {
                    "status": status,
                    "action": "reconnect_retry",
                    "reason": f"attempt_{failures}_failed",
                    "next_retry_sec": sleep_override,
                },
                dedupe_key=f"incident_failure:{incident_id}",
            )
            result = {
                "state": "degraded",
                "action": "reconnect_retry_wait",
                "reason": f"reconnect_attempt_{failures}_failed",
                "incident_id": incident_id,
                "sleep_override_sec": sleep_override,
            }
            self._append_backoff_event("reconnect", failures, sleep_override)
            result.update(notify_meta)
            return result

        if not self._can_restart_now():
            result = self._degraded_notify(
                event_type="restart_blocked",
                status=status,
                reason="restart_circuit_breaker_open",
                incident_id=incident_id,
            )
            result["sleep_override_sec"] = max(1, self._restart_cooldown_remaining())
            return result

        restart_reason = f"reconnect_attempt_{failures}_failed_restart"
        # Count every restart attempt, including launches that fail. A process
        # launch alone does not mean the connection incident recovered.
        self._mark_restart()
        restart_attempt = int(self.runtime_state.get("restart_recovery_attempts", 0) or 0)
        restart_delay = self._retry_delay(restart_attempt, int(self.config.restart_cooldown_sec))
        self.state_store.append_event(
            {
                "kind": "restart_attempt",
                "incident_id": incident_id,
                "attempt": restart_attempt,
                "backoff_delay_sec": restart_delay,
                "next_retry_at_utc": self._retry_at(restart_delay),
                "reason": restart_reason,
            }
        )
        restarted = self.process_manager.restart(startup_grace_sec=self.config.startup_grace_sec)
        if restarted:
            self.runtime_state["reconnect_failures"] = 0
            restore_meta = self._enable_strategies_after_startup(
                reason=restart_reason,
                bridge_wait_sec=max(30, int(self.config.startup_grace_sec)),
            )
            if restore_meta.get("strategies_active"):
                self._clear_strategy_enable_pending()
            else:
                self._mark_strategy_enable_pending(restart_reason, attempts=1)
            self.state_store.append_event(
                {
                    "kind": "restart",
                    "status": "success",
                    "incident_id": incident_id,
                    "reason": restart_reason,
                    "bridge_up": restore_meta["bridge_up"],
                    "strategies_toggled": restore_meta["strategies_toggled"],
                    "strategies_active": restore_meta["strategies_active"],
                }
            )
            self._mark_restart_completed()
            recovered = bool(restore_meta["bridge_up"] and restore_meta["strategies_active"])
            notify_meta = self._notify(
                "restart_success" if recovered else "restart_pending",
                {
                    "status": "recovering",
                    "action": "restart_nt",
                    "reason": restart_reason,
                    "strategies_toggled": restore_meta["strategies_toggled"],
                },
                dedupe_key="restart_success" if recovered else f"incident_failure:{incident_id}",
            )
            result = {
                "state": "recovering",
                "action": "restart_nt",
                "reason": restart_reason,
                "incident_id": incident_id,
                "bridge_up": restore_meta["bridge_up"],
                "strategies_toggled": restore_meta["strategies_toggled"],
                "strategies_active": restore_meta["strategies_active"],
            }
            result.update(notify_meta)
            return result

        self.state_store.append_event(
            {"kind": "restart", "status": "failed", "incident_id": incident_id, "reason": "process_restart_failed"}
        )
        self._mark_restart_completed()
        notify_meta = self._notify(
            "restart_failed",
            {"status": "degraded", "action": "restart_nt", "reason": "process_restart_failed"},
            dedupe_key=f"incident_failure:{incident_id}",
        )
        result = {
            "state": "degraded",
            "action": "restart_failed",
            "reason": "process_restart_failed",
            "incident_id": incident_id,
        }
        result.update(notify_meta)
        return result

    def manual_restart(self, bridge_wait_sec: int = 120) -> Dict[str, Any]:
        """User-initiated restart (Telegram /restart, scheduled cron).
        Records a restart timestamp so the automated cooldown path sees it.
        """
        if not self._manual_lock.acquire(blocking=False):
            return {"ok": False, "stop_mode": "", "strategies_toggled": 0, "error": "manual_restart_in_progress"}
        try:
            self.runtime_state = self.state_store.load_runtime_state()
            incident_id = uuid4().hex[:10]
            reason = "manual_telegram"

            # Pre-stop: disable all strategies via reflection. NT8 pops a
            # "N strategies running" modal on WM_CLOSE when any are active, which
            # blocks graceful shutdown. Terminating first lets taskkill proceed
            # without user interaction.
            pre_disable = self.bridge.disable_all_strategies()
            self.state_store.append_event(
                {
                    "kind": "strategies_disable",
                    "toggled": pre_disable.get("toggled", 0),
                    "count": pre_disable.get("count", 0),
                    "details": pre_disable,
                    "trigger": reason,
                }
            )

            # Force kill: WM_CLOSE triggers NT's "Save workspace?" modal which
            # blocks headless shutdown. An earlier reflection-based workspace
            # save (SaveWorkspaceAs) corrupted the file, so we skip the
            # graceful path entirely. Strategies already terminated above.
            if not self.process_manager.stop():
                ok = False
            elif not self.process_manager.start():
                ok = False
            else:
                ok = True
            stop_mode = "forced" if ok else "failed"
            if not ok:
                self.state_store.append_event(
                    {"kind": "restart", "status": "failed", "incident_id": incident_id, "reason": reason, "stop_mode": stop_mode}
                )
                self._notify("restart_failed", {"status": "degraded", "action": "manual_restart", "reason": reason, "stop_mode": stop_mode})
                return {"ok": False, "stop_mode": stop_mode, "strategies_toggled": 0, "error": "process_restart_failed"}

            self.runtime_state["reconnect_failures"] = 0
            self._mark_restart()

            restore_meta = self._enable_strategies_after_startup(reason=reason, bridge_wait_sec=bridge_wait_sec)
            bridge_up = bool(restore_meta.get("bridge_up"))
            toggled = int(restore_meta.get("strategies_toggled", 0) or 0)
            self.state_store.append_event(
                {
                    "kind": "restart",
                    "status": "success",
                    "incident_id": incident_id,
                    "reason": reason,
                    "stop_mode": stop_mode,
                    "bridge_up": bridge_up,
                }
            )
            self._notify(
                "restart_success",
                {"status": "recovering", "action": "manual_restart", "reason": reason, "stop_mode": stop_mode, "strategies_toggled": toggled},
            )
            return {
                "ok": True,
                "stop_mode": stop_mode,
                "strategies_toggled": toggled,
                "bridge_up": bridge_up,
                "error": "",
            }
        finally:
            self._manual_lock.release()
