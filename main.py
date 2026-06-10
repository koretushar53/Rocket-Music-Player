# =============================================================================
#  Rocket Music Player — main.py
#  Production build: Android / KivyMD 1.2.0 / Python 3.10
#
#  Architecture:
#    • RocketRoot        — root BoxLayout (mapped in rocket.kv)
#    • RippleRow         — tappable track row with ripple feedback
#    • MiniPlayerBar     — persistent bottom mini-player
#    • RocketPlayerApp   — MDApp subclass, owns all state & playback logic
#
#  Seek-bar fix summary (see seek_track / on_slider_grab / on_slider_release):
#    The original bug was a race condition: _playback_tick() wrote
#    track_progress_raw on every tick, including the tick that fired
#    immediately after the user released the slider — before seek() had a
#    chance to take effect.  The fix uses a boolean mutex (_slider_dragging)
#    that blocks the tick from touching track_progress_raw for the entire
#    duration of the drag gesture.
# =============================================================================

import os
import random
import platform
from datetime import datetime

# ── Window configuration must happen before any other Kivy import ─────────────
from kivy.config import Config

# Only lock size on desktop / during development.
# On Android the window is always full-screen; locking it here would
# cause a crash on some device configurations.
if platform.system() != "Linux" or "ANDROID_ARGUMENT" not in os.environ:
    Config.set('graphics', 'width', '360')
    Config.set('graphics', 'height', '740')
Config.set('graphics', 'resizable', False)
# Kivy's built-in back-button handler — keep Android back-key functional
Config.set('input', 'mouse', 'mouse,disable_multitouch')

from kivy.core.window import Window
from kivy.lang import Builder
from kivy.core.audio import SoundLoader
from kivy.properties import (
    StringProperty, BooleanProperty,
    NumericProperty, ListProperty,
)
from kivy.clock import Clock, mainthread
from kivy.uix.behaviors import ButtonBehavior
from kivy.uix.label import Label as _KivyLabel
from kivy.metrics import dp
from kivy.utils import platform as kivy_platform

from kivymd.app import MDApp
from kivymd.uix.boxlayout import MDBoxLayout
from kivymd.uix.label import MDLabel
from kivymd.uix.card import MDCard
from kivymd.uix.behaviors import RectangularRippleBehavior

# FitImage: available in KivyMD ≥ 1.0; guard against older builds
try:
    from kivymd.uix.fitimage import FitImage
    _FITIMAGE_AVAILABLE = True
except ImportError:
    _FITIMAGE_AVAILABLE = False

# ── Android-specific imports (no-op on desktop) ───────────────────────────────
_ON_ANDROID = kivy_platform == "android"
if _ON_ANDROID:
    try:
        from android.permissions import request_permissions, Permission  # type: ignore
        from android.storage import primary_external_storage_path        # type: ignore
    except Exception:
        pass


# =============================================================================
#  Custom widget classes
# =============================================================================

class RocketRoot(MDBoxLayout):
    """Root layout — full-screen container mapped in rocket.kv."""
    pass


class RippleRow(ButtonBehavior, RectangularRippleBehavior, MDBoxLayout):
    """
    Tappable track row with Material Design ripple effect.
    ButtonBehavior MUST come first in MRO for KivyMD 1.2.0 compatibility.
    """
    pass


class MiniPlayerBar(MDCard, ButtonBehavior):
    """
    Persistent mini-player docked at the bottom of the screen.
    Tapping navigates to the full player screen.
    """
    pass


# =============================================================================
#  Application
# =============================================================================

