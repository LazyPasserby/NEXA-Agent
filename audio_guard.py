# -*- coding: utf-8 -*-
"""Temporary Windows playback levels for NEXA speech and active listening.

Windows applies the master volume of the playback endpoint to every app.  A
reply guard lifts it to a minimum only while the assistant is speaking, when an
unmuted endpoint would otherwise be inaudible.  For active command capture,
ListenVolumeDucker does the phone-like opposite: gently lowers the endpoint,
then restores the same level when the capture ends.  Both leave a muted
endpoint muted, never overwrite a user's later slider change, and never keep a
permanent change to the user's volume.
"""
from __future__ import annotations

import logging
import math
import threading
from typing import Any

log = logging.getLogger("kurisu.audio_guard")


def _resolve_device(output_device=None):
    """Pick the playback endpoint used by the assistant (COM must be ready)."""
    from pycaw.pycaw import AudioUtilities
    from pycaw.utils import AudioDeviceState

    if output_device is None:
        return AudioUtilities.GetSpeakers()

    # A specific output_device was configured.  sounddevice's MME names are
    # truncated to 31 characters, so compare punctuation-free prefixes.
    import sounddevice as sd

    hint = str(sd.query_devices(output_device).get("name", ""))

    def norm(text: str) -> str:
        return "".join(ch for ch in (text or "").lower() if ch.isalnum())

    wanted = norm(hint)
    if wanted:
        for dev in AudioUtilities.GetAllDevices():
            try:
                if dev.state != AudioDeviceState.Active:
                    continue
                # Render endpoints have MMDevice ids starting with {0.0.0.
                if not str(getattr(dev, "id", "")).startswith("{0.0.0."):
                    continue
                name = norm(dev.FriendlyName)
                if name and wanted and (wanted.startswith(name) or name.startswith(wanted)):
                    return dev
            except Exception:
                continue
        log.warning("Configured playback endpoint '%s' was not found; checking the default speaker", hint)
    return AudioUtilities.GetSpeakers()


def target_level(original: float, minimum: float) -> float:
    """Return the level to use during speech for an unmuted endpoint."""
    original = max(0.0, min(1.0, float(original)))
    minimum = max(0.0, min(1.0, float(minimum)))
    return max(original, minimum)


class OutputVolumeGuard:
    """Context manager: temporarily lift the Windows playback volume to a floor."""

    def __init__(self, output_device: Any = None, enabled: bool = True, min_level: float = 0.45):
        self.output_device = output_device
        self.enabled = bool(enabled)
        self.min_level = max(0.0, min(1.0, float(min_level)))
        self._com = False
        self._volume = None
        self._original: float | None = None
        self._applied: float | None = None
        self.device_name: str | None = None
        self.status = "idle"

    def _resolve_device(self):
        """Pick the playback endpoint actually used by the speaker."""
        return _resolve_device(self.output_device)

    def __enter__(self) -> "OutputVolumeGuard":
        if not self.enabled or self.min_level <= 0.0:
            self.status = "disabled"
            return self
        try:
            import pythoncom

            pythoncom.CoInitialize()
            self._com = True
            device = self._resolve_device()
            self.device_name = str(device.FriendlyName)
            volume = device.EndpointVolume
            original = float(volume.GetMasterVolumeLevelScalar())
            muted = bool(volume.GetMute())
            if muted:
                # Respect an explicit mute; the reply text still appears on screen.
                self.status = "muted"
                log.warning("System output '%s' is muted; assistant speech will not be audible", self.device_name)
                return self
            desired = target_level(original, self.min_level)
            if desired > original + 0.005:
                volume.SetMasterVolumeLevelScalar(desired, None)
                self._volume = volume
                self._original = original
                self._applied = float(volume.GetMasterVolumeLevelScalar())
                self.status = "boosted"
                log.info(
                    "Speech volume guard: '%s' raised temporarily from %.0f%% to %.0f%%",
                    self.device_name, original * 100, self._applied * 100,
                )
            else:
                self.status = "already_audible"
                log.debug("Speech volume guard: '%s' at %.0f%% (no change needed)", self.device_name, original * 100)
        except Exception as exc:
            self.status = "unavailable"
            log.warning("Speech volume guard unavailable: %s: %s", type(exc).__name__, exc)
            self._release_com()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            if self._volume is not None and self._original is not None and self._applied is not None:
                current = float(self._volume.GetMasterVolumeLevelScalar())
                if abs(current - self._applied) <= 0.03:
                    self._volume.SetMasterVolumeLevelScalar(self._original, None)
                    restored = float(self._volume.GetMasterVolumeLevelScalar())
                    log.info("Speech volume guard: restored '%s' to %.0f%%", self.device_name or "output", restored * 100)
                else:
                    # The user moved the slider while we were talking: their newer
                    # choice wins over our temporary boost.
                    log.info(
                        "Speech volume guard: volume changed during playback (%.0f%%); leaving it as the user set it",
                        current * 100,
                    )
        except Exception as exc:
            log.warning("Could not restore system volume: %s: %s", type(exc).__name__, exc)
        finally:
            self._release_com()
        return False

    def _release_com(self) -> None:
        self._volume = None
        if self._com:
            self._com = False
            try:
                import pythoncom

                pythoncom.CoUninitialize()
            except Exception:
                pass
        self._applied = None
        self._original = None



