"""
Standalone retro console emulator built on libretro.py.

This module has no Red-DiscordBot or discord.py imports so it can be imported
and tested with nothing but libretro.py and Pillow. All methods are
synchronous and not thread-safe; async callers should give each live core one
dedicated worker thread -- a ``ThreadPoolExecutor(max_workers=1)`` driven
through ``loop.run_in_executor`` -- and serialize access with a lock. Not
``asyncio.to_thread``: that dispatches to a shared pool, so successive calls
against the same core can land on different threads, and a core that keeps
thread-local state misbehaves the moment they do.

Supports both the SessionBuilder API of libretro.py <= 0.6.x (the newest
release available on Python 3.11, which Red-DiscordBot requires) and the
Session constructor API of libretro.py >= 0.7. The whole of that difference
lives in :func:`_make_session`.

The clip arithmetic, the animation encoder and the fast frame grab live next
door in retro/clips.py, which needs no libretro at all. The names of theirs
that the rest of the cog imports from *here* are re-exported below, so the
split cost nothing at the call sites; anything else in clips.py is imported
from clips.py, which is where it lives.
"""

import io
import logging
import re
import types
import typing
from pathlib import Path

from .clips import (
    CLIP_EXTENSION,
    CLIP_FPS,
    CLIP_SECONDS,
    FAST_RAW_MODES,
    FAST_ROTATIONS,
    MAX_CLIP_SCALE,
    MAX_CLIP_SECONDS,
    MIN_CLIP_FRAMES,
    MIN_CLIP_SECONDS,
    CapturedClip,
    EmulatorError,
    _pillow,
    capture_plan,
    capture_step,
    clamp_clip_seconds,
    clip_frame_count,
    clip_plan,
    clip_size,
    describe_seconds,
    encode_animation,
    encode_clip,
    fast_frame_image,
    fast_frame_size,
    format_seconds,
    frame_count,
    input_budget,
    playback_seconds,
)

# This module's own names.
__all__ = [
    "RetroEmulator",
    "BUTTONS",
    "MIN_ROM_SIZE",
    "DEFAULT_FPS",
    "MAX_SRAM_SIZE",
    "RETRO_MEMORY_SAVE_RAM",
    "describe_definitions",
    "probe_core_options",
    # ...and the re-export shim. These live in retro/clips.py; they are
    # listed here because something else in this cog imports them from
    # ``retro.emulator``, which is what made splitting clips.py out cost
    # nothing at the call sites.
    #
    # It is exactly that list and no more. The shim used to carry every name
    # clips.py defines, private ones included (`_pillow`, `_SLOW_GRAB_LOGGED`,
    # `_channel_expansion_table`, `_note_slow_frame_grab`) -- which is a
    # promise nobody is owed. A Red cog is installed as a whole and imported
    # by name from Red's cog manager; nothing outside this repository can
    # import `retro.emulator` at all, let alone depend on a leading
    # underscore in it. So the ones nothing here uses are gone, and the
    # place to import a clips name that is not below is retro/clips.py.
    #
    # A few clips names are still *imported* above without being re-exported,
    # because this module's own code uses them: CLIP_FPS and MAX_CLIP_SCALE
    # are method defaults, CapturedClip and clip_size are what record_frames
    # builds, and _pillow is what the frame grabs import Pillow with.
    "CLIP_EXTENSION",
    "CLIP_SECONDS",
    "EmulatorError",
    "FAST_RAW_MODES",
    "FAST_ROTATIONS",
    "MAX_CLIP_SECONDS",
    "MIN_CLIP_FRAMES",
    "MIN_CLIP_SECONDS",
    "capture_plan",
    "capture_step",
    "clamp_clip_seconds",
    "clip_frame_count",
    "clip_plan",
    "describe_seconds",
    "encode_animation",
    "encode_clip",
    "fast_frame_image",
    "fast_frame_size",
    "format_seconds",
    "frame_count",
    "input_budget",
    "playback_seconds",
]

log = logging.getLogger("red.robloach.retro.emulator")

# Everything a core itself prints goes here, on its own logger so it can be
# turned up in isolation. See _CoreLogDriver for why it is nearly all DEBUG.
core_log = logging.getLogger("red.robloach.retro.core")

# A printf conversion specifier that made it into a log message verbatim. The
# flag characters are deliberately restrictive (no space flag) so that an
# honest "100% complete" is not mistaken for one.
FORMAT_SPECIFIER = re.compile(
    r"%[-+#0]*[0-9]*(?:\.[0-9]+)?(?:hh|h|ll|l|L|z|j|t)?[diouxXeEfFgGaAcsp]"
)

# How many core errors are allowed through at WARNING before the rest of the
# session's are demoted to DEBUG. A core that fails once per frame must not be
# able to fill the bot's log.
MAX_CORE_WARNINGS = 5

# Every field of libretro's RetroPad, in RETRO_DEVICE_ID_JOYPAD order. Which
# of them a console actually uses (and what its own manual calls them) lives
# in systems.py; this is just the set the emulator will accept.
BUTTONS = (
    "b", "y", "select", "start", "up", "down", "left", "right",
    "a", "x", "l", "r", "l2", "r2", "l3", "r3",
)

# The smallest file worth handing to a core. This is a sanity floor, not a
# header check: the consoles here range from 8 KiB NES carts upwards, and
# every core does its own validation anyway. Anything under this is a
# truncated download or an error page.
MIN_ROM_SIZE = 1024

# Consoles do not agree on a frame rate (Game Boy 59.73, NES 60.10, PAL
# machines 50), so timings are taken from the core's own av_info at runtime.
# This is only the fallback for a core that reports nothing useful.
DEFAULT_FPS = 60.0

# How big a frame is posted is decided by MIN_CLIP_WIDTH and clip_size() in
# retro/clips.py, which carry the per-console measurements the rule was
# chosen from. This used to be a DOUBLE_UP_TO_HEIGHT cutoff here: everything
# up to 256 pixels tall was drawn at 2x, which doubled the TV consoles for no
# visible gain and 2-4x the encode.

# RETRO_MEMORY_SAVE_RAM, i.e. the cartridge's battery-backed save memory. It is
# 0 in libretro.h and has been since libretro existed, but it is spelled out
# here so the SRAM code reads as something other than a magic number.
RETRO_MEMORY_SAVE_RAM = 0

# A sanity ceiling for a battery save. The largest cartridge SRAM any of these
# consoles ever shipped is 128 KiB (µCity's Game Boy Color cart reports exactly
# that), so anything past a megabyte is a core reporting nonsense and is not
# worth writing to disk on every few button presses.
MAX_SRAM_SIZE = 1024 * 1024

# -- Core options -------------------------------------------------------------
#
# libretro cores expose their own settings (region, sound quality, palette,
# ...) through RETRO_ENVIRONMENT_SET_CORE_OPTIONS and friends. Keys, values and
# labels all cross the boundary as C strings, so everything libretro.py hands
# back here is ``bytes``; the cog deals in text and in JSON-serializable dicts,
# so the two conversions live here rather than being repeated at every call
# site.


