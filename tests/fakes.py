"""Stand-ins for Discord, Red's Config, and the emulator.

The cog tests drive the *real* Retro and the *real* RetroView (real
discord.py View machinery, real component payloads) against these. Only the
three things a unit test cannot have are faked:

* Discord itself -- channels, messages and interactions, which record what
  the cog said and did rather than sending it anywhere;
* Red's Config, which is an in-memory dict with the same await/async-with
  shape;
* the emulator, because a libretro core is a process-global shared object
  that takes seconds to boot. :class:`FakeEmulator` keeps the same contract
  as :class:`retro.emulator.RetroEmulator`; the real one is covered against
  real cores in ``test_emulator.py``.

Importing this module needs discord.py, and ``redbot`` (real or stubbed).
"""

import collections
import io
import sys
import types
import typing
import zipfile
from pathlib import Path

import discord

from retro.emulator import (
    EmulatorError,
    capture_step,
    clip_frame_count,
    encode_animation,
    frame_count,
    input_budget,
)

# A stand-in ROM: big enough to pass the cog's MIN_ROM_SIZE, not a zip, and
# not an HTML error page. The cog never looks at a ROM's contents, and the
# fake emulator never runs it, so no real game is needed for these tests.
ROM_BYTES = bytes(range(256)) * 512          # 128 KiB, like a GBC cartridge
NES_BYTES = b"NES\x1a" + bytes(range(256)) * 96  # 24 KiB, with an iNES header

try:
    from PIL import Image

    HAS_PILLOW = True
except ImportError:  # pragma: no cover - Pillow is in requirements-dev
    Image = None
    HAS_PILLOW = False

#: Frames per clip in the animations FakeEmulator produces. Small enough to
#: be free, more than one so a clip really is an animation and a test can
#: read its last frame.
FAKE_CLIP_FRAMES = 3
#: Each frame's duration, so `FAKE_CLIP_FRAMES * FAKE_FRAME_MS` milliseconds
#: is one clip's worth of footage.
FAKE_FRAME_MS = 1000


def _tiny_animation(seed, frames=FAKE_CLIP_FRAMES, size=(8, 8)):
    """A real, minimal animated clip that decodes back to ``frames`` frames."""
    images = []
    for index in range(frames):
        image = Image.new("RGB", size)
        # Every frame different, so the encoder cannot merge them into one and
        # the decoded frame count is exactly what went in.
        image.putpixel((0, 0), ((seed + index) % 251, index % 241, 7))
        images.append(image)
    return encode_animation(images, FAKE_FRAME_MS)


class _FakeCapture(typing.NamedTuple):
    """A captured-but-not-encoded fake clip.

    The real one (clips.CapturedClip) carries Pillow images for the encoder
    to enlarge; this one carries the finished bytes, because a fake clip is
    made whole. What matters is that it is a distinct *kind* of thing from a
    clip, so a cog that forgot to encode one would post this instead of
    bytes and every clip assertion in the suite would say so.
    """

    payload: bytes