def duck_level(original: float, factor: float = 0.7, floor: float = 0.08) -> float:
    """Lower a positive master level a little for listening; never raise it."""
    original = max(0.0, min(1.0, float(original)))
    factor = max(0.0, min(1.0, float(factor)))
    floor = max(0.0, min(1.0, float(floor)))
    if original <= 0.0 or factor >= 1.0 or original <= floor:
        return original
    return min(original, max(floor, original * factor))


class ListenVolumeDucker:
    """Temporarily lower the Windows render endpoint only during active capture.

    This is a shared system master level (there is no per-app software mixer here).
    It is lowered gently, restored after the capture window with the same level,
    and never overrides a newer user setting or touches an unrelated output device.
    COM is initialized on the thread making each call and no interface pointer is
    shared between threads: synchronous restore works from Tk and worker threads.
    """

    def __init__(self, enabled: bool = True, factor: float = 0.7, floor: float = 0.08,
                 output_device: Any = None, backend: Any = None):
        self.enabled = bool(enabled)
        self.factor = self._clamped(factor, 0.7)
        self.floor = self._clamped(floor, 0.08)
        self.output_device = output_device
        self._backend = backend
        self._tolerance = 0.015
        self._lock = threading.RLock()
        self._held: dict[str, Any] | None = None
        self._closed = False
        self.status = "idle"

    @property
    def active(self) -> bool:
        """True while a level change made by this guard is still ours to undo."""
        with self._lock:
            return self._held is not None

    @staticmethod
    def _clamped(value: Any, default: float) -> float:
        try:
            number = float(value)
            if not math.isfinite(number):
                number = default
        except (TypeError, ValueError):
            number = default
        return max(0.0, min(1.0, number))

    @classmethod
    def from_config(cls, cfg: dict, backend: Any = None) -> "ListenVolumeDucker":
        raw = cfg.get("listen_duck") if isinstance(cfg.get("listen_duck"), dict) else {}
        return cls(
            enabled=bool(raw.get("enabled", True)),
            factor=cls._clamped(raw.get("factor", 0.7), 0.7),
            floor=cls._clamped(raw.get("floor", 0.08), 0.08),
            output_device=cfg.get("tts_output_device"), backend=backend,
        )

    def _with_com(self, operation):
        if self._backend is not None:
            return operation()
        import pythoncom
        pythoncom.CoInitialize()
        try:
            return operation()
        except Exception:
            raise
        finally:
            pythoncom.CoUninitialize()

    def _endpoint(self) -> dict[str, Any]:
        if self._backend is not None:
            device = self._backend.resolve_device(self.output_device)
        else:
            device = _resolve_device(self.output_device)
        return {
            "device_id": str(getattr(device, "id", "") or ""),
            "name": str(getattr(device, "FriendlyName", "") or "output"),
            "volume": device.EndpointVolume,
        }

    def duck(self) -> bool:
        """Lower the current output once; additional calls while held are no-ops."""
        with self._lock:
            if self._closed or not self.enabled or self.factor >= 1.0:
                return False
            if self._held is not None:
                return True
            try:
                return bool(self._with_com(self._duck_locked))
            except Exception as exc:
                self.status = "unavailable"
                log.warning("Listening volume guard unavailable: %s: %s", type(exc).__name__, exc)
                return False

    def _duck_locked(self) -> bool:
        endpoint = self._endpoint()
        volume = endpoint["volume"]
        original = float(volume.GetMasterVolumeLevelScalar())
        if bool(volume.GetMute()):
            self.status = "muted"
            return False
        desired = duck_level(original, self.factor, self.floor)
        if desired >= original - 0.005:
            self.status = "no_change"
            return False
        try:
            volume.SetMasterVolumeLevelScalar(desired, None)
        except Exception:
            # Some backends report an error after changing the endpoint; try
            # to put the observed original value back before propagating it.
            try:
                now = float(volume.GetMasterVolumeLevelScalar())
                if abs(now - original) > 0.005:
                    volume.SetMasterVolumeLevelScalar(original, None)
            except Exception:
                pass
            raise
        applied = float(volume.GetMasterVolumeLevelScalar())
        if applied >= original - 0.005:
            self.status = "no_change"
            return False
        self._held = {"device_id": endpoint["device_id"], "name": endpoint["name"],
                      "original": original, "applied": applied}
        self.status = "ducked"
        log.info("Listening volume: '%s' lowered temporarily from %.0f%% to %.0f%%",
                 endpoint["name"], original * 100, applied * 100)
        return True

    @staticmethod
    def _same_device(held: dict[str, Any], endpoint: dict[str, Any]) -> bool:
        if held["device_id"] and endpoint["device_id"]:
            return held["device_id"] == endpoint["device_id"]
        return held["name"] == endpoint["name"]

    def release(self) -> bool:
        """Restore only our still-unchanged ducked value; safe to call repeatedly."""
        with self._lock:
            if self._held is None:
                return False
            try:
                return bool(self._with_com(self._restore_locked))
            except Exception as exc:
                log.warning("Could not restore listening volume: %s: %s", type(exc).__name__, exc)
                return False

    def _restore_locked(self) -> bool:
        held = self._held
        if held is None:
            return False
        endpoint = self._endpoint()
        if not self._same_device(held, endpoint):
            self._held = None
            self.status = "idle"
            log.info("Listening volume: output device changed; leaving the new device's volume alone")
            return False
        volume = endpoint["volume"]
        current = float(volume.GetMasterVolumeLevelScalar())
        if bool(volume.GetMute()) or abs(current - held["applied"]) > self._tolerance:
            self._held = None
            self.status = "idle"
            log.info("Listening volume: volume changed while listening (%.0f%%); leaving the user's value",
                     current * 100)
            return False
        original = held["original"]
        failure = None
        try:
            volume.SetMasterVolumeLevelScalar(original, None)
        except Exception as exc:
            failure = exc
        restored = float(volume.GetMasterVolumeLevelScalar())
        if abs(restored - original) <= self._tolerance:
            self._held = None
            self.status = "idle"
            log.info("Listening volume: restored '%s' to %.0f%%", endpoint["name"], restored * 100)
            return True
        if failure is not None:
            if abs(restored - current) > self._tolerance:
                # The backend partly applied our restore before erroring. Keep
                # that observed level rather than repeatedly overwriting it.
                self._held = None
                self.status = "idle"
                log.warning("Listening volume: restore was incomplete at %.0f%%; keeping that level", restored * 100)
                return False
            raise failure
        # No exception, but the endpoint did not settle at the requested level.
        # Keep the still-applied lease for an explicit retry.
        held["applied"] = restored
        return False

    def close(self) -> bool:
        """Cancel future ducking and restore the current lease."""
        with self._lock:
            self._closed = True
            return self.release()