def _text(value) -> str:
    """Whatever libretro.py handed us, as a plain string."""
    if value is None:
        return ""
    if isinstance(value, memoryview):
        value = bytes(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


#: Core options the cog defaults differently from the core; an owner's own
#: setting still wins. Beetle PCE Fast starts its pads in "2 Buttons" mode,
#: where III-VI on the PC Engine layout never reach the game. (Genesis Plus
#: GX needs nothing: its "Joypad Auto" port device is 6-button whenever the
#: ROM header lists one.) A key another core does not declare is ignored.
DEFAULT_OPTIONS = types.MappingProxyType(
    {"pce_fast_default_joypad_type_p1": "6 Buttons"}
)


def _encode_options(options) -> typing.Dict[bytes, bytes]:
    """``{"gambatte_gb_colorization": "GBC"}`` -> ``{b"...": b"..."}``."""
    encoded: typing.Dict[bytes, bytes] = {}
    for key, value in {**DEFAULT_OPTIONS, **dict(options or {})}.items():
        key = key if isinstance(key, bytes) else str(key).encode("utf-8")
        value = value if isinstance(value, bytes) else str(value).encode("utf-8")
        if key and value:
            encoded[key] = value
    return encoded


def describe_definitions(definitions) -> typing.Dict[str, dict]:
    """
    Turn libretro.py's option definitions into plain, storable dictionaries.

    The input is whatever ``OptionDriver.definitions`` returns: a mapping of
    ``bytes`` key to ``retro_core_option_v2_definition``. The output is all
    text and all JSON-serializable, so the cog can keep it in Config and list
    a core's options without loading that core again::

        {"gambatte_gb_colorization": {
            "desc": "GB Colorization",
            "info": "Enables colorization of Game Boy games.",
            "default": "disabled",
            "values": [["disabled", "disabled"], ["auto", "Auto"], ...],
        }}

    ``values`` is a list of ``[value, label]`` pairs: the value is what the
    core is actually given, the label is what RetroArch would show. A
    definition's value array is fixed-length and NULL-padded, so the empty
    trailing entries are dropped here rather than everywhere downstream.
    """
    described: typing.Dict[str, dict] = {}
    for raw_key, definition in dict(definitions or {}).items():
        key = _text(raw_key) or _text(getattr(definition, "key", ""))
        if not key:
            continue
        values: typing.List[typing.List[str]] = []
        for entry in getattr(definition, "values", ()) or ():
            value = _text(getattr(entry, "value", None))
            if not value:
                # The NULL padding at the end of the array.
                continue
            label = _text(getattr(entry, "label", None)) or value
            values.append([value, label])
        described[key] = {
            "desc": _text(getattr(definition, "desc", None)),
            "info": _text(getattr(definition, "info", None)),
            "default": DEFAULT_OPTIONS.get(key)
            or _text(getattr(definition, "default_value", None)),
            "values": values,
        }
    return described


def probe_core_options(core_path, options=None) -> typing.Dict[str, dict]:
    """
    Read a core's option definitions without loading a game.

    Most cores register their options from ``retro_set_environment``, which
    runs before any content exists: Gambatte declares all 32 of its settings
    that way, as do snes9x (43) and Genesis Plus GX (62). Some do not --
    FCEUmm registers nothing at all until a ROM is loaded, and then declares
    44 -- so an empty result means "ask again once a game is running", never
    "this core has no options".

    This deliberately drives ``Core`` directly rather than going through
    ``libretro.defaults(...).build()``, because the builder insists on
    content: with none, and with a core that does not advertise no-content
    support, it raises ``ValueError("No content provided and core did not
    register support for no-content mode")``.

    Blocking C code, like everything else here: run it in a worker thread, and
    only while no other core is loaded (a libretro core is a shared object
    with process-global state).
    """
    try:
        from libretro import ArrayAudioDriver, Core, JoypadState
        from libretro.drivers.environment.composite import CompositeEnvironmentDriver
        from libretro.drivers.input.iterable import IterableInputDriver
        from libretro.drivers.options.dict import DictOptionDriver
    except Exception as exc:
        raise EmulatorError(
            f"This libretro.py cannot be asked for a core's options: {exc}"
        ) from exc

    # The *tolerant* video driver, the same one start() uses, and for a
    # sharper reason here. _make_video_driver exists because several cores
    # (snes9x, nestopia, quicknes) change their geometry while they are still
    # initialising, which on libretro.py 0.6.x makes the geometry setter
    # dereference a None _system_av_info and dump a ctypes traceback to
    # stderr. Initialising is the *only* thing this function does, so it is
    # the purest form of that case -- and it was the one path still building a
    # raw ArrayVideoDriver, so probing snes9x's options printed a traceback
    # that starting a snes9x game does not. Wrapped for the same reason
    # start() wraps it: everything this function raises is an EmulatorError.
    video = video_driver_or_error()

    core_path = Path(core_path).resolve()
    if not core_path.is_file():
        raise EmulatorError(f"Libretro core not found: {core_path}")

    def _input_generator():
        while True:
            yield JoypadState()

    option_driver = DictOptionDriver(
        version=2,
        categories_supported=True,
        variables=_encode_options(options),
    )
    drivers = {
        "audio": ArrayAudioDriver(),
        "video": video,
        "input": IterableInputDriver(_input_generator),
        "options": option_driver,
        "log": _make_log_driver(),
    }
    # A driver slot that is present but None is rejected, so drop the ones we
    # could not build. The constructor itself changed shape between releases:
    # libretro.py 0.6.x takes one positional dict of drivers, 0.7+ takes them
    # as keyword arguments. Passing a dict to the newer one would silently
    # bind it to `audio` and fail with a confusing TypeError, so try the
    # keyword form first and fall back.
    drivers = {name: driver for name, driver in drivers.items() if driver is not None}
    try:
        environment = CompositeEnvironmentDriver(**drivers)
    except TypeError:
        environment = CompositeEnvironmentDriver(drivers)

    core = None
    #: Whether retro_init has been *entered*. Set before the call rather than
    #: after it: libretro.py's thin wrapper is one ctypes call with nothing
    #: around it, so a raise gives no way to tell whether the core got as far
    #: as claiming anything, and the conservative assumption for that phase
    #: is that it did. A failure strictly earlier -- the dlopen, or
    #: retro_set_environment -- is unambiguous, and that core has genuinely
    #: never been initialised. See the finally block.
    initialised = False
    try:
        core = Core(str(core_path))
        core.set_environment(environment.environment)
        initialised = True
        core.init()
        return describe_definitions(option_driver.definitions)
    # No `except EmulatorError: raise` ahead of the catch-all, unlike
    # save_state()/load_state(), where that clause is load-bearing because the
    # body raises EmulatorError itself and would otherwise re-wrap its own
    # sentences. Nothing in this try can produce one: Core, set_environment
    # and init are libretro.py's, describe_definitions and _text raise nothing
    # at all, and this function's own two EmulatorError raises are above the
    # try. The clause could only ever have been dead.
    except Exception as exc:
        log.warning("Could not read the options of the core %s", core_path, exc_info=True)
        raise EmulatorError(f"The core's options could not be read: {exc}") from exc
    finally:
        # Deinitialise if retro_init was reached, and drop the wrapper either
        # way. That *is* unloading a core as far as this process is
        # concerned, here and everywhere else in the cog: libretro.py never
        # unmaps one (Session.__exit__ is retro_deinit followed by
        # `del self._core`, and ctypes' CDLL does not dlclose when it is
        # collected either), so a shared object this process has opened stays
        # mapped until it exits. That is fine and is not what
        # MAX_LIVE_EMULATORS is about: a merely-mapped .so holds no emulation
        # state, is handed back by dlopen the next time a game starts, and
        # costs a few megabytes of shared file mapping. Two *initialised*
        # cores, each running its own process-global state, are the hazard.
        #
        # So the guard stays, and it is the correct guard rather than a
        # missing case: retro_deinit on a core whose retro_init never ran is
        # not defined by the libretro API, and libretro.py will make the call
        # regardless -- ``Core.deinit`` documents that it "does not validate
        # that the core has been initialized". A core that frees in deinit
        # what it allocates in init would be freeing a pointer it never set.
        # An uninitialised core is a safe thing to walk away from; a
        # double-freed one is not.
        if core is not None and initialised:
            try:
                core.deinit()
            except Exception:
                # Loud, for the same reason RetroEmulator.stop is: a core
                # that would not deinitialise is an initialised core still in
                # the process, and the next game to start will load another
                # one over the top of it.
                log.exception(
                    "The core %s did not deinitialise cleanly. It may still "
                    "be initialised in this process; reload the cog if games "
                    "stop starting.",
                    core_path,
                )
        del core


class RetroEmulator:
    """
    Wraps a libretro core (Gambatte, snes9x, ...) and a loaded ROM.

    Usage::

        emulator = RetroEmulator("gambatte_libretro.so", "game.gb")
        emulator.start()
        emulator.advance(120)
        emulator.press("start", hold_frames=12, release_frames=40)
        png_bytes = emulator.screenshot()
        frames = emulator.clip_frames(CLIP_SECONDS)
        clip_bytes = emulator.record(frames, presses=[("a", 0, 12)])
        # ...or in two halves, so the encode -- which needs no core -- can
        # run outside whatever lock serializes access to this object:
        captured = emulator.record_frames(frames, presses=[("a", 0, 12)])
        clip_bytes = encode_clip(captured)
        state = emulator.save_state()
        sram = emulator.save_sram()   # None if the cart has no battery
        emulator.stop()

    ``options`` is a mapping of libretro core option keys to values (for
    example ``{"gambatte_gb_colorization": "GBC"}``) seeded before the core
    initialises; see :func:`probe_core_options` for reading what a core
    offers.
    """

    def __init__(self, core_path, rom_path, system_dir=None, options=None) -> None:
        # Resolve to an absolute path: dlopen() does not search the working
        # directory for bare filenames like "gambatte_libretro.so".
        self.core_path = Path(core_path).resolve()
        self.rom_path = Path(rom_path)
        # Core options to seed before the core initialises, as text. A core
        # only reads most of its options once, at startup, so these have to be
        # in place before retro_init() rather than poked in afterwards.
        self.options: typing.Dict[str, str] = {
            _text(key): _text(value) for key, value in dict(options or {}).items()
        }
        # Where the core should look for BIOS/firmware files, i.e. what it is
        # told when it asks RETRO_ENVIRONMENT_GET_SYSTEM_DIRECTORY. None means
        # the core is given no system directory at all, which is fine for a
        # BIOS-free core and is what libretro.py would do on its own (it
        # hands out a throwaway temporary directory).
        self.system_dir = Path(system_dir) if system_dir is not None else None
        self._pressed: frozenset = frozenset()
        self._session = None
        self._joypad_state_cls = None
        self._forget_session()

    def _forget_session(self) -> None:
        """Put the fields that describe a loaded core back to "nothing loaded".

        These five are set together by :meth:`start` and there is no state in
        which some of them are current and the rest are not, so they are
        cleared together too -- here, by ``__init__`` for an emulator that has
        never started and by :meth:`stop` for one that has finished. Written
        out in both places until now, which is exactly how a sixth field gets
        added to ``start`` and forgotten in one of the two resets.

        ``_session`` is deliberately not among them: :meth:`stop` has to take
        it *and* exit it, which is a different operation from clearing a
        field, and doing it here would hide the one failure in this module
        that must not be quiet.
        """
        self._video = None
        self._path_driver = None
        self._audio_buffer = None
        #: Whether _drain_audio has already complained. It runs once per
        #: emulated frame, so it says so once a session rather than sixty
        #: times a second; see _drain_audio.
        self._audio_drain_failed = False
        self.started = False

    # -- Lifecycle ----------------------------------------------------------

    def start(self) -> None:
        """Load the core and the ROM. Raises EmulatorError on failure."""
        if self.started:
            return
        if not self.core_path.is_file():
            raise EmulatorError(f"Libretro core not found: {self.core_path}")
        if not self.rom_path.is_file():
            raise EmulatorError(f"ROM not found: {self.rom_path}")
        if self.rom_path.stat().st_size < MIN_ROM_SIZE:
            self._log_start_failure("ROM file is too small to be a game")
            raise EmulatorError("The file is too small to be a ROM.")

        # libretro.py is imported here rather than at module scope so that the
        # cog still loads, and every command still answers, on an install
        # where the dependency is missing or broken -- the player gets this
        # sentence instead of the cog failing to import at all.
        try:
            import libretro
            from libretro import JoypadState
        except Exception as exc:  # ImportError or environment issues
            raise EmulatorError(
                f"libretro.py could not be loaded: {exc}. Reinstall the cog, "
                "or install it manually with `pip install libretro.py`."
            ) from exc

        self._joypad_state_cls = JoypadState
        video = video_driver_or_error()
        path_driver = self._make_path_driver(libretro)
        log_driver = _make_log_driver()

        def input_generator():
            while True:
                yield self._current_joypad()

        try:
            session = _make_session(
                libretro,
                self.core_path,
                self.rom_path,
                video=video,
                path_driver=path_driver,
                log_driver=log_driver,
                options=_encode_options(self.options),
                input_generator=input_generator,
            )
            session.__enter__()
        except Exception as exc:
            self._log_start_failure(exc)
            if "Failed to load game" in str(exc):
                # libretro.py raises this bare RuntimeError when the core's
                # retro_load_game() returns false, i.e. the core rejected the
                # content (corrupt file, HTML page saved as a ROM, ...).
                raise EmulatorError(
                    "The core could not load this ROM. It may be corrupt, or "
                    "for a different console than its file extension says."
                ) from exc
            raise EmulatorError(f"Failed to start the core: {exc}") from exc

        self._session = session
        self._video = video
        self._path_driver = path_driver
        self.started = True
        self._audio_buffer = self._find_audio_buffer(session)
        self._audio_drain_failed = False

    @staticmethod
    def _find_audio_buffer(session):
        """
        The live sample array libretro.py appends to, if we can empty it.

        Checked once, on a buffer that is still empty, so the per-frame drain
        never has to guess.
        """
        try:
            buffer = session.audio.buffer
            del buffer[:]
        except Exception:
            log.debug(
                "This libretro.py exposes no clearable audio buffer; memory "
                "use may grow during long sessions.",
                exc_info=True,
            )
            return None
        return buffer

    def _drain_audio(self) -> None:
        """
        Throw away the audio the session has accumulated.

        libretro.py's ArrayAudioDriver appends every sample the core produces
        to an ``array("h")`` that nothing ever empties: about 176 KiB per
        emulated second at 44.1 kHz stereo, so a channel that plays for an
        hour would be sitting on 600 MiB of audio nobody can hear. The cog
        posts silent clips, so the samples are dropped as they arrive.

        A failure here used to set ``self._audio_buffer`` to None, which
        turned the drain off for the rest of the session -- silently, and on
        the strength of one bad call. That is the wrong way round: the thing
        being protected against is a leak of hundreds of megabytes, and the
        cost of trying again next frame is one attribute read and a
        ``del``. So it keeps trying, and says so once. Once, because this
        runs sixty times an emulated second and a warning per frame would be
        its own denial of service on the log.
        """
        buffer = self._audio_buffer
        if buffer is None:
            return
        try:
            del buffer[:]
        except Exception:
            if not self._audio_drain_failed:
                self._audio_drain_failed = True
                log.warning(
                    "Could not empty the libretro audio buffer for %s; memory "
                    "use may grow while this game is running. This is "
                    "reported once per session.",
                    self.core_path,
                    exc_info=True,
                )

    def _make_path_driver(self, libretro):
        """
        Build the driver that answers the core's directory questions.

        A libretro core that needs firmware asks the frontend for its "system
        directory" (``RETRO_ENVIRONMENT_GET_SYSTEM_DIRECTORY``) and looks for
        the BIOS there. libretro.py exposes that through its path driver:
        ``ExplicitPathDriver(system=...)``, handed to ``with_paths()`` on the
        0.6.x SessionBuilder or to the ``path=`` argument of the 0.7+
        ``Session`` constructor. Left alone, libretro.py points every core at
        a fresh temporary directory, so a BIOS could never be found.

        Returns None (and logs) if anything about it fails: every core this
        cog ships is BIOS-free, so an old or unusual libretro.py should still
        play games rather than refuse to start.
        """
        if self.system_dir is None:
            return None
        driver_cls = getattr(libretro, "ExplicitPathDriver", None)
        if driver_cls is None:
            log.warning(
                "This libretro.py has no ExplicitPathDriver, so cores cannot "
                "be told where to find BIOS files."
            )
            return None
        try:
            root = self.system_dir.parent
            # libretro.py 0.6.0 requires all four of these to be set: it calls
            # os.makedirs() on each unconditionally, and makedirs(None) throws.
            # They are passed as str, not Path, because 0.6.0's PathLike branch
            # does fsencode(value.encode()) and a pathlib.Path has no .encode().
            directories = {
                "system": self.system_dir,
                "assets": root / "assets",
                "save": root / "save",
                "playlist": root / "playlist",
            }
            for path in directories.values():
                path.mkdir(parents=True, exist_ok=True)
            return driver_cls(
                corepath=str(self.core_path),
                **{key: str(path) for key, path in directories.items()},
            )
        except Exception as exc:
            log.warning(
                "Could not point the core at the system directory %s (%s); "
                "a core that needs a BIOS will not find one.",
                self.system_dir,
                exc,
            )
            return None

    def _log_start_failure(self, exc) -> None:
        """Log everything useful for diagnosing a start failure."""
        rom_exists = self.rom_path.is_file()
        rom_size: object = None
        head = b""
        if rom_exists:
            try:
                rom_size = self.rom_path.stat().st_size
                with open(self.rom_path, "rb") as rom_file:
                    head = rom_file.read(MIN_ROM_SIZE)
            except OSError:
                pass
        hint = ""
        if head.lstrip()[:1] == b"<":
            hint = "; the ROM looks like an HTML page, not a game"
        elif rom_exists and isinstance(rom_size, int) and rom_size < MIN_ROM_SIZE:
            hint = "; the ROM is far too small to be a game"
        log.error(
            "Failed to start the emulator: %s (core=%s, rom=%s, rom_exists=%s, rom_size=%s%s)",
            exc,
            self.core_path,
            self.rom_path,
            rom_exists,
            rom_size,
            hint,
        )

    def stop(self) -> None:
        """
        Unload the game and free the core. Safe to call more than once.

        The failure in here is the one failure in this module that must not
        be quiet. Everything above has already been dropped -- the session,
        the drivers, ``started`` -- so an unload that did not happen leaves a
        core *running* in the process with nothing pointing at it, while the
        cog goes on believing its single MAX_LIVE_EMULATORS slot is free and
        loads another one over the top of it. Two live libretro cores share
        one process's global state and segfault the bot. Nobody can act on
        this from Discord; the owner reading the log is the only person who
        can, so it is logged at error with its traceback rather than
        swallowed.
        """
        session, self._session = self._session, None
        self._forget_session()
        if session is not None:
            try:
                session.__exit__(None, None, None)
            except Exception:
                log.exception(
                    "The libretro core %s did not unload cleanly. It may "
                    "still be loaded in this process, which is the one state "
                    "this cog runs a single emulator at a time to avoid; "
                    "reload the cog if games stop starting.",
                    self.core_path,
                )

    close = stop

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()

    # -- Timing -------------------------------------------------------------

    @property
    def av_info(self):
        """The core's reported audio/video info, or None before it starts."""
        if self._video is None:
            return None
        try:
            return self._video.system_av_info
        except Exception:
            return None

    @property
    def fps(self) -> float:
        """
        The frame rate this core actually runs at.

        Gambatte reports 59.727, fceumm 60.100 and a PAL core 50.0, so
        anything that converts between seconds and frames has to ask rather
        than assume 60.
        """
        av_info = self.av_info
        try:
            rate = float(av_info.timing.fps)
        except Exception:
            return DEFAULT_FPS
        # A core that has not finished initialising can report 0.
        return rate if 1.0 <= rate <= 1000.0 else DEFAULT_FPS

    @property
    def aspect_ratio(self) -> float:
        """
        The width:height ratio the picture is meant to be shown at.

        Console pixels are usually not square: the NES reports 1.306 and the
        SNES 1.333 for a 256x224 frame, so drawing them at a flat 2x makes
        everything look tall and thin.
        """
        av_info = self.av_info
        try:
            ratio = float(av_info.geometry.aspect_ratio)
        except Exception:
            ratio = 0.0
        if ratio > 0.0:
            return ratio
        try:
            width, height = self._frame_size()
            return width / height
        except Exception:
            return 4 / 3

    def frames_for_seconds(self, seconds: float) -> int:
        return frame_count(self.fps, seconds)

    def clip_frames(self, seconds: float = CLIP_SECONDS) -> int:
        """How many emulated frames a clip of this length covers here."""
        return clip_frame_count(self.fps, seconds)

    # -- Input and emulation ------------------------------------------------

    def _current_joypad(self):
        return self._joypad_state_cls(**{name: True for name in self._pressed})

    def _require_started(self) -> None:
        if not self.started:
            raise EmulatorError("The emulator is not running.")

    @staticmethod
    def _check_button(button: str) -> str:
        button = str(button).lower()
        if button not in BUTTONS:
            raise EmulatorError(f"Unknown button {button!r}; expected one of {BUTTONS}")
        return button

    def advance(self, frames: int = 1) -> None:
        """Run the core for the given number of frames."""
        self._require_started()
        try:
            for _ in range(max(0, frames)):
                self._session.run()
                # Every frame, so the audio libretro.py hoards never outgrows
                # one frame's worth; see _drain_audio().
                #
                # Inside the loop, not in the `finally` below, which is where
                # this lived and which binds to the *try* -- one drain per
                # advance() call however many frames it ran. The bulk callers
                # are real and routine: a three second boot is advance(~180)
                # (BOOT_SECONDS in retro/timing.py, used by retro/session.py
                # and retro/restore.py), which at 44.1 kHz stereo is ~530 KiB
                # of array("h") piled up before anything empties it, on every
                # game start and every reboot. Draining per frame makes the
                # peak what the comment above and _drain_audio's own docstring
                # have always claimed it was: one frame's worth, ~2.9 KiB.
                self._drain_audio()
        except Exception as exc:
            raise EmulatorError(f"The core crashed while running: {exc}") from exc
        finally:
            # And once more, for the two cases the loop cannot cover: a frame
            # that raised may still have handed samples over before it did, and
            # advance(0) runs no frames at all but is still a caller asking for
            # the console to be left tidy. On the ordinary path this is one
            # attribute read and a `del` on an already-empty buffer.
            self._drain_audio()

    def reset(self) -> None:
        """
        Reboot the machine: libretro's ``retro_reset``, i.e. the power switch.

        The cartridge stays in and its battery memory stays put -- resetting a
        console has never wiped a save file, and ``retro_reset`` does not
        reallocate the save RAM region -- so what this throws away is the
        *moment*, not the player's in-game save. An emulator test holds the
        real core to both halves of that.

        A frame is run afterwards for the same reason :meth:`load_state` runs
        one: the video driver still holds the picture from before the reset,
        so a screenshot or a clip taken immediately would open on a stale
        frame.

        Blocking, like everything else here, so callers run it in a worker
        thread. Raises EmulatorError if the core is not running or refuses.
        """
        self._require_started()
        try:
            self._session.reset()
        except Exception as exc:
            raise EmulatorError(f"The core could not be reset: {exc}") from exc
        self.advance(1)

    # -- Save states --------------------------------------------------------

    def save_state(self) -> bytes:
        """
        Serialize the whole machine (CPU, RAM, video, audio) into bytes.

        The blob is only meaningful to the same core, but it does not depend
        on the core *instance*: it can be handed to a freshly started
        emulator running the same ROM, which is how a session resumes after
        the emulator has been freed.
        """
        self._require_started()
        try:
            core = self._session.core
            size = core.serialize_size()
            if not size:
                raise EmulatorError("This core does not support save states.")
            buffer = bytearray(size)
            if not core.serialize(buffer):
                raise EmulatorError("The core refused to write a save state.")
        except EmulatorError:
            raise
        except Exception as exc:
            raise EmulatorError(f"The save state could not be created: {exc}") from exc
        return bytes(buffer)

    def load_state(self, data: bytes) -> None:
        """
        Restore a blob from :meth:`save_state` into the running core.

        A frame is run afterwards because the video driver still holds the
        picture from before the restore; without it a screenshot or clip
        would start on a stale frame.
        """
        self._require_started()
        if not data:
            raise EmulatorError("The save state is empty.")
        try:
            core = self._session.core
            size = core.serialize_size()
            if size and len(data) != size:
                raise EmulatorError(
                    f"The save state is {len(data)} bytes but this core "
                    f"expects {size}; it was probably made with a different "
                    "core or game."
                )
            if not core.unserialize(bytes(data)):
                raise EmulatorError("The core refused to load the save state.")
        except EmulatorError:
            raise
        except Exception as exc:
            raise EmulatorError(f"The save state could not be loaded: {exc}") from exc
        self.advance(1)

    # -- Core options -------------------------------------------------------

    @property
    def _option_driver(self):
        """The running session's option driver, or None if it has none."""
        if self._session is None:
            return None
        try:
            return self._session.options
        except Exception:
            return None

    def option_definitions(self) -> typing.Dict[str, dict]:
        """
        Everything this core has told us about its own settings, as text.

        See :func:`describe_definitions` for the shape. Empty if the core has
        registered nothing (or this libretro.py exposes no option driver),
        which is not the same as the core having no options.
        """
        driver = self._option_driver
        if driver is None:
            return {}
        try:
            return describe_definitions(driver.definitions)
        except Exception:
            log.debug("Could not read the core's option definitions.", exc_info=True)
            return {}

    def set_option(self, key: str, value: str) -> bool:
        """
        Change a setting on the running core.

        Writing to the option driver raises the "variables have changed" flag,
        which the core notices the next time it polls. Cores differ in how much
        of that they honour mid-game -- a palette usually changes at once, a
        region setting usually waits for a restart -- so the caller should
        treat a True here as "the core has been told", not "the picture
        changed".
        """
        driver = self._option_driver
        if driver is None:
            return False
        try:
            driver.variables[_text(key).encode("utf-8")] = _text(value).encode("utf-8")
        except Exception:
            log.warning("Could not set the core option %s.", key, exc_info=True)
            return False
        return True

    # -- Battery saves (SRAM) -----------------------------------------------
    #
    # A save state is a snapshot of the whole machine and is only loadable by
    # the exact build of the core that wrote it: update the core and every
    # state on disk becomes a size mismatch (see load_state). SRAM is the
    # opposite -- it is the cartridge's own battery-backed memory, the same
    # bytes an original cart would hold, in a format that does not change --
    # so it is kept alongside the state as insurance. The state restores the
    # exact moment; the SRAM restores the player's in-game save.

    def _save_ram(self) -> typing.Optional[memoryview]:
        """A writable view of the cartridge's battery memory, or None."""
        if not self.started:
            return None
        try:
            memory = self._session.core.get_memory(RETRO_MEMORY_SAVE_RAM)
        except Exception:
            log.debug("This core does not expose its save RAM.", exc_info=True)
            return None
        if memory is None:
            return None
        try:
            size = len(memory)
        except Exception:
            return None
        # A cartridge with no battery reports either a NULL pointer (None
        # above) or a zero-length region; both are normal, not errors.
        if size <= 0:
            return None
        if size > MAX_SRAM_SIZE:
            log.warning(
                "The core %s reports %s bytes of save RAM, which is past the "
                "%s byte ceiling; ignoring it.",
                self.core_path.name,
                size,
                MAX_SRAM_SIZE,
            )
            return None
        return memory

    def save_sram(self) -> typing.Optional[bytes]:
        """
        The cartridge's battery save, or None if this game has none.

        None is the normal answer for a cart with no battery (a NES test ROM,
        most Game Boy puzzle games): it means "nothing to keep", not "this
        failed". Never raises.
        """
        memory = self._save_ram()
        if memory is None:
            return None
        try:
            return bytes(memory)
        except Exception:
            log.warning("Could not read the save RAM.", exc_info=True)
            return None

    def load_sram(self, data: bytes) -> bool:
        """
        Write a battery save back into the running game.

        Must be called *after* the game is loaded, because the core only
        allocates its save memory once it knows what cartridge it is holding.
        Returns False when there is nothing to restore into, or when the blob
        does not fit the region the core reports -- neither is worth raising
        over, since the fallback is simply a fresh save file.
        """
        if not data:
            return False
        memory = self._save_ram()
        if memory is None:
            return False
        size = len(memory)
        if len(data) != size:
            # A different revision of the same game, or a cart whose save size
            # depends on a core option. Restoring a prefix would hand the game
            # a half-written save file, which is worse than a clean one.
            log.warning(
                "Not restoring %s bytes of save RAM into a %s byte region.",
                len(data),
                size,
            )
            return False
        try:
            memory[:] = bytes(data)
        except Exception:
            log.warning("Could not restore the save RAM.", exc_info=True)
            return False
        return True

    @property
    def sram_size(self) -> int:
        """How many bytes of battery save this game has, 0 if it has none."""
        memory = self._save_ram()
        return 0 if memory is None else len(memory)

    # -- Video --------------------------------------------------------------
    #
    # Pillow is imported through :func:`clips._pillow`, which is where the
    # lazy import and its "Pillow could not be loaded" EmulatorError live.
    # There used to be a byte-for-byte copy of it here as a staticmethod, on
    # a module that already imports the original -- two definitions of the
    # same four lines, either of which could be fixed without the other.

    def _screenshot(self):
        """
        The driver's current frame, or an EmulatorError if there isn't one.

        Before the core has rendered anything, ArrayVideoDriver has a buffer
        but no dimensions, and raises a bare TypeError deep inside itself.
        """
        try:
            shot = self._video.screenshot()
        except Exception as exc:
            raise EmulatorError(f"No video frame is available yet: {exc}") from exc
        if shot is None:
            raise EmulatorError("No video frame is available yet.")
        return shot

    def _frame_size(self) -> "tuple":
        """
        The core's own frame size in pixels, cheaply if that is possible.

        :func:`fast_frame_size` reads it off the video driver; the fallback is
        a full screenshot(), which is also what raises EmulatorError when the
        core has not rendered anything yet.
        """
        size = fast_frame_size(self._video)
        if size is not None:
            return size
        shot = self._screenshot()
        return shot.width, shot.height

    def output_size(self, scale: int = MAX_CLIP_SCALE) -> "tuple":
        """
        The size a frame should be shown at, in pixels.

        ``scale`` is a *ceiling* on how many times over the frame may be
        drawn, not an instruction: :func:`clip_size` enlarges a frame only
        while the picture would be narrower than a message column, so a Game
        Boy's square pixels land on exactly 320x288 while a NES frame stays at
        its own 224 lines and comes out 293x224 rather than tall and narrow.
        ``scale=1`` therefore means "the console's own resolution", which is
        what a caller wanting a native screenshot asks for.
        """
        self._require_started()
        frame_width, frame_height = self._frame_size()
        return clip_size(frame_width, frame_height, self.aspect_ratio, scale)

    def _native_frame_image(self):
        """
        Grab the current screen as a Pillow image, at the core's own size.

        The core's native pixel format (RGB565/XRGB8888/RGB1555) is decoded
        straight out of the video driver's framebuffer by Pillow -- see
        :func:`fast_frame_image` -- and only if that is not possible does
        ArrayVideoDriver.screenshot() convert it a pixel at a time. Both
        produce the same bytes.

        No resize happens here, which is what a recording wants: captured
        frames are kept at the core's resolution and each distinct picture is
        enlarged exactly once, at encode time (see :func:`encode_clip`),
        instead of every frame being enlarged before the encoder merges the
        identical ones anyway.
        """
        Image = _pillow()
        image = fast_frame_image(self._video, Image)
        if image is None:
            shot = self._screenshot()
            image = Image.frombuffer(
                "RGBA", (shot.width, shot.height), bytes(shot.data), "raw", "RGBA", 0, 1
            ).convert("RGB")
        return image

    def screenshot(self, scale: int = MAX_CLIP_SCALE) -> bytes:
        """
        Return the current screen as PNG bytes, at the size it would be posted.

        :meth:`_native_frame_image` plus the NEAREST resize -- nearest so the
        picture stays crisp pixel art rather than a blurry upscale.

        This used to go through a ``_frame_image(size=None, *, scale)`` in
        between, which recordings passed an explicit ``size`` to for the
        mid-clip-geometry-change case. They now keep native frames and leave
        every resize to :func:`encode_clip`, which left ``size`` with exactly
        one caller in the whole repository -- a test -- so the method was a
        parameter kept alive by its own test and one line of body besides.
        A test that wants a frame at a pinned size can say
        ``_native_frame_image().resize(size, Image.NEAREST)``, which is what
        this line is.

        ``_pillow()`` is reached for inside the branch rather than above it.
        It was called twice per grab: once here and once immediately again
        inside :meth:`_native_frame_image`, when the only thing the outer call
        was ever needed for was the ``Image.NEAREST`` in a resize that a 1x
        console never performs at all.
        """
        self._require_started()
        image = self._native_frame_image()
        size = self.output_size(scale=scale)
        if size != image.size:
            image = image.resize(size, _pillow().NEAREST)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    def record(
        self,
        frames: int,
        *,
        fps: int = CLIP_FPS,
        presses: "typing.Iterable | None" = None,
    ) -> bytes:
        """
        Run the core for ``frames`` frames and return the clip as image bytes.

        Exactly :meth:`record_frames` handed to :func:`encode_clip`, and
        nothing else -- those two carry the whole story (the press schedule
        and the seam on the first, the resize and the WebP parameters on
        the second). This stays as the convenient form, but the encode is the
        most expensive CPU step of a button press and needs no core at all,
        so a caller that serializes emulator access behind a lock should call
        the halves itself and hold the lock only for the capture. Which is
        every production caller there is: nothing in retro/ calls this any
        more, only the tests that drive a real core.
        """
        return encode_clip(self.record_frames(frames, fps=fps, presses=presses))

    @staticmethod
    def encode_captured(captured) -> bytes:
        """
        Encode what :meth:`record_frames` captured. Touches no core.

        :func:`encode_clip` reached through the emulator, so a caller that
        has one in hand does not have to import the clips module to finish a
        recording it started -- and, more to the point, so that a *stand-in*
        emulator can answer the same two calls. It is a staticmethod because
        it genuinely needs nothing from ``self``: that is what makes it safe
        to run with the emulator lock released, and on any thread.
        """
        return encode_clip(captured)

    def record_frames(
        self,
        frames: int,
        *,
        fps: int = CLIP_FPS,
        presses: "typing.Iterable | None" = None,
    ) -> CapturedClip:
        """
        Run the core for ``frames`` frames and capture the clip's pictures.

        Everything :meth:`record` does short of the encode: the returned
        :class:`CapturedClip` is a plain value -- native-size Pillow images,
        their durations, and the size the clip posts at -- that
        :func:`encode_clip` turns into the final bytes without touching the
        emulator again.

        ``frames`` is required, on both halves. It used to default to None and
        fall back to ``self.clip_frames(CLIP_SECONDS)``, which no caller ever
        took -- a clip length is a per-guild setting, so the caller has already
        had to read and clamp it (see ``clamp_clip_seconds``) before it gets
        this far, and a default of "one second" here was a second answer to
        that question in a place with no business having one.

        There is no ``scale`` either. It was a ceiling handed straight to
        :meth:`output_size`, and nothing in retro/ or tests/ ever passed
        anything but the default: the one production call is
        ``emulator.record_frames(self.clip_frames(emulator), presses=...)``.
        A non-default scale is still reachable where it is actually wanted, on
        :meth:`screenshot` and :meth:`output_size`, which is where the native
        screenshots the test suite hashes come from.

        ``presses`` is a sequence of ``(button, start_frame, hold_frames)``
        triples, scheduled against the frames *of this window*, so the clip
        shows the game reacting to the input rather than only its end state.
        Overlapping entries are fine: they are simply held at the same time.
        A press scheduled at frame 0 goes down *before* the first emulated
        frame, and the first picture is not taken until ``core_fps / fps``
        frames later, so by the time the player sees anything the console has
        had a whole picture's worth of time to answer the button.

        The capture cadence is the *end* of each span -- frames ``step - 1``,
        ``2 * step - 1`` and so on, plus the window's very last frame -- which
        is what makes the opening picture show the press landing and the
        closing picture the state the next clip carries on from. See
        :func:`capture_plan`, which carries the measurements. The default one
        second (60 emulated Game Boy frames) at 15 fps is a 15 picture clip,
        every picture worth exactly four emulated frames. Identical
        consecutive frames cost almost nothing -- the encoder merges them and
        adds their durations together -- so a game sitting on a static screen
        produces a handful of kilobytes, and a short clip of one can
        legitimately come back out as a single frame holding the whole clip's
        duration.

        A press is fitted to the recording by the caller (see
        :func:`input_budget` and ``RetroView.press_plan``); what happens here
        is only the final safety clamp, which keeps a press inside the window
        but does not promise the release will be *seen*.

        **Every frame is emulated exactly once, in order, and every one of
        them is accounted for by some picture's duration.** The loop advances
        the core by one frame and *then* takes the picture when the plan asks
        for one, so the picture the plan calls index ``i`` is the game after
        ``i + 1`` frames, and the last one is the game after all ``frames`` of
        them. A frame the plan skips is still emulated and still counted in
        the duration of the next picture taken, so nothing is run past
        unaccounted for and nothing is photographed twice -- which is the
        whole of why the next clip, which picks the console up on the very
        next frame, joins onto this one with no repeat and no gap. See the
        seam block in retro/clips.py, which carries the per-core measurements,
        and which is also where the pre-roll that used to sit in front of this
        loop is written up: it skipped between 1 and 16 frames at every seam
        and did not fix what it was written for.

        A clip with a press in it is therefore emulated frame for frame like
        any other, so ``input_budget``'s promise -- that the button is up
        before the last picture worth a whole step of playback -- is the
        schedule's own arithmetic rather than something this loop has to
        preserve across a shifted window.

        Note that this is the *only* thing that advances the emulation: the
        console is frozen between one clip and the next.
        """
        self._require_started()
        core_fps = self.fps
        frames = max(1, int(frames))

        # frame index -> buttons that go down / come up on that frame, keyed
        # by the clip's own frames, which is what the loop below counts with
        # and what the caller laid the schedule out against. The clamp is the
        # last-ditch guarantee that every button is up before the clip's last
        # frame however the schedule was built.
        down: dict = {}
        up: dict = {}
        for button, start, hold in presses or ():
            button = self._check_button(button)
            start = max(0, min(int(start), frames - 1))
            end = max(start + 1, min(start + int(hold), frames))
            down.setdefault(start, set()).add(button)
            up.setdefault(end, set()).add(button)

        images = []
        # The size the clip posts at, taken from the first captured frame and
        # then held for the rest of the clip: a core that changes resolution
        # part-way through must not produce frames of two different sizes,
        # and pinning the answer here is what keeps that true once
        # encode_clip resizes everything to it. It cannot be worked out
        # before the loop, because a core that has just been loaded has not
        # rendered anything yet. Only the *size* is decided here: the
        # pictures themselves stay at the core's own resolution, so a clip's
        # worth of them costs native memory rather than scale-squared times
        # it, and the NEAREST enlargement is paid once per distinct picture
        # at encode time instead of once per frame now.
        size = None
        held: set = set()
        # One duration per captured picture rather than one for the clip, so
        # the clip plays for exactly as long as it emulated: a picture stands
        # for the frames ending on it, which is ``capture_step`` of them for
        # all but the appended closing one. Giving that shorter closing
        # picture a full 67ms made a half second clip play 7% slow.
        #
        # :func:`clip_plan` rather than capture_plan plus the conversion,
        # because the cog has to know the same total *before* it has a clip:
        # an edit does not replace the clip already on the message until that
        # one has had its playing time on screen (see MAX_PACE_SECONDS in
        # retro/timing.py), and "how long does it play for" must be the same
        # question there as here.
        #
        # What this loop produces still plays for exactly as long as it
        # emulated. One thing downstream may shorten it, and only in one
        # direction: RetroView drops any opening picture that is byte
        # identical to the still already on the message, along with its
        # duration, so the clip opens on something the viewer has not just
        # spent a picture looking at (see clips.trim_repeated_opening). That
        # happens after this, on the captured value, and it drops playback
        # and never emulation -- every frame below is still run exactly once
        # and the window's last frame is still the picture the clip ends on.
        plan = dict(clip_plan(core_fps, frames, fps))
        durations: typing.List[int] = []
        # `index` counts the clip's own frames and is the only counter there
        # is: the schedule, the plan, the durations and every docstring here
        # are all in terms of it. There used to be a second one, `window`,
        # counting the frames the pre-roll ran in front of the recording --
        # and the gap between the two was exactly the gap the seam should not
        # have had. See the seam block in retro/clips.py.
        try:
            for index in range(frames):
                if index in up:
                    held -= up[index]
                if index in down:
                    held |= down[index]
                self._pressed = frozenset(held)
                self.advance(1)
                duration = plan.get(index)
                if duration is not None:
                    if size is None:
                        size = self.output_size()
                    images.append(self._native_frame_image())
                    durations.append(duration)
        finally:
            self._pressed = frozenset()

        if not images:
            raise EmulatorError("No video frames were captured.")
        return CapturedClip(images, durations, size)


def _make_log_driver():
    """
    Keep the core's own chatter out of the bot's log.

    libretro.py's default log driver builds a logger called ``libretro``,
    forces it to DEBUG, and staples a StreamHandler onto it, so every line a
    core prints lands on the bot's stderr at the core's own level. Gambatte
    alone emits a dozen INFO lines per boot.

    Worse, most of those lines are useless. ``retro_log_printf_t`` is a C
    *variadic* function, and ctypes cannot express varargs for a callback:
    libretro.py binds it as ``CFUNCTYPE(None, retro_log_level, c_char_p)``, so
    only the format string ever arrives and the arguments are gone for good.
    That is where ``[Gambatte] %s`` in the bot's log comes from, and no log
    driver can recover it -- the data never crosses the boundary. Those lines
    carry nothing, so they are dropped outright.

    Everything that survives is logged at DEBUG (bar the first few errors),
    under ``red.robloach.retro.core``, so turning core logging back on is one
    logging config change away.

    Returns None if this libretro.py has no usable log driver to subclass, in
    which case the caller leaves logging alone.
    """
    try:
        from libretro import UnformattedLogDriver
    except Exception:
        log.debug("This libretro.py has no UnformattedLogDriver to build on.", exc_info=True)
        return None

    class _CoreLogDriver(UnformattedLogDriver):
        def __init__(self) -> None:
            # Passing a logger is what stops the base class attaching its own
            # StreamHandler (and its unbounded record-keeping filter) to a
            # global "libretro" logger.
            super().__init__(logger=core_log)
            self._warned = 0

        # 0.6.x calls this with (level, fmt, *args); 0.7+ with (level, fmt).
        def log(self, level, fmt: bytes, *args) -> None:
            try:
                message = bytes(fmt).decode("utf-8", "replace").strip()
            except Exception:
                return
            if not message or FORMAT_SPECIFIER.search(message):
                return
            severity = logging.DEBUG
            if getattr(level, "name", "") == "ERROR" and self._warned < MAX_CORE_WARNINGS:
                self._warned += 1
                severity = logging.WARNING
            core_log.log(severity, "%s", message)

    try:
        return _CoreLogDriver()
    except Exception:
        log.debug("Could not build the core log driver.", exc_info=True)
        return None


def video_driver_or_error():
    """
    :func:`_make_video_driver`, with a libretro.py it cannot drive translated.

    Both callers -- :func:`probe_core_options` and
    :meth:`RetroEmulator.start` -- want exactly this, because everything they
    raise has to be an EmulatorError. They each wrapped it themselves, in the
    same five lines with the same sentence, which is two places for the
    wording to drift and two places to forget the wrap.

    Public because `[p]retrodiagnose` calls it on its own, as the one
    end-to-end check that needs no core, no ROM and no disk: if this raises,
    every press in every channel is going to fail the same way.
    """
    try:
        return _make_video_driver()
    except Exception as exc:
        raise EmulatorError(
            f"This libretro.py is not one the cog can drive: {exc}"
        ) from exc


def _make_video_driver():
    """
    An ArrayVideoDriver that tolerates SET_GEOMETRY before av_info arrives.

    Several cores (snes9x, nestopia, quicknes) change their geometry while
    the core is still initialising, at which point libretro.py 0.6.0's
    geometry setter dereferences a ``_system_av_info`` that is still None and
    spews an ``Exception ignored on calling ctypes callback`` traceback to
    stderr. Nothing downstream needs the value -- the screenshot is sized
    from the dimensions passed to each video refresh -- so it is dropped.
    """
    from libretro import ArrayVideoDriver

    class _TolerantArrayVideoDriver(ArrayVideoDriver):
        @property
        def geometry(self):
            return ArrayVideoDriver.geometry.fget(self)

        @geometry.setter
        def geometry(self, value) -> None:
            if self._system_av_info is None:
                log.debug("Ignoring SET_GEOMETRY before the core reported av_info.")
                return
            ArrayVideoDriver.geometry.fset(self, value)

    return _TolerantArrayVideoDriver()


def _make_session(
    libretro,
    core_path,
    rom_path,
    *,
    video,
    path_driver,
    log_driver,
    options,
    input_generator,
):
    """
    A libretro.py session for this core and ROM, on whichever API is installed.

    The one place the 0.6-vs-0.7 difference lives, which is why it is a named
    function and not a block in the middle of :meth:`RetroEmulator.start`.
    That method has six jobs -- validate the ROM, import libretro.py, build
    the drivers, build the session, classify whatever went wrong and assign the
    result -- and this is the only one of them with a second implementation of
    itself inside it. Having it here means "which libretro.py are we talking
    to?" is answerable in one place rather than by reading a hundred-line
    method to find out.

    Returns the session *unentered*. ``__enter__`` is the caller's, on purpose:
    it is where the core actually loads the content, so it is the call that
    produces the "Failed to load game" that start() translates into a sentence
    for the player, and it belongs in the same try as the rest of that
    classification rather than being hidden in here.

    ``options`` is the output of :func:`_encode_options`, i.e. already
    ``{bytes: bytes}``; an empty mapping means "say nothing about options".

    **Both branches are load-bearing and neither may be deleted.** 0.6.x is
    the newest release available on Python 3.11, which Red-DiscordBot requires
    and which CI runs a leg of.
    """
    builder_defaults = getattr(libretro, "defaults", None)
    if builder_defaults is not None:
        # libretro.py <= 0.6.x: SessionBuilder API.
        builder = (
            builder_defaults(str(core_path))
            .with_content(str(rom_path))
            .with_input(input_generator)
            .with_video(video)
        )
        if path_driver is not None and hasattr(builder, "with_paths"):
            # Overrides the TempDirPathDriver that defaults() installs,
            # whose system directory is a throwaway temp folder.
            builder = builder.with_paths(path_driver)
        if log_driver is not None and hasattr(builder, "with_log"):
            builder = builder.with_log(log_driver)
        if options and hasattr(builder, "with_options"):
            # Seeds a DictOptionDriver with these values, which it keeps when
            # the core registers its own definitions. An unknown key, or a
            # value the core does not offer, is ignored and the core sees its
            # own default instead -- so a setting left over from an older build
            # of a core can never stop a game from starting.
            builder = builder.with_options(options)
        return builder.build()

    # libretro.py >= 0.7: Session constructor API.
    kwargs = {"input": input_generator, "video": video}
    if path_driver is not None:
        kwargs["path"] = path_driver
    if log_driver is not None:
        kwargs["log"] = log_driver
    if options:
        kwargs["options"] = options
    try:
        return libretro.Session(str(core_path), str(rom_path), **kwargs)
    except TypeError:
        # A libretro.py whose Session takes no options= argument. The game
        # matters more than the setting, so start it anyway and say why the
        # setting did nothing.
        if "options" not in kwargs:
            raise
        log.warning(
            "This libretro.py does not accept core options at startup, so %s "
            "of them were ignored.",
            len(kwargs.pop("options")),
        )
        return libretro.Session(str(core_path), str(rom_path), **kwargs)