class FakeEmulator:
    """A stand-in with the same contract as RetroEmulator."""

    #: Every instance built during a test, newest last.
    instances = []
    #: Give this fake a battery save of that many bytes; 0 means "a cartridge
    #: with no battery", which is the common case.
    sram_bytes = 0
    #: What option definitions a started core reports, keyed by core name.
    definitions_by_core = {}

    def __init__(self, core_path, rom_path, system_dir=None, options=None):
        self.core_path = Path(core_path)
        self.rom_path = Path(rom_path)
        self.system_dir = Path(system_dir) if system_dir is not None else None
        self.options = dict(options or {})
        self.runtime_options = {}
        self.started = False
        self.frame = 0
        self.loaded_from = None
        self.last_presses = None
        self.sram = None
        self.loaded_sram = None
        #: How many times this instance has been power-cycled; see reset().
        self.resets = 0
        FakeEmulator.instances.append(self)

    @classmethod
    def reset_all(cls):
        """Forget every instance and every per-test setting.

        Not called ``reset``: that is a real method on RetroEmulator now
        (libretro's ``retro_reset``, which `[p]retroreset` goes through), and
        a classmethod of the same name would shadow it on every instance.
        """
        cls.instances = []
        cls.sram_bytes = 0
        cls.definitions_by_core = {}

    # -- lifecycle
    def start(self):
        if not self.rom_path.is_file():
            raise EmulatorError(f"ROM not found: {self.rom_path}")
        self.started = True
        if FakeEmulator.sram_bytes:
            # A freshly booted cartridge's battery memory, all 0xFF like an
            # erased chip, allocated only once the game is loaded.
            self.sram = bytearray(b"\xff" * FakeEmulator.sram_bytes)

    def stop(self):
        self.started = False

    close = stop

    def _require(self):
        if not self.started:
            raise EmulatorError("The emulator is not running.")

    # -- timing
    @property
    def fps(self):
        # Gambatte's real rate, so the frame arithmetic under test is the
        # arithmetic that runs in production -- and never a tidy 60.
        return 59.7275

    def frames_for_seconds(self, seconds):
        return max(1, round(self.fps * seconds))

    def clip_frames(self, seconds):
        return clip_frame_count(self.fps, seconds)

    # -- arithmetic the real class does not have
    #
    # retro/clips.py's timing functions are plain functions of a frame rate
    # (the cog calls them that way: see RetroView.press_plan), so there is no
    # wrapper for them on RetroEmulator. These three are the same functions
    # with this fake's own rate filled in, purely so the tests that check a
    # schedule can ask the emulator under test rather than repeating 59.7275.
    def frames_for_ms(self, ms):
        return frame_count(self.fps, float(ms) / 1000.0)

    def capture_step(self, clip_fps=15):
        return capture_step(self.fps, clip_fps)

    def input_budget(self, frames, clip_fps=15):
        return input_budget(self.fps, frames, clip_fps)

    # -- emulation
    def advance(self, frames=1):
        self._require()
        self.frame += max(0, frames)

    def reset(self):
        """A power cycle: the machine starts over, the cartridge does not.

        The frame counter *is* this fake's machine state -- it is what its
        save state carries -- so putting it back to zero is exactly "the game
        is at its boot state again". ``self.sram`` is deliberately left
        alone, because ``retro_reset`` does not reallocate a cartridge's
        battery memory and resetting a real console never wiped a save.
        """
        self._require()
        self.frame = 0
        self.resets += 1
        self.advance(1)

    def record(self, frames, *, fps=15, presses=None):
        return self.encode_captured(
            self.record_frames(frames, fps=fps, presses=presses)
        )

    def record_frames(self, frames, *, fps=15, presses=None):
        """The capture half, as the real emulator splits it.

        The real one hands back frames for the caller to encode, so that the
        cog can capture with its emulator lock held and encode with it given
        back (see RetroEmulator.record_frames and clips.encode_clip). This
        fake has no frames to hand over, so it carries the bytes it would
        have produced and ``encode_captured`` gives them straight back --
        which keeps a fake clip byte-for-byte what it always was, while
        still making the cog go through both halves.
        """
        self._require()
        self.last_presses = list(presses or ())
        self.frame += frames or 300
        if HAS_PILLOW:
            # A real, tiny animation rather than a sentinel, so a test can
            # open a clip and look at its last picture the way the channel
            # does. The frame count is the emulated frame number, so one clip
            # is still distinguishable from another.
            return _FakeCapture(_tiny_animation(self.frame))
        return _FakeCapture(
            b"RIFF\0\0\0\0WEBPVP8X"
            + f"frame={self.frame}".encode().ljust(58, b"\0")
        )

    @staticmethod
    def encode_captured(captured):
        """Hand back the bytes ``record_frames`` already made.

        Deliberately tolerant of being handed real bytes: a test that builds
        a clip some other way should not have to know about _FakeCapture.
        """
        return getattr(captured, "payload", captured)

    def screenshot(self, scale=2):
        self._require()
        return b"PNG" + str(self.frame).encode()

    def save_state(self):
        self._require()
        return f"STATE:{self.frame}".encode().ljust(64, b"\0")

    def load_state(self, data):
        self._require()
        if not data:
            raise EmulatorError("The save state is empty.")
        text = data.rstrip(b"\0").decode("utf-8", "replace")
        if not text.startswith("STATE:"):
            raise EmulatorError("The core refused to load the save state.")
        self.frame = int(text.split(":", 1)[1])
        self.loaded_from = self.frame
        self.advance(1)

    # -- battery saves
    def save_sram(self):
        if not self.started or not self.sram:
            return None
        return bytes(self.sram)

    def load_sram(self, data):
        if not self.started or not data or self.sram is None:
            return False
        if len(data) != len(self.sram):
            return False
        self.sram[:] = data
        self.loaded_sram = bytes(data)
        return True

    @property
    def sram_size(self):
        return 0 if not self.sram else len(self.sram)

    # -- core options
    @property
    def core_name(self):
        return self.core_path.name.split("_libretro")[0]

    def option_definitions(self):
        if not self.started:
            return {}
        return dict(FakeEmulator.definitions_by_core.get(self.core_name, {}))

    def option_value(self, key):
        return self.runtime_options.get(key, self.options.get(key))

    def set_option(self, key, value):
        if not self.started:
            return False
        self.runtime_options[key] = value
        return True


# -- Red's Config -------------------------------------------------------------


class FakeValue:
    """One Config value: awaitable, settable, and usable as a context."""

    def __init__(self, store, key, default):
        self.store, self.key, self.default = store, key, default

    def __await__(self):
        async def get():
            value = self.store.get(self.key, self.default)
            return dict(value) if isinstance(value, dict) else value

        return get().__await__()

    def __call__(self):
        return self

    async def set(self, value):
        self.store[self.key] = value

    async def clear(self):
        self.store.pop(self.key, None)

    async def __aenter__(self):
        self._working = self.store.setdefault(self.key, self.default)
        return self._working

    async def __aexit__(self, *exc):
        self.store[self.key] = self._working
        return False


class FakeScope:
    def __init__(self, store, defaults=None):
        self.store = store
        self.defaults = defaults or {}

    async def set(self, value):
        """Write the whole scope at once, as Red's ``Group.set()`` does.

        Red replaces the group's stored value outright (and refuses anything
        that is not a dict), which is what lets the migration copy a channel
        across in one write instead of one per key -- the JSON driver
        rewrites the entire settings file on every set(). Done in place so a
        test holding a reference to the store still sees it.
        """
        if not isinstance(value, dict):
            raise ValueError("You may only set the value of a group to be a dict.")
        self.store.clear()
        self.store.update(value)

    async def clear(self):
        """Throw the whole scope away, as Red's ``Group.clear()`` does.

        Red deletes the row rather than writing the defaults back, so a
        cleared channel stops appearing in ``all_channels()`` altogether --
        which is the property the cog's record lifecycle depends on. See
        :meth:`FakeConfig.all_channels`.
        """
        self.store.clear()

    def __getattr__(self, name):
        if name in ("store", "defaults"):
            raise AttributeError(name)
        default = self.defaults.get(name)
        if isinstance(default, dict):
            default = dict(default)
        return FakeValue(self.store, name, default)


class FakeConfig:
    """One cog-name's worth of Red's Config, in memory.

    Red keys every stored value by the cog's *class name*, which is exactly
    what the RetroCog -> Retro rename changes, so these are handed out of a
    registry keyed the same way (see :class:`FakeConfigFactory`). A handle
    fetched under the old name really does see a different store, which is
    what makes the migration testable at all.
    """

    def __init__(self, cog_name="Retro"):
        self.cog_name = cog_name
        self.globals = {}
        self.channels = {}
        self._global_defaults = {}
        self._channel_defaults = {}

    def register_global(self, **kwargs):
        self._global_defaults.update(kwargs)

    def register_channel(self, **kwargs):
        self._channel_defaults.update(kwargs)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        default = self._global_defaults.get(name)
        if isinstance(default, dict):
            default = dict(default)
        return FakeValue(self.globals, name, default)

    async def set(self, value):
        """Write every global at once.

        Red's Config delegates attribute access to its *global* group, so
        ``config.set`` really is that group's ``set`` and writes the whole
        global scope in one call -- which is how the migration copies the
        old namespace's settings without one whole-file write per setting.
        Registered defaults are not part of the stored value, here or in
        Red: they are merged in on read by :meth:`all`.
        """
        if not isinstance(value, dict):
            raise ValueError("You may only set the value of a group to be a dict.")
        self.globals.clear()
        self.globals.update(value)

    async def all(self):
        """Registered defaults with whatever has been stored on top, as Red does."""
        merged = {
            key: dict(value) if isinstance(value, dict) else value
            for key, value in self._global_defaults.items()
        }
        merged.update(
            {
                key: dict(value) if isinstance(value, dict) else value
                for key, value in self.globals.items()
            }
        )
        return merged

    def channel_from_id(self, channel_id):
        return FakeScope(
            self.channels.setdefault(int(channel_id), {}), self._channel_defaults
        )

    async def all_channels(self):
        """Every channel that has something stored, with defaults merged.

        A channel with nothing stored is deliberately absent, which is what
        Red answers: there is no row for a channel that has never been
        written to, or whose scope has been cleared. Without that, a test
        could never tell "forgotten" from "written back as the defaults".
        """
        out = {}
        for channel_id, data in self.channels.items():
            if not data:
                continue
            merged = dict(self._channel_defaults)
            merged.update(data)
            out[channel_id] = merged
        return out


class FakeConfigFactory:
    """Red's ``Config.get_conf``, handing out one store per cog name."""

    def __init__(self, default_name="Retro"):
        self.stores = {}
        self.default_name = default_name
        #: Set to raise from get_conf, for the "Config is unavailable" path.
        self.broken = None

    def get_conf(self, cog_instance, identifier=None, force_registration=False, cog_name=None):
        if self.broken is not None:
            raise self.broken
        if cog_name is None:
            cog_name = (
                type(cog_instance).__name__
                if cog_instance is not None
                else self.default_name
            )
        return self.stores.setdefault(cog_name, FakeConfig(cog_name))

    def store(self, cog_name):
        """The store for one cog name, created if it does not exist yet."""
        return self.stores.setdefault(cog_name, FakeConfig(cog_name))

    def forget(self, cog_name):
        """Throw one name's store away, so the next cog built sees nothing."""
        self.stores.pop(cog_name, None)


# -- Discord ------------------------------------------------------------------


class FakeMessage:
    _next_id = 1000

    def __init__(self, channel, **kwargs):
        FakeMessage._next_id += 1
        self.id = FakeMessage._next_id
        self.channel = channel
        self.attachments = []
        self.edits = []
        self.kwargs = kwargs
        #: Set to make every edit raise, the way a deleted message or a lost
        #: permission does. The interaction has its own flag; this is the other
        #: route to the same message, which RetroView._edit falls back to when
        #: the click's token is dead. See _edit_without_interaction.
        self.fail_edits = False

    @property
    def jump_url(self):
        return f"https://discord.test/{self.id}"

    async def edit(self, **kwargs):
        if self.fail_edits:
            raise discord.HTTPException(
                types.SimpleNamespace(status=404, reason="Not Found"),
                {"code": 10008, "message": "Unknown Message"},
            )
        self.edits.append(kwargs)
        return self

    async def delete(self):
        return None

    def to_reference(self, **kwargs):
        return None


class FakePermissions:
    def __init__(self, view_channel=True, manage_messages=False):
        self.view_channel = view_channel
        # What the cog reads to decide who may destroy a save. A real
        # discord.Member always has this attribute and a plain User never
        # does, which is exactly the question the cog asks.
        self.manage_messages = manage_messages


class FakeChannel:
    def __init__(self, cid=555, name="general", visible=True):
        self.id = cid
        self.name = name
        self.messages = {}
        self.sent = []
        self.visible = visible

    @property
    def mention(self):
        return f"<#{self.id}>"

    def permissions_for(self, user):
        return FakePermissions(self.visible)

    async def fetch_message(self, mid):
        if mid in self.messages:
            return self.messages[mid]
        raise discord.NotFound(types.SimpleNamespace(status=404, reason="nf"), "nope")


class FakeUser:
    def __init__(self, uid=42, name="Tester", manage_messages=False):
        self.id = uid
        self.display_name = name
        #: Members have these; `manage_messages=True` is a moderator.
        self.guild_permissions = FakePermissions(manage_messages=manage_messages)


class FakeBot:
    def __init__(self):
        self.added_views = []
        self.channels = {}
        self.guilds = []
        #: Whether the channel cache is worth reading. Red loads its cogs
        #: *before* the bot connects, so this really is False for part of a
        #: cog's life and the cog must not mistake an empty cache for a pile
        #: of deleted channels; see ``Retro._channel_is_gone``.
        self.ready = True
        #: What ``get_valid_prefixes`` answers. The same ``!`` FakeContext
        #: hands out as ``clean_prefix``, so a reply written from a button
        #: click and one written from a command agree. Red's own list can
        #: hold several, and with ``--mentionable`` the bot's mention comes
        #: first; a test that cares sets this.
        self.prefixes = ["!"]
        #: The cog on this bot, so invoke() can dispatch to it. Set by RetroEnv
        #: once the cog exists, which is after this.
        self.cog = None
        #: Every context get_context() built, and every one invoke() ran.
        self.contexts = []
        self.invoked = []

    async def is_owner(self, user):
        return user.id == 1

    async def get_valid_prefixes(self, guild=None):
        """Red's own helper: the prefixes that work, DMs if guild is None."""
        return list(self.prefixes)

    # -- Running a command on somebody's behalf.
    #
    # The game picker does not reimplement any of the start path: it copies the
    # message it is attached to, writes `<prefix>retro <name>` into it as the
    # person who clicked, and asks the bot to invoke that (see
    # RetroView.GamePickerView). These three are what that needs, and they
    # record what they were given so a test can assert on the *invocation* --
    # which is the picker's whole job -- as well as on the game that results.

    async def get_prefix(self, message=None):
        return list(self.prefixes)

    async def get_context(self, message):
        """A context for a message, the way Red builds one to invoke."""
        ctx = FakeContext(message.channel, author=getattr(message, "author", None))
        #: What the picker wrote into the message it copied.
        ctx.content = getattr(message, "content", "")
        self.contexts.append(ctx)
        return ctx

    async def invoke(self, ctx):
        """Dispatch a context built by :meth:`get_context`.

        Only ``<prefix>retro <name>`` is understood, because that is the only
        thing anything in this cog asks the bot to invoke. Anything else raises
        rather than being quietly ignored, so a picker that started sending a
        different command could not pass by doing nothing.
        """
        self.invoked.append(ctx)
        prefix = self.prefixes[0]
        expected = f"{prefix}retro "
        if not ctx.content.startswith(expected):
            raise AssertionError(f"the fake bot cannot invoke {ctx.content!r}")
        game = ctx.content[len(expected):]
        if self.cog is None:
            raise AssertionError("no cog is attached to this fake bot")
        command = type(self.cog).retro
        await command.callback(self.cog, ctx, game=game)

    def is_ready(self):
        return self.ready

    def get_guild(self, gid):
        return next((g for g in self.guilds if getattr(g, "id", None) == gid), None)

    def get_channel(self, cid):
        return self.channels.get(cid)

    async def get_embed_colour(self, location):
        return discord.Colour.blurple()

    get_embed_color = get_embed_colour

    async def wait_until_red_ready(self):
        return None

    def add_view(self, view, message_id=None):
        if not view.is_persistent():
            raise ValueError("View is not persistent.")
        if view.is_finished():
            raise ValueError("View is already finished.")
        self.added_views.append((view, message_id))


def playable(viewmod, view):
    """Every child except the permanently-inert layout spacers."""
    return [c for c in view.children if not isinstance(c, viewmod._SpacerButton)]


#: The controls that may legitimately be greyed out at any moment, which is
#: now **none of them**. Both entries this used to have are gone, and for the
#: same reason each time: a control that is present, dead and unexplained
#: reads as broken.
#:
#: * the **x3** button, on a clip too short to fit two taps. Answered by not
#:   drawing the button at all (see MIN_REPEAT_TAPS in retro/timing.py),
#:   with a one-line notice when it goes;
#: * **Undo**, whenever the history was empty -- which is every session's
#:   state after a bot restart, since the history is memory only. It is
#:   always enabled now, and a click with nothing to undo is answered
#:   privately; a *disabled* button could not be clicked at all, so that
#:   explanation was unreachable. See _UndoButton.
#:
#: Left as an empty tuple rather than removed, because it is what
#: `pressable()` filters by and the next control that can have nothing to do
#: should have to argue with this comment first.
CONDITIONAL_CONTROLS = ()


def pressable(viewmod, view):
    """Every child that has to be clickable whatever the session is doing."""
    tails = tuple(f":{name}" for name in CONDITIONAL_CONTROLS)
    return [
        c
        for c in playable(viewmod, view)
        if not (getattr(c, "custom_id", "") or "").endswith(tails)
    ]


def file_bytes(upload):
    """What a ``discord.File`` would upload, without consuming it.

    The real HTTP layer reads the payload once and the fake never reads it
    at all, so the position is put back: a test may look at the same edit
    twice, and `ctx.uploaded()` reads the very same objects.
    """
    payload = getattr(upload, "fp", None)
    if payload is None:
        return None
    position = payload.tell()
    payload.seek(0)
    data = payload.read()
    payload.seek(position)
    return data


def clip_bytes(files):
    """The bytes of the first attachment a send or an edit carried, or None.

    A session holds no footage of its own, so the message is the only place
    the picture a player is looking at exists.
    """
    for upload in files or ():
        data = file_bytes(upload)
        if data:
            return data
    return None


def history_is_consistent(view):
    """The undo history's own invariants, in one place.

    ``history_bytes`` is a running total kept beside a deque, so it can only
    be wrong by drifting: this is the statement that it is exactly the sum of
    what is in the deque and that both bounds hold. It used to be spelled out
    in four different test files, which is three places for it to be spelled
    out differently.

    See SessionMixin._trim_history, UNDO_DEPTH and MAX_UNDO_BYTES.

    Read out of ``retro.session``, which is where the history and its two
    bounds live now, and **not** out of ``retro.RetroView``'s re-export of
    them: the re-export is a second binding of the same object, so a test that
    lowers the cap has to lower the one ``_trim_history`` itself reads. Those
    two bindings disagreeing is exactly how this assertion would come to be
    checking a number nothing enforced.
    """
    from retro.session import MAX_UNDO_BYTES, UNDO_DEPTH

    assert view.history_bytes == sum(len(blob) for blob in view.history)
    assert len(view.history) <= UNDO_DEPTH, len(view.history)
    # One entry is always kept, even over the byte cap on its own: an Undo
    # that cannot undo the press somebody just made is worse than the memory.
    assert len(view.history) <= 1 or view.history_bytes <= MAX_UNDO_BYTES
    return True


#: Attributes that legitimately hold bytes which are not a picture: the undo
#: history is compressed save states, bounded by MAX_UNDO_BYTES and measured
#: on its own terms by the tests that are about it.
NOT_FOOTAGE = ("history", "_history_bytes")


def _payload_size(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(value)
    if isinstance(value, (list, tuple, set, frozenset, collections.deque)):
        return sum(_payload_size(item) for item in value)
    if isinstance(value, dict):
        return sum(_payload_size(item) for item in value.values())
    return 0


def footage_bytes(owner):
    """How many bytes of picture an object is holding in its own attributes.

    Deliberately attribute-*agnostic*, because the thing being guarded
    against is a clip being kept under any name at all -- which only stays
    checked if the measurement does not name what it is looking for. See
    NOT_FOOTAGE for the one exception.
    """
    total = 0
    for name, value in vars(owner).items():
        if name in NOT_FOOTAGE:
            continue
        total += _payload_size(value)
    return total


#: The four ways a Discord message can notify somebody. ``replied_user`` is
#: in here too: an edit does not re-ping a reply, but an AllowedMentions that
#: left it on would not be "suppresses everything".
MENTION_KINDS = ("everyone", "users", "roles", "replied_user")


def mentions_suppressed(allowed):
    """Whether this ``allowed_mentions`` can notify anybody at all.

    False for a missing one, because Discord then falls back to the client's
    default -- which allows user mentions. The press line carries a display
    name, so "we did not say" is not good enough; see ``retro.text.NO_PINGS``.
    """
    if allowed is None:
        return False
    return all(not getattr(allowed, kind, True) for kind in MENTION_KINDS)


def snapshot(viewmod, kwargs, view):
    """What an edit would have put on the wire, in a comparable shape."""
    files = kwargs.get("attachments") or []
    return {
        "has_attachments": "attachments" in kwargs,
        "n_attachments": len(files),
        "filenames": [getattr(f, "filename", None) for f in files],
        # The alt text each attachment carries; see RetroView._clip_description.
        "descriptions": [getattr(f, "description", None) for f in files],
        # The clip itself, so a test can compare the picture the channel is
        # left looking at without the session having to keep a copy for it.
        "clip": clip_bytes(files),
        "all_disabled": all(getattr(c, "disabled", False) for c in pressable(viewmod, view)),
        "any_disabled": any(getattr(c, "disabled", False) for c in pressable(viewmod, view)),
        # What the message really carries, i.e. the payload discord.py would
        # send rather than the view's children. The two are deliberately not
        # the same thing: the repeat button stays a child at every clip
        # length so that clicks on a stale copy of it still route somewhere
        # that answers, and is left out of the payload when it has nothing to
        # do (see RetroView.to_components). A test asking "what does this
        # message look like" means the payload.
        "labels": [
            button.get("label") or button.get("custom_id")
            for row in view.to_components()
            for button in row["components"]
        ],
        "content": kwargs.get("content"),
        # The content names whoever clicked, so every edit that carries one
        # has to carry an allowed_mentions that can never notify anybody.
        # Kept as the object *and* as a plain bool, so a test can assert
        # either "this edit suppressed everything" or "this is the exact
        # AllowedMentions the view passes".
        "allowed_mentions": kwargs.get("allowed_mentions"),
        "pings_nobody": mentions_suppressed(kwargs.get("allowed_mentions")),
        "has_embed": "embed" in kwargs and kwargs["embed"] is not None,
        "spacers_disabled": all(
            c.disabled for c in view.children if isinstance(c, viewmod._SpacerButton)
        ),
    }


class FakeResponse:
    def __init__(self, interaction):
        self.interaction = interaction
        self.done = False

    def is_done(self):
        return self.done

    async def edit_message(self, **kwargs):
        if self.done:
            raise RuntimeError("InteractionResponded")
        self.done = True
        self.interaction.log.append(
            ("response.edit_message", self.interaction.snapshot(kwargs))
        )

    async def defer(self, **kwargs):
        if self.done:
            raise RuntimeError("InteractionResponded")
        self.done = True
        self.interaction.log.append(("response.defer", {}))

    async def send_message(self, content=None, **kwargs):
        if self.done:
            raise RuntimeError("InteractionResponded")
        self.done = True
        self.interaction.log.append(
            (
                "response.send_message",
                {"content": content, "ephemeral": kwargs.get("ephemeral")},
            )
        )


class FakeFollowup:
    def __init__(self, interaction):
        self.interaction = interaction

    async def send(self, content=None, **kwargs):
        self.interaction.log.append(
            ("followup.send", {"content": content, "ephemeral": kwargs.get("ephemeral")})
        )


class FakeInteraction:
    def __init__(self, viewmod, view, user=None, message=None, guild=None):
        self.viewmod = viewmod
        self.view = view
        self.user = user or FakeUser()
        self.message = message
        # Not every view is a game's controls: GamePickerView is attached to a
        # help reply and works off the message it was clicked on, so it has no
        # channel of its own to name.
        self.channel_id = getattr(view, "channel_id", None)
        # discord.Interaction carries the guild it was raised in, which is
        # what a reply needs to look the bot's prefix up with; see
        # Retro._prefix_for.
        self.guild = guild or types.SimpleNamespace(id=getattr(view, "guild_id", None))
        self.log = []
        self.response = FakeResponse(self)
        self.followup = FakeFollowup(self)
        #: Set to make every edit_original_response raise a 400, the way
        #: Discord does when it refuses a component payload.
        self.fail_edits = False

    def snapshot(self, kwargs):
        return snapshot(self.viewmod, kwargs, self.view)

    async def edit_original_response(self, **kwargs):
        if self.fail_edits:
            raise discord.HTTPException(
                types.SimpleNamespace(status=400, reason="Bad Request"),
                {"code": 50035, "message": "Invalid Form Body"},
            )
        self.log.append(("edit_original_response", self.snapshot(kwargs)))
        # The edited view may not be the one the interaction was raised on: a
        # Resume click hands the message over to a freshly built RetroView.
        edited = kwargs.get("view") or self.view
        return (
            getattr(edited, "message", None)
            or getattr(self.view, "message", None)
            or self.message
            or FakeMessage(None)
        )

    def kinds(self):
        return [kind for kind, _ in self.log]

    def clip(self):
        """The clip the newest edit through this interaction carried."""
        for _, data in reversed(self.log):
            if data.get("clip"):
                return data["clip"]
        return None


class FakeContext:
    def __init__(
        self,
        channel,
        author=None,
        attachments=(),
        guild_id=777,
        filesize_limit=8 * 1024 * 1024,
    ):
        self.channel = channel
        self.author = author or FakeUser()
        # filesize_limit is what the cog asks the guild for before attaching a
        # save; Discord's floor for an unboosted server is 8 MiB.
        self.guild = types.SimpleNamespace(id=guild_id, filesize_limit=filesize_limit)
        self.clean_prefix = "!"
        self.sent = []
        #: Every discord.File this context has been asked to upload.
        self.uploads = []
        self.message = types.SimpleNamespace(
            attachments=list(attachments), to_reference=lambda **kw: None
        )

    async def send(self, content=None, **kwargs):
        message = FakeMessage(self.channel, content=content, **kwargs)
        self.sent.append(content if content is not None else kwargs)
        self.uploads.extend(kwargs.get("files") or ())
        if kwargs.get("file") is not None:
            self.uploads.append(kwargs["file"])
        self.channel.messages[message.id] = message
        return message

    def uploaded(self):
        """``{filename: bytes}`` for everything this context has uploaded."""
        out = {}
        for upload in self.uploads:
            payload = upload.fp
            position = payload.tell()
            payload.seek(0)
            out[upload.filename] = payload.read()
            payload.seek(position)
        return out

    async def embed_colour(self):
        return discord.Colour.blurple()

    def typing(self):
        class _Typing:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *exc):
                return False

        return _Typing()

    def said(self):
        """Everything this context has been told to send, as one string."""
        return " ".join(str(x) for x in self.sent)


class FakeAttachment:
    def __init__(self, data, filename="attached.gb"):
        self.size = len(data) if isinstance(data, (bytes, bytearray)) else data
        self.filename = filename
        self._data = data if isinstance(data, (bytes, bytearray)) else b"x" * data

    async def read(self):
        return bytes(self._data)


class FakeConfirm:
    """Stands in for Red's ConfirmView, which needs a real Discord message.

    Red's own view waits for somebody to press Yes or No; there is nobody
    here, so the answer is whatever a test has set on the class. The question
    itself goes out through ``ctx.send`` as usual, so tests read it from
    ``ctx.said()`` exactly as they read any other reply.
    """

    #: What the next confirmation is answered with.
    answer = True
    #: How many times the cog has asked, so a test can prove it did.
    asked = 0

    def __init__(self, author=None, *, timeout=180.0, disable_buttons=False):
        FakeConfirm.asked += 1
        self.author = author
        self.timeout = timeout
        self.disable_buttons = disable_buttons
        self.message = None
        self.result = FakeConfirm.answer

    @classmethod
    def reset(cls, answer=True):
        cls.answer = answer
        cls.asked = 0

    async def wait(self):
        return True


class FakeMenu:
    """Stands in for Red's SimpleMenu, which needs a real Discord channel."""

    last_pages = []

    def __init__(self, pages, timeout=None, **kwargs):
        self.pages = list(pages)
        FakeMenu.last_pages = self.pages

    async def start(self, ctx, **kwargs):
        for page in self.pages:
            await ctx.send(page)


def zip_of(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return buf.getvalue()


# -- The environment a cog test runs in ---------------------------------------

#: Every module a name `RetroEnv.patch` installs may be *looked up* in: the
#: cog module itself, every mixin it inherits (see retro/abc.py), and
#: retro/session.py. `RetroEnv.patch` replaces the name on all of the ones
#: that bind it, because each of them resolves its globals in its own
#: namespace.
#:
#: retro.session is the odd one out and is in deliberately. It is not part of
#: the cog class at all -- it is the view's emulator-driving half (see
#: retro/session.py) -- but it binds `RetroEmulator`, and it is the module
#: that actually drives one. Patching a name on it can only ever be
#: redundant; *not* patching a module that binds one is the silent failure
#: this tuple exists to prevent, and it has already happened twice here.
#:
#: Deliberately not retro.emulator, retro.clips, retro.RetroView, retro.net,
#: retro.systems or retro.archives: those are collaborators rather than parts
#: of the cog class, tests patch them by name where they mean to (`netmod`,
#: `viewmod`), and standing a fake in for `retro.emulator.RetroEmulator`
#: would replace the real class for everybody -- including the tests that
#: deliberately put it back.
COG_MODULES = (
    "retro.Retro",
    "retro.storage",
    "retro.cores",
    "retro.bios",
    "retro.saves",
    "retro.migration",
    "retro.session",
)


class RetroEnv:
    """A Retro wired to the fakes above, with the helpers tests need."""

    def __init__(self, tmp_path, monkeypatch):
        import retro  # noqa: F401  (imports the package, and therefore Red)

        self.cogmod = sys.modules["retro.Retro"]
        self.viewmod = sys.modules["retro.RetroView"]
        self.sysmod = sys.modules["retro.systems"]
        self.netmod = sys.modules["retro.net"]
        # The modules the cog class is assembled from, so a test can reach a
        # helper where it now lives. Patching is done through self.patch()
        # rather than against one of these by hand; see COG_MODULES.
        self.storagemod = sys.modules["retro.storage"]
        self.coresmod = sys.modules["retro.cores"]
        self.biosmod = sys.modules["retro.bios"]
        self.savesmod = sys.modules["retro.saves"]
        self.migrationmod = sys.modules["retro.migration"]
        # The emulator module itself, for the clip arithmetic and its bounds.
        # FakeEmulator stands in for the *class*, not for the constants and
        # the plain functions around it, which are the real ones under test.
        self.emumod = sys.modules["retro.emulator"]
        self.clipsmod = sys.modules["retro.clips"]
        # The five modules RetroView.py was split into: when a button goes
        # down, what the message says, what a channel has saved, who may end
        # somebody else's game, and the worker-thread half that drives the
        # emulator. A test reaches a helper where it lives now; RetroView
        # re-exports every one of them, so `viewmod.<name>` still works too
        # and test_view.py's MOVED table holds it to that.
        #
        # `sessionmod` is the one where the difference can bite rather than
        # merely read better: a re-export is a second binding of the same
        # object, so a test that *patches* UNDO_DEPTH or MAX_UNDO_BYTES has to
        # patch the binding `SessionMixin._trim_history` reads -- this one.
        # Patching `viewmod` instead changes a name nothing looks up and the
        # test passes while bounding nothing.
        self.timingmod = sys.modules["retro.timing"]
        self.textmod = sys.modules["retro.text"]
        self.restoremod = sys.modules["retro.restore"]
        self.permissionsmod = sys.modules["retro.permissions"]
        self.sessionmod = sys.modules["retro.session"]
        #: name -> the modules self.patch() replaced it on, so a test can
        #: assert that a fake is installed everywhere it has to be.
        self.patched = {}
        #: name -> what it was replaced with, for the same reason.
        self.fakes = {}
        self._monkeypatch = monkeypatch
        # Laid out the way Red lays it out: one folder per cog *class name*
        # under a shared root. That is what makes the RetroCog -> Retro data
        # move a real move in these tests rather than a no-op.
        self.cogs_root = Path(tmp_path) / "cogs"
        self.data = self.cogs_root / "Retro"
        self.data.mkdir(parents=True, exist_ok=True)
        self.legacy_data = self.cogs_root / self.cogmod.LEGACY_COG_NAME
        # Stand-in core files somewhere the cog does not manage, so the
        # recorded-path branch of core lookup is exercised too. The cog only
        # ever checks that the path exists and what the filename says it is.
        self.cores_dir = Path(tmp_path) / "cores"
        self.cores_dir.mkdir(parents=True, exist_ok=True)
        for core in self.sysmod.CORES:
            (self.cores_dir / f"{core}_libretro.so").write_bytes(b"\x7fELF fake core")
        (self.cores_dir / "nestopia_libretro.so").write_bytes(b"\x7fELF not ours")

        FakeEmulator.reset_all()
        FakeConfirm.reset()
        self.configs = FakeConfigFactory()
        #: Every cog_data_path() call the cog made, so a test can prove the
        #: fake was reached rather than merely installed.
        self.data_path_calls = []
        # Pacing, recorded rather than spent. A clip is not replaced until it
        # has had its whole playing time on screen (see the note above
        # MAX_PACE_SECONDS in retro/timing.py), which at the default clip
        # length is a real second per press -- far too much to pay in a suite
        # that makes hundreds of them, and a whole clip per press at any
        # setting above it now that the 1.25s cap is gone. So the one place
        # pacing spends time is swapped for a recorder: the gate itself still
        # runs, every delay it asks for is kept here and in
        # ``view.last_pace_seconds``, and nothing waits. The tests that are
        # about the waiting put the real thing back with real_pacing().
        self._real_pace_wait = self.viewmod.pace_wait
        #: Every pacing delay any view in this test asked for, in seconds.
        self.pace_waits = []
        self.pace_wait(self._record_pace_wait)

        self.patch("cog_data_path", self._cog_data_path)
        self.patch("Config", types.SimpleNamespace(get_conf=self.configs.get_conf))
        self.patch("RetroEmulator", FakeEmulator)
        self.patch("SimpleMenu", FakeMenu)
        self.patch("ConfirmView", FakeConfirm)

        self.cog, self.bot = self.make_cog()

    # -- patching
    def patch(self, name, value, monkeypatch=None):
        """
        Install ``value`` as ``name`` on **every** cog module that binds it.

        The cog is one class assembled from several modules, and a module
        looks a global up in its own namespace. So a fake installed on
        ``retro.Retro`` alone stops intercepting the moment the code that
        uses the name lives in a mixin -- and a fixture that keeps passing
        while testing nothing is the exact bug this repository has already
        shipped twice. Patching everywhere the name is bound is what makes
        that impossible to get wrong by moving code.

        Raises if nothing binds the name at all, since patching it would
        then intercept nothing and say nothing about it.
        """
        monkeypatch = monkeypatch or self._monkeypatch
        where = []
        for module_name in COG_MODULES:
            module = sys.modules[module_name]
            if name in vars(module):
                monkeypatch.setattr(module, name, value)
                where.append(module_name)
        if not where:
            raise AssertionError(
                f"no module in {COG_MODULES} binds {name!r}, so patching it "
                "would intercept nothing. Has it moved or been removed?"
            )
        self.patched[name] = tuple(where)
        self.fakes[name] = value
        return tuple(where)

    # -- pacing
    def pace_wait(self, wait, monkeypatch=None):
        """Install ``wait`` as the coroutine the pacing gate waits with.

        ``retro.RetroView`` is not one of COG_MODULES (it is the view, not
        the cog), so this is patched here rather than through self.patch();
        RetroView.pace() looks the name up in its own module on every wait,
        so replacing it takes effect for views that already exist.
        """
        monkeypatch = monkeypatch or self._monkeypatch
        monkeypatch.setattr(self.viewmod, "pace_wait", wait)
        return wait

    async def _record_pace_wait(self, release, delay):
        """Note that a wait was asked for, and do not wait."""
        self.pace_waits.append(delay)

    def real_pacing(self, monkeypatch=None):
        """Put the wait that really sleeps back, for a test about waiting."""
        return self.pace_wait(self._real_pace_wait, monkeypatch)

    def _cog_data_path(self, cog_instance=None, raw_name=None):
        """Red's cog_data_path: <root>/<class name>, created on the way out."""
        name = raw_name or (
            type(cog_instance).__name__ if cog_instance is not None else "Retro"
        )
        self.data_path_calls.append(name)
        path = self.cogs_root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    # -- building blocks
    def make_cog(self, fresh_config=False):
        """Another cog on the same fakes, for restart and migration tests.

        By default it shares the stored settings, which is what a reload or a
        bot restart looks like. ``fresh_config=True`` throws the new
        namespace's store away first, which is what a *pre-rename* install
        looks like from the new cog's point of view.
        """
        if fresh_config:
            self.configs.forget("Retro")
        bot = FakeBot()
        cog = self.cogmod.Retro(bot)
        # So FakeBot.invoke() can dispatch, the way Red's bot reaches its cogs.
        bot.cog = cog
        return cog, bot

    def legacy_store(self):
        """The Config store the cog had when its class was called RetroCog."""
        return self.configs.store(self.cogmod.LEGACY_COG_NAME)

    def core_path(self, core):
        return str(self.cores_dir / f"{core}_libretro.so")

    async def install_cores(self, *cores):
        """Record these cores (or all of them) as installed."""
        names = cores or tuple(self.sysmod.CORES)
        await self.cog.config.cores.set({name: self.core_path(name) for name in names})

    def channel(self, cid=8000, name="general", bot=None):
        channel = FakeChannel(cid, name=name)
        (bot or self.bot).channels[channel.id] = channel
        return channel

    def context(self, channel, **kwargs):
        return FakeContext(channel, **kwargs)

    def interaction(self, view, **kwargs):
        return FakeInteraction(self.viewmod, view, **kwargs)

    def shown_clip(self, view):
        """The clip on this session's own message, as a player would see it.

        The newest attachment a *message* edit carried, falling back to the
        file the message was sent with. A button press edits the interaction
        rather than the message, so for one of those the answer is
        ``interaction.clip()``; this is for the paths that edit the message
        directly (`[p]retroreset` through ``RetroView.show_clip``) and for
        the first clip of a game.
        """
        message = getattr(view, "message", None)
        if message is None:
            return None
        for edit in reversed(list(getattr(message, "edits", None) or ())):
            data = clip_bytes(edit.get("attachments"))
            if data:
                return data
        return clip_bytes([(getattr(message, "kwargs", None) or {}).get("file")])

    # -- the one line the message carries
    #
    # Spelled out here rather than read back off the view, so the tests state
    # the format instead of agreeing with whatever the view does. The literal
    # form is pinned once, against a known game, in test_view.py.

    @staticmethod
    def header(view):
        """``**ucity**``, and nothing else.

        The console used to be in here, and so did a `· asleep` marker while
        the session had no core; neither is any more. See HEADER, and
        RetroView.header for why the sleep marker went.
        """
        return f"**{view.game_name}**"

    def line(self, view, text=None, suffixes=()):
        """The whole content: header, what happened, then any suffixes.

        ``**ucity** · Tester pressed A. *Queued: ⬅️*`` -- one middle dot
        throughout, rather than a dot inside the header and an em dash in
        front of the sentence.
        """
        parts = [self.header(view)]
        if text:
            parts.append(text)
        whole = " \N{MIDDLE DOT} ".join(parts)
        for suffix in suffixes:
            whole = f"{whole} {suffix}"
        return whole

    def queued(self, *runs):
        """The ``*Queued: ...*`` suffix for these runs of waiting presses.

        Each argument is one run, either ``(who, *buttons)`` or a bare
        button string for a run by somebody with no usable name. Consecutive
        presses by one person are a run -- ``retro.queued(("Rob", up, up))``
        is ``*Queued: Rob ⬆️⬆️*`` -- because one person may now hold every
        slot and four separate entries would read as four unrelated things.
        See QUEUE_ENTRY.
        """
        parts = []
        for run in runs:
            if isinstance(run, str):
                who, buttons = "", [run]
            else:
                who, buttons = run[0], list(run[1:])
            joiner = " " if any(" " in b or b.isalpha() for b in buttons) else ""
            drawn = joiner.join(buttons)
            parts.append(f"{who} {drawn}" if who else drawn)
        return self.viewmod.QUEUE_NOTE.format(queued=", ".join(parts))

    def button(self, view, custom_id):
        """The child with this custom_id, or None if the view has no such one.

        None rather than StopIteration because a control is now allowed to be
        *absent*: the x3 button is not drawn on a clip too short for two taps
        (see MIN_REPEAT_TAPS), and "is it there?" is a question several tests
        ask directly.
        """
        return next((c for c in view.children if c.custom_id == custom_id), None)

    def control(self, view, name):
        return self.button(view, f"{self.viewmod.CUSTOM_ID_PREFIX}:{name}")

    def drawn(self, view, name):
        """One control as it goes on the wire, or None when it is not drawn.

        ``control()`` finds the button *object*, which is a different
        question: the repeat button stays a child of the view at every clip
        length so that a click on a stale copy of it still routes somewhere
        that answers, and is left out of the payload when it has nothing to
        do (see RetroView.to_components). "Is it on the message" is this.
        """
        custom_id = f"{self.viewmod.CUSTOM_ID_PREFIX}:{name}"
        for row in view.to_components():
            for button in row["components"]:
                if button.get("custom_id") == custom_id:
                    return button
        return None

    def drawn_row(self, view, index=-1):
        """The labels of one row of the payload, in the order Discord draws
        them."""
        return [
            button.get("label") or button["custom_id"]
            for button in view.to_components()[index]["components"]
        ]

    def message_edit(self, view, index=-1):
        """An edit of the session's own message, in interaction-snapshot shape.

        A button press edits the *interaction* and is read through
        ``interaction.log``; a command that moves the game on -- which is
        `[p]retroreset` -- edits the message directly, and this is how those
        edits are compared against the same keys.
        """
        return snapshot(self.viewmod, view.message.edits[index], view)

    def playable(self, view):
        return playable(self.viewmod, view)

    def pressable(self, view):
        return pressable(self.viewmod, view)

    def forgive_cooldowns(self):
        """
        Clear the manual rate-limit buckets.

        The cooldowns exist to blunt abuse, but most tests start several
        games in a burst to set up a scenario, which would trip them. Tests
        that are *about* rate limiting call the commands without this.
        """
        for name in ("start_buckets", "save_buckets", "bios_buckets"):
            cache = getattr(getattr(self.cog, name, None), "_cache", None)
            if cache is not None:
                cache.clear()

    def serve(self, name, data):
        """Replace the cog's downloader with one that always serves this."""

        async def _fetch(ctx, url):
            return name, data

        self.cog._fetch_rom = _fetch
        return _fetch

    async def start_game(
        self, ctx, name="ucity", data=ROM_BYTES, source="attachment", filename=None, cog=None
    ):
        """Start a session the way `[p]retro` does, and return its view."""
        cog = cog or self.cog
        self.forgive_cooldowns()
        filename = filename or f"{name}.gbc"
        system = self.sysmod.system_for_extension(Path(filename).suffix)
        slug = cog._slug(name)
        await cog._start_session(ctx, name, slug, filename, data, source, system)
        view = cog.sessions.get(ctx.channel.id)
        if view is not None and view.message is None and ctx.channel.messages:
            view.message = list(ctx.channel.messages.values())[-1]
            view.message_id = view.message.id
        return view

    async def posted_game(self, cid=8000, name="ucity", **kwargs):
        """A started session plus the channel and context it lives in."""
        channel = self.channel(cid)
        ctx = self.context(channel)
        view = await self.start_game(ctx, name, **kwargs)
        return view, ctx, channel
