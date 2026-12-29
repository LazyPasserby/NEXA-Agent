# -*- coding: utf-8 -*-
"""Make spoken replies audible without permanently changing the user's volume.

Windows applies the master volume of the playback endpoint to every app.  If that
slider is left at 3 %, even loud neural speech is practically inaudible (and a
wake word cannot echo back through the speakers).  This guard raises the slider
to a minimum *only while the assistant is actually speaking* and restores the
exact previous value afterwards.  It never changes a muted endpoint.
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("kurisu.audio_guard")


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
        from pycaw.pycaw import AudioUtilities
        from pycaw.utils import AudioDeviceState

        if self.output_device is None:
            return AudioUtilities.GetSpeakers()

        # A specific output_device was configured.  sounddevice's MME names are
        # truncated to 31 characters, so compare punctuation-free prefixes.
        import sounddevice as sd

        hint = str(sd.query_devices(self.output_device).get("name", ""))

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