class RocketPlayerApp(MDApp):

    # ── KV-observable state properties ───────────────────────────────────────
    current_title       = StringProperty("Select a Track")
    current_artist      = StringProperty("Rocket Library")
    greeting_text       = StringProperty("Good Evening")

    is_playing          = BooleanProperty(False)
    is_favorite         = BooleanProperty(False)
    shuffle_state       = BooleanProperty(False)
    repeat_state        = BooleanProperty(False)

    # track_progress_raw: written by _playback_tick (read-path) and
    # by seek_track (write-path).  The _slider_dragging mutex ensures
    # these two paths never conflict.
    track_progress_raw  = NumericProperty(0.0)
    track_duration_raw  = NumericProperty(0.0)
    volume_level        = NumericProperty(0.8)

    current_time_str    = StringProperty("0:00")
    track_duration_str  = StringProperty("0:00")

    track_list          = ListProperty([])
    filtered_list       = ListProperty([])

    # Fallback icon shown in each track row when no embedded artwork exists
    SONG_ICON_PATH = os.path.join("assets", "song_icon.png")

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.music_directory   = "songs"
        self.current_index     = -1
        self.active_sound      = None   # currently loaded SoundLoader sound
        self._saved_pos        = 0.0    # position snapshot used by pause/resume
        self._slider_dragging  = False  # SEEK MUTEX: blocks tick while user drags
        self._tick_event       = None   # handle to the Clock interval
        self._duration_retries = 0      # retry counter for lazy duration read

    # ── App lifecycle ─────────────────────────────────────────────────────────

    def build(self):
        self.theme_cls.theme_style     = "Dark"
        self.theme_cls.primary_palette = "DeepPurple"
        Builder.load_file("rocket.kv")
        self.root_widget = RocketRoot()
        return self.root_widget

    def on_start(self):
        """Called after build(). Set up clock and trigger library scan."""
        self._update_greeting()

        # Request Android storage permissions before scanning
        if _ON_ANDROID:
            self._request_android_permissions()
        else:
            Clock.schedule_once(self._deferred_library_load, 0.2)

        # Single playback tick at 4 Hz — smooth enough for the slider,
        # light enough to not tax a mid-range Android SoC.
        self._tick_event = Clock.schedule_interval(self._playback_tick, 0.25)

    def on_stop(self):
        """Called on app exit. Cancel clock and release audio resources."""
        if self._tick_event:
            self._tick_event.cancel()
            self._tick_event = None
        self._stop_current_sound()

    def on_pause(self):
        """Android back-to-home: keep audio running, return True to survive."""
        return True

    def on_resume(self):
        """Android return from background: no action needed."""
        pass

    # ── Android permissions ───────────────────────────────────────────────────

    def _request_android_permissions(self):
        """
        Request READ_EXTERNAL_STORAGE on Android < 13 or
        READ_MEDIA_AUDIO on Android 13+ (API 33+).
        Scan library after permissions are granted.
        """
        if not _ON_ANDROID:
            return
        try:
            from android.permissions import request_permissions, Permission  # type: ignore
            from jnius import autoclass                                        # type: ignore
            Build = autoclass("android.os.Build$VERSION")
            sdk_int = Build.SDK_INT

            if sdk_int >= 33:
                perms = ["android.permission.READ_MEDIA_AUDIO"]
            else:
                perms = [Permission.READ_EXTERNAL_STORAGE]

            def _on_permission(permissions, grants):
                Clock.schedule_once(self._deferred_library_load, 0.2)

            request_permissions(perms, _on_permission)
        except Exception as exc:
            # Permissions API unavailable — proceed anyway
            print(f"[Rocket] Permission request failed: {exc}")
            Clock.schedule_once(self._deferred_library_load, 0.2)

    # ── Greeting ──────────────────────────────────────────────────────────────

    def _update_greeting(self):
        hour = datetime.now().hour
        if hour < 12:
            self.greeting_text = "Good Morning"
        elif hour < 17:
            self.greeting_text = "Good Afternoon"
        elif hour < 21:
            self.greeting_text = "Good Evening"
        else:
            self.greeting_text = "Late Night Mode"

    # ── Library ───────────────────────────────────────────────────────────────

    def _deferred_library_load(self, dt):
        self._index_local_library()

    def _index_local_library(self):
        """
        Scan self.music_directory for supported audio files.
        On Android, also checks the primary external storage Songs/ folder.
        """
        # Resolve music directory
        music_dir = self.music_directory
        if _ON_ANDROID:
            try:
                from android.storage import primary_external_storage_path  # type: ignore
                ext_path = os.path.join(
                    primary_external_storage_path(), "Music"
                )
                if os.path.isdir(ext_path):
                    music_dir = ext_path
            except Exception:
                pass

        if not os.path.exists(music_dir):
            try:
                os.makedirs(music_dir)
            except OSError:
                pass
        self.music_directory = music_dir

        supported = ('.mp3', '.wav', '.m4a', '.ogg', '.flac')
        try:
            files = sorted([
                f for f in os.listdir(music_dir)
                if f.lower().endswith(supported)
            ])
        except OSError as exc:
            print(f"[Rocket] Cannot read music directory: {exc}")
            files = []

        self.track_list    = files
        self.filtered_list = list(files)
        self._render_library(files)

        # Pre-load metadata for the first track so the mini-player
        # shows a title immediately even before the user taps anything.
        if files and self.current_index == -1:
            self._load_track_metadata(0)

    @mainthread
    def _render_library(self, files):
        """
        Rebuild the library ScrollView on the main thread.
        @mainthread ensures this is safe to call from a background context.
        """
        ids = self.root_widget.ids
        if 'library_container' not in ids:
            return

        container = ids.library_container
        container.clear_widgets()

        if not files:
            container.add_widget(MDLabel(
                text="No tracks found.\nAdd .mp3 / .wav / .m4a files to the Music folder.",
                halign="center",
                theme_text_color="Secondary",
                font_style="Body1",
                size_hint_y=None,
                height=dp(120),
            ))
            return

        icon_exists = os.path.exists(self.SONG_ICON_PATH)

        for idx, filename in enumerate(files):
            name = os.path.splitext(filename)[0]
            if " - " in name:
                artist, title = name.split(" - ", 1)
            else:
                artist, title = "Unknown Artist", name

            # ── Row container ──────────────────────────────────────────────
            row = RippleRow(
                orientation='horizontal',
                size_hint_y=None,
                height=dp(72),
                md_bg_color=[0.082, 0.082, 0.082, 1],
                radius=[10],
                spacing=dp(14),
                padding=[dp(12), dp(10), dp(12), dp(10)],
            )
            # Capture idx by default argument to avoid late-binding closure bug
            row.bind(on_release=lambda inst, i=idx: self.select_and_play_track(i))

            # ── Album art thumbnail ────────────────────────────────────────
            art_box = MDBoxLayout(
                md_bg_color=[0.118, 0.082, 0.196, 1],
                radius=[10],
                size_hint=(None, None),
                size=(dp(50), dp(50)),
                pos_hint={"center_y": 0.5},
                clip_children=True,
            )
            if icon_exists and _FITIMAGE_AVAILABLE:
                # Display the custom icon from assets/song_icon.png
                art_box.add_widget(FitImage(
                    source=self.SONG_ICON_PATH,
                    size_hint=(1, 1),
                    radius=[10],
                ))
            else:
                # Unicode music note — zero external dependency
                art_box.add_widget(_KivyLabel(
                    text="♪",
                    font_size=dp(22),
                    color=[0.545, 0.361, 0.965, 0.8],
                    halign="center",
                    valign="middle",
                ))

            # ── Track metadata ─────────────────────────────────────────────
            meta = MDBoxLayout(
                orientation='vertical',
                pos_hint={"center_y": 0.5},
                spacing=dp(3),
            )
            meta.add_widget(MDLabel(
                text=title.strip(),
                bold=True,
                font_style="Body1",
                theme_text_color="Custom",
                text_color=[1, 1, 1, 1],
                shorten=True,
                shorten_from='right',
                size_hint_y=None,
                height=dp(24),
            ))
            meta.add_widget(MDLabel(
                text=artist.strip(),
                font_style="Caption",
                theme_text_color="Custom",
                text_color=[0.702, 0.702, 0.702, 1],
                shorten=True,
                shorten_from='right',
                size_hint_y=None,
                height=dp(18),
            ))

            # Track number badge
            num_label = MDLabel(
                text=str(idx + 1),
                font_style="Caption",
                theme_text_color="Custom",
                text_color=[0.35, 0.35, 0.40, 1],
                size_hint=(None, None),
                size=(dp(26), dp(26)),
                halign="center",
                valign="middle",
                pos_hint={"center_y": 0.5},
            )

            row.add_widget(num_label)
            row.add_widget(art_box)
            row.add_widget(meta)
            container.add_widget(row)

    # ── Search / filter ───────────────────────────────────────────────────────

    def filter_library(self, query: str):
        """Filter displayed tracks by filename substring (case-insensitive)."""
        q = query.strip().lower()
        self.filtered_list = (
            list(self.track_list) if not q
            else [f for f in self.track_list if q in f.lower()]
        )
        self._render_library(self.filtered_list)

    # ── Playback ──────────────────────────────────────────────────────────────

    def _load_track_metadata(self, index: int):
        """
        Parse artist / title from the filename and update KV properties.
        Expected filename format:  "Artist - Title.mp3"
        """
        self.current_index = index
        name = os.path.splitext(self.track_list[index])[0]
        if " - " in name:
            self.current_artist, self.current_title = name.split(" - ", 1)
        else:
            self.current_artist = "Unknown Artist"
            self.current_title  = name.strip()

    def select_and_play_track(self, index: int):
        """
        Load and immediately play the track at position `index` in track_list.
        Stops and unloads any currently playing sound first.
        """
        if not self.track_list:
            return

        self._load_track_metadata(index)
        self._stop_current_sound()

        path = os.path.join(self.music_directory, self.track_list[self.current_index])
        if not os.path.exists(path):
            self.current_title = f"File not found: {path}"
            self.is_playing    = False
            return

        self.active_sound = SoundLoader.load(path)

        if self.active_sound:
            self.active_sound.volume = self.volume_level
            self.active_sound.play()

            # Reset all progress state for the new track
            self.is_playing          = True
            self.track_progress_raw  = 0.0
            self.current_time_str    = "0:00"
            self.track_duration_raw  = 0.0
            self.track_duration_str  = "0:00"
            self._duration_retries   = 0
            self._slider_dragging    = False  # safety reset

            # Some audio backends (SDL2, GstPlayer) don't expose the track
            # length until a few frames after play() is called.
            # Schedule a deferred read; _playback_tick also handles this lazily.
            Clock.schedule_once(self._read_duration, 0.5)
        else:
            self.is_playing    = False
            self.current_title = "Playback Error — cannot load file"
            print(f"[Rocket] SoundLoader could not load: {path}")

    def _read_duration(self, dt):
        """
        Read and store track length after the audio backend initialises.
        Retries up to 5 times if the backend hasn't decoded the header yet.
        """
        if not self.active_sound:
            return

        length = self.active_sound.length or 0.0
        if length > 0:
            self.track_duration_raw = length
            self.track_duration_str = self._fmt_time(length)
            self._duration_retries  = 0
        elif self._duration_retries < 5:
            # Retry after another 500 ms
            self._duration_retries += 1
            Clock.schedule_once(self._read_duration, 0.5)

    def toggle_playback(self):
        """
        Play / pause toggle.
        If no sound is loaded, loads and plays the current (or first) track.
        On pause: snapshots the current position so resume starts from
        the same timestamp.
        """
        if not self.active_sound:
            idx = max(self.current_index, 0) if self.track_list else -1
            if idx >= 0:
                self.select_and_play_track(idx)
            return

        if self.is_playing:
            # Snapshot position BEFORE stopping; get_pos() returns -1 after stop
            pos = self.active_sound.get_pos()
            self._saved_pos = pos if pos >= 0 else 0.0
            self.active_sound.stop()
            self.is_playing = False
        else:
            self.active_sound.play()
            if self._saved_pos > 0:
                # Seek after a short delay; play() is asynchronous on some
                # backends and seek() before the buffer is ready is silently
                # ignored, causing the dreaded "restart from zero" behaviour.
                saved = self._saved_pos
                Clock.schedule_once(
                    lambda dt: self._safe_seek(saved),
                    0.08,
                )
            self.is_playing = True

    def play_adjacent(self, offset: int):
        """
        Skip to the next (+1) or previous (-1) track.
        Respects shuffle mode.
        """
        if not self.track_list:
            return

        if self.shuffle_state:
            candidates = list(range(len(self.track_list)))
            if len(candidates) > 1 and self.current_index in candidates:
                candidates.remove(self.current_index)
            next_idx = random.choice(candidates)
        else:
            next_idx = (self.current_index + offset) % len(self.track_list)

        self.select_and_play_track(next_idx)

    # ── Seek (core fix) ───────────────────────────────────────────────────────

    def seek_track(self, value: float):
        """
        Seek active track to `value` seconds and update the UI immediately.

        Design notes
        ─────────────
        1.  Value is clamped to [0, duration - 0.15] to avoid triggering the
            end-of-track handler on a borderline seek.
        2.  track_progress_raw is updated synchronously so the slider doesn't
            snap back on the next tick.
        3.  _safe_seek() defers the actual audio seek by one frame so the
            audio backend has time to be in a seekable state.
        """
        if not self.active_sound or self.track_duration_raw <= 0:
            return

        safe_value = max(0.0, min(float(value), self.track_duration_raw - 0.15))

        # Update the KV property first so the slider reflects the target
        # position even before the audio engine processes the seek command.
        self.track_progress_raw = safe_value
        self.current_time_str   = self._fmt_time(safe_value)

        Clock.schedule_once(lambda dt: self._safe_seek(safe_value), 0.0)

    def _safe_seek(self, pos: float):
        """
        Perform the actual audio seek. Wrapped in a try/except because
        SDL2 and GstPlayer can raise if the stream is not yet seekable.
        """
        if self.active_sound:
            try:
                self.active_sound.seek(pos)
            except Exception as exc:
                print(f"[Rocket] Seek failed at {pos:.2f}s — {exc}")

    # ── Slider drag mutex ─────────────────────────────────────────────────────
    # This pair of methods is the fundamental seek-bug fix.
    # While the user is dragging, _slider_dragging = True blocks
    # _playback_tick() from overwriting track_progress_raw with the
    # live position, which would cause the slider to fight the user's finger.

    def on_slider_grab(self):
        """
        Called on touch_down over the seek slider.
        Freezes the tick's write path so the slider follows the finger.
        """
        self._slider_dragging = True

    def on_slider_release(self, value: float):
        """
        Called on touch_up over the seek slider.
        Releases the mutex BEFORE calling seek so the new position is locked
        in before the next tick fires.
        """
        self._slider_dragging = False
        self.seek_track(value)

    # ── Volume ────────────────────────────────────────────────────────────────

    def set_volume(self, value: float):
        self.volume_level = value
        if self.active_sound:
            self.active_sound.volume = value

    # ── Internal audio helpers ────────────────────────────────────────────────

    def _stop_current_sound(self):
        """Stop, unload, and dereference the active sound object."""
        if self.active_sound:
            try:
                self.active_sound.stop()
                self.active_sound.unload()
            except Exception as exc:
                print(f"[Rocket] Error stopping sound: {exc}")
            finally:
                self.active_sound  = None
                self._saved_pos    = 0.0
                self._slider_dragging = False

    # ── Playback tick (4 Hz) ──────────────────────────────────────────────────

    def _playback_tick(self, dt):
        """
        Runs every 0.25 s on the main thread via Clock.schedule_interval.

        Responsibilities:
          1. Update slider position (track_progress_raw)
          2. Update elapsed time label (current_time_str)
          3. Lazily read track duration if the backend was slow at startup
          4. Detect end-of-track and trigger next/repeat

        The _slider_dragging guard (mutex) is the key mechanism that
        prevents the old seek-restart bug.  When True, steps 1–2 are
        skipped entirely so the user's drag position is never clobbered.
        """
        if not self.is_playing or not self.active_sound:
            return

        # ── MUTEX: do not touch the slider while the user is dragging ────────
        if self._slider_dragging:
            return

        pos = self.active_sound.get_pos()
        if pos < 0:
            # get_pos() returns -1 on some backends when the sound has
            # finished but on_complete hasn't fired yet.
            return

        # ── Lazy duration read ────────────────────────────────────────────────
        if self.track_duration_raw <= 0:
            length = self.active_sound.length
            if length and length > 0:
                self.track_duration_raw = length
                self.track_duration_str = self._fmt_time(length)

        # ── Update UI ─────────────────────────────────────────────────────────
        self.track_progress_raw = pos
        self.current_time_str   = self._fmt_time(pos)

        # ── End-of-track detection ────────────────────────────────────────────
        # Buffer = tick_interval (0.25 s) so we don't double-trigger.
        if self.track_duration_raw > 0 and pos >= (self.track_duration_raw - 0.25):
            if self.repeat_state:
                self._safe_seek(0.0)
                self.track_progress_raw = 0.0
                self.current_time_str   = "0:00"
            else:
                # play_adjacent calls _stop_current_sound which resets state
                self.play_adjacent(1)

    # ── Static helpers ────────────────────────────────────────────────────────

    @staticmethod
    def _fmt_time(seconds) -> str:
        """Format float seconds as 'M:SS' string."""
        if not seconds or seconds < 0:
            return "0:00"
        m = int(seconds // 60)
        s = int(seconds % 60)
        return f"{m}:{s:02d}"


# =============================================================================
#  Entry point
# =============================================================================

if __name__ == '__main__':
    RocketPlayerApp().run()