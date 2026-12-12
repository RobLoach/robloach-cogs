"""Getting things into the cog: cores, ROMs, zips, BIOS files and settings.

Everything here is about what a stranger can hand the bot -- a URL, an
attachment, a zip, a 4 GiB "ROM" -- and what the bot says back when it is
not usable.
"""

import asyncio
import contextlib
import io
import os
import platform
import time
import types
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("discord", reason="the cog tests need discord.py")

import aiohttp  # noqa: E402
import discord  # noqa: E402

from .fakes import (  # noqa: E402
    NES_BYTES,
    ROM_BYTES,
    FakeAttachment,
    FakeEmulator,
    FakeUser,
    zip_of,
)


def http_error(status=400, code=50035, message="Invalid Form Body"):
    return discord.HTTPException(
        types.SimpleNamespace(status=status, reason="Bad Request"),
        {"code": code, "message": message},
    )


# -- retroset download --------------------------------------------------------


@pytest.fixture
def buildbot(retro, monkeypatch):
    """A stand-in libretro buildbot that serves every core but snes9x."""
    served = []

    class FakeResponse:
        def __init__(self, core):
            self.core = core
            self.status = 404 if core == "snes9x" else 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def read(self):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as archive:
                archive.writestr(
                    f"{self.core}_libretro.so", b"\x7fELF" + self.core.encode() * 64
                )
            return buf.getvalue()

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url):
            core = url.rsplit("/", 1)[-1].replace("_libretro.so.zip", "")
            served.append(core)
            return FakeResponse(core)

    retro.patch(
        "aiohttp",
        types.SimpleNamespace(
            ClientSession=lambda **kw: FakeSession(),
            ClientTimeout=lambda **kw: None,
            ClientError=Exception,
        ),
        monkeypatch,
    )

    # Core downloads go through the SSRF guard, so that is what has to be
    # stood in for here. The guard itself is tested in test_net.py; these
    # tests are about which cores get fetched and what is reported.
    @contextlib.asynccontextmanager
    async def fake_guarded_get(url, **kwargs):
        core = url.rsplit("/", 1)[-1].replace("_libretro.so.zip", "")
        served.append(core)
        yield FakeResponse(core)

    monkeypatch.setattr(retro.netmod, "guarded_get", fake_guarded_get)
    return served


async def test_an_unknown_core_name_is_refused(retro, buildbot):
    ctx = retro.context(retro.channel(8500))
    await retro.cogmod.Retro.retroset_download.callback(retro.cog, ctx, "nestopia")
    assert "not a core this cog knows" in str(ctx.sent[-1])


async def test_downloading_everything_reports_what_installed_and_what_failed(retro, buildbot):
    ctx = retro.context(retro.channel(8501))
    await retro.cog.config.cores.set({})
    await retro.cogmod.Retro.retroset_download.callback(retro.cog, ctx, None)

    cores = await retro.cog.config.cores()
    assert set(buildbot) == set(retro.sysmod.CORES)
    assert set(cores) == set(retro.sysmod.CORES) - {"snes9x"}
    report = " ".join(str(s) for s in ctx.sent[-3:])
    # Everything but snes9x, which the fake buildbot 404s. Derived rather
    # than written out, so adding or dropping a console does not need this
    # number edited.
    assert f"Installed {len(retro.sysmod.CORES) - 1} core(s)" in report
    assert "KiB in total" in report
    assert "snes9x" in report and "404" in report
    assert all(Path(p).is_file() for p in cores.values())


@pytest.fixture
def serve_core_zip(retro, monkeypatch):
    """Answer the buildbot with whatever bytes a test hands over."""

    def serve(payload):
        class FakeResponse:
            status = 200

            async def read(self):
                return payload

        @contextlib.asynccontextmanager
        async def fake_guarded_get(url, **kwargs):
            yield FakeResponse()

        monkeypatch.setattr(retro.netmod, "guarded_get", fake_guarded_get)

    return serve


async def test_a_core_over_the_size_cap_is_refused_and_nothing_is_written(
    retro, serve_core_zip, monkeypatch
):
    """The buildbot is trusted. An unbounded decompression still is not.

    This used to be a hand-rolled ``zipfile.ZipFile(io.BytesIO(payload))`` with
    no cap on it at all, which meant a mirror, a caching proxy or a compromised
    host answering with a zip bomb got to decompress as much as it liked
    straight into the bot's memory. It goes through retro/archives.py now, like
    every other zip the cog opens, so the uncompressed size is checked against
    the archive's own metadata *and* against the bytes actually produced -- and
    a refusal costs this one core rather than the process.
    """
    retro.patch("MAX_CORE_SIZE", 512, monkeypatch)
    serve_core_zip(zip_of([("gambatte_libretro.so", b"\0" * 4096)]))

    ok, size, message = await retro.cog._download_core("gambatte")
    assert not ok and size == 0
    assert "buildbot archive could not be used" in message, message
    assert "limit" in message, message
    assert not (retro.cog._cores_dir() / "gambatte_libretro.so").exists()
    assert await retro.cog.config.cores() == {}


@pytest.mark.parametrize(
    "payload, expected",
    [
        (b"not a zip at all", "not a readable zip archive"),
        # Readable, but the core is not in it -- the buildbot publishing a
        # renamed or empty build. archives.py lists what was in there instead,
        # which the hand-rolled version could not.
        (b"PK\x03\x04" + b"junk", "could not be used"),
        (zip_of([("readme.txt", b"no core here")]), "no core this bot can use"),
    ],
)
async def test_a_buildbot_zip_with_no_core_in_it_says_so(
    retro, serve_core_zip, payload, expected
):
    serve_core_zip(payload)
    ok, size, message = await retro.cog._download_core("gambatte")
    assert not ok and size == 0
    assert expected in message, message


async def test_re_running_the_download_only_retries_what_is_missing(retro, buildbot):
    ctx = retro.context(retro.channel(8502))
    await retro.cog.config.cores.set({})
    download = retro.cogmod.Retro.retroset_download.callback
    await download(retro.cog, ctx, None)

    buildbot.clear()
    await download(retro.cog, ctx, None)
    assert buildbot == ["snes9x"]
    assert "Already installed" in " ".join(str(s) for s in ctx.sent[-3:])


async def test_naming_one_core_re_downloads_it_even_when_present(retro, buildbot):
    ctx = retro.context(retro.channel(8503))
    await retro.cog.config.cores.set({})
    download = retro.cogmod.Retro.retroset_download.callback
    await download(retro.cog, ctx, None)

    buildbot.clear()
    await download(retro.cog, ctx, "gambatte")
    assert buildbot == ["gambatte"]
    buildbot.clear()
    await download(retro.cog, ctx, "gambatte_libretro.so")
    assert buildbot == ["gambatte"], "a core filename is accepted too"


async def test_a_complete_install_downloads_nothing_and_says_so(retro, buildbot):
    ctx = retro.context(retro.channel(8504))
    await retro.cog.config.cores.set({})
    download = retro.cogmod.Retro.retroset_download.callback
    await download(retro.cog, ctx, None)
    async with retro.cog.config.cores() as cores:
        cores["snes9x"] = str(retro.cog._cores_dir() / "snes9x_libretro.so")
    (retro.cog._cores_dir() / "snes9x_libretro.so").write_bytes(b"\x7fELF")

    buildbot.clear()
    await download(retro.cog, ctx, None)
    assert "already installed" in str(ctx.sent[-1])
    assert buildbot == []


# -- Upgrading from the single-core setting -----------------------------------


@pytest.mark.parametrize(
    "old_path, expected",
    [
        ("/opt/cores/gambatte_libretro.so", {"gambatte": "/opt/cores/gambatte_libretro.so"}),
        # A filename we recognise wins over the gambatte default...
        ("/opt/cores/snes9x_libretro.so", {"snes9x": "/opt/cores/snes9x_libretro.so"}),
        # ...and one we do not falls back to it, because that is what the
        # single-core setting could only ever have been.
        ("/opt/weird-thing.so", {"gambatte": "/opt/weird-thing.so"}),
    ],
)
async def test_the_old_core_path_becomes_a_core_mapping(retro, old_path, expected):
    cog, _ = retro.make_cog()
    await cog.config.core_path.set(old_path)
    await cog._migrate_core_path()
    assert await cog.config.cores() == expected
    assert await cog.config.core_path() == ""


async def test_an_existing_mapping_is_never_clobbered(retro):
    cog, _ = retro.make_cog()
    await cog.config.cores.set({"mgba": "/x/mgba_libretro.so"})
    await cog.config.core_path.set("/opt/cores/gambatte_libretro.so")
    await cog._migrate_core_path()
    assert await cog.config.cores() == {"mgba": "/x/mgba_libretro.so"}


async def test_a_fresh_install_migrates_nothing(retro):
    cog, _ = retro.make_cog()
    await cog._migrate_core_path()
    assert await cog.config.cores() == {}


# -- Core detection / settings ------------------------------------------------


async def test_there_is_no_way_to_set_a_core_path_by_hand(retro):
    # Cores are detected, not configured. `[p]retroset core <path>` is gone.
    assert not hasattr(retro.cogmod.Retro, "retroset_core")
    source = (Path(retro.cogmod.__file__)).read_text()
    assert 'name="core"' not in source


async def test_a_core_in_the_managed_directory_is_found_without_any_config(retro):
    assert await retro.cog._installed_cores() == {}
    dropped = retro.cog._cores_dir() / "gambatte_libretro.so"
    dropped.write_bytes(b"\x7fELF dropped in by hand")

    installed = await retro.cog._installed_cores()
    assert installed == {"gambatte": dropped}
    assert await retro.cog._core_path("gambatte") == dropped
    assert await retro.cog.config.cores() == {}, "nothing was written to settings"


async def test_a_file_in_the_cores_directory_that_is_not_a_core_is_ignored(retro):
    (retro.cog._cores_dir() / "nestopia_libretro.so").write_bytes(b"\x7fELF")
    (retro.cog._cores_dir() / "notes.txt").write_text("hello")
    (retro.cog._cores_dir() / "subdir").mkdir()
    assert await retro.cog._installed_cores() == {}


async def test_a_recorded_path_outside_the_managed_directory_still_works(retro):
    # The old `cores` setting is still honoured, which is what an install made
    # before core detection existed relies on.
    await retro.install_cores("snes9x")
    installed = await retro.cog._installed_cores()
    assert installed["snes9x"] == Path(retro.core_path("snes9x"))


async def test_a_recorded_path_that_has_gone_falls_back_to_the_directory(retro):
    await retro.cog.config.cores.set({"gambatte": "/nowhere/gambatte_libretro.so"})
    assert await retro.cog._core_path("gambatte") is None
    assert await retro.cog._installed_cores() == {}

    real = retro.cog._cores_dir() / "gambatte_libretro.so"
    real.write_bytes(b"\x7fELF")
    assert await retro.cog._core_path("gambatte") == real
    assert (await retro.cog._installed_cores())["gambatte"] == real


async def test_a_game_starts_from_a_core_that_was_only_ever_detected(retro):
    (retro.cog._cores_dir() / "gambatte_libretro.so").write_bytes(b"\x7fELF")
    channel = retro.channel(8602)
    ctx = retro.context(channel)
    retro.serve("detected.gbc", ROM_BYTES)
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/detected.gbc"
    )
    view = retro.cog.sessions.get(channel.id)
    assert view is not None and view.live


async def test_an_unreadable_cores_directory_is_survivable(retro, monkeypatch):
    def boom(self):
        raise OSError("no")

    monkeypatch.setattr(Path, "iterdir", boom)
    assert retro.cog._scan_cores_dir() == {}
    assert await retro.cog._installed_cores() == {}


async def test_the_cores_scan_is_cached_until_the_directory_changes(retro, monkeypatch):
    # Every lookup stats the directory; only a *changed* directory is walked
    # again. The cache only trusts a directory that has been quiet for a
    # couple of seconds (see CORES_MTIME_SETTLE_SECONDS), so age the mtime
    # to get a listing that is allowed to be cached.
    cores_dir = retro.cog._cores_dir()
    dropped = cores_dir / "gambatte_libretro.so"
    dropped.write_bytes(b"\x7fELF")
    stale = time.time() - 60
    os.utime(cores_dir, (stale, stale))
    assert await retro.cog._installed_cores() == {"gambatte": dropped}

    listed = []
    real_iterdir = Path.iterdir

    def counting_iterdir(self):
        listed.append(self)
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", counting_iterdir)
    assert await retro.cog._installed_cores() == {"gambatte": dropped}
    assert listed == [], "the unchanged cores directory was walked again"

    # Dropping a core in moves the directory's mtime, and the very next
    # lookup notices and rescans: detected, not registered, still holds.
    other = cores_dir / "snes9x_libretro.so"
    other.write_bytes(b"\x7fELF")
    assert await retro.cog._installed_cores() == {"gambatte": dropped, "snes9x": other}
    assert listed, "the changed cores directory was served from the cache"


async def test_a_core_dropped_within_the_mtime_tick_is_found_on_the_next_lookup(retro):
    # Filesystems round directory mtimes (FAT to two whole seconds), so a
    # core dropped in right after a scan can leave the mtime looking
    # unchanged. The scan refuses to cache a listing of a directory that
    # changed moments ago, so the follow-up lookup walks it again and finds
    # the core. Simulate the coarse tick exactly: scan, drop a core in, and
    # put the mtime back to the value the scan saw.
    cores_dir = retro.cog._cores_dir()
    before = cores_dir.stat()
    assert await retro.cog._installed_cores() == {}

    dropped = cores_dir / "gambatte_libretro.so"
    dropped.write_bytes(b"\x7fELF")
    os.utime(cores_dir, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert await retro.cog._installed_cores() == {"gambatte": dropped}


async def test_a_download_is_seen_even_if_the_directory_mtime_never_moves(
    retro, buildbot
):
    # Belt and braces in _download_core: the cog's own write must never
    # gamble on mtime granularity, so it drops the scan cache by hand. Prime
    # a cache old enough to be trusted, download, then force the mtime back
    # to the cached value -- the new core has to be seen anyway.
    cores_dir = retro.cog._cores_dir()
    stale = time.time() - 60
    os.utime(cores_dir, (stale, stale))
    assert await retro.cog._installed_cores() == {}
    before = cores_dir.stat()

    ok, _, message = await retro.cog._download_core("gambatte")
    assert ok, message
    os.utime(cores_dir, ns=(before.st_atime_ns, before.st_mtime_ns))
    # The download also records itself in settings; clear that so only the
    # directory scan can be what finds the core.
    await retro.cog.config.cores.set({})
    installed = await retro.cog._installed_cores()
    assert installed == {"gambatte": cores_dir / "gambatte_libretro.so"}


async def test_the_settings_embed_describes_the_whole_install(retro):
    ctx = retro.context(retro.channel(8601))
    await retro.install_cores("gambatte")
    await retro.cogmod.Retro.retroset_settings.callback(retro.cog, ctx)

    embed = ctx.sent[-1]["embed"]
    names = [field.name for field in embed.fields]
    values = " ".join(field.value for field in embed.fields)
    assert any(name.startswith("Cores") for name in names)
    assert not any("Game Boy core" in name for name in names), "it is not one console any more"
    assert any("hold" in name.lower() for name in names)
    assert any("Clip" in name for name in names)
    assert any("System directory" in name for name in names)
    assert any("Automatic core" in name for name in names)
    assert "awake at once" in values, "the one-at-a-time rule is explained"
    # The clip length is a float; the default is 1.6 and reads as itself.
    assert "1.6 seconds of play per button press" in values, values
    assert "0.2-5, fractions allowed" in values, values
    assert "80ms per press" in values


async def test_the_settings_embed_says_what_a_short_clip_does_to_a_press(retro):
    await retro.cog.config.clip_seconds.set(0.2)
    # A 400ms hold, because the default 80ms one fits even at the clip
    # length floor: a 12 frame clip's input budget is frame 11 rather than the
    # frame 8 it was before capture_plan started photographing the end of each
    # span. 400ms is 24 frames, which still does not fit, and the ceiling is
    # still announced rather than left to be discovered.
    await retro.cog.config.hold_ms.set(400)
    ctx = retro.context(retro.channel(8602))
    await retro.cogmod.Retro.retroset_settings.callback(retro.cog, ctx)

    values = " ".join(field.value for field in ctx.sent[-1]["embed"].fields)
    assert "0.2 seconds of play" in values, values
    # The hold is a ceiling, and at a fifth of a second it is not honoured.
    assert "held for about 183ms rather than the 400ms" in values, values
    # And the repeat button is absent rather than greyed out at this length;
    # see MIN_REPEAT_TAPS in retro/RetroView.py.
    assert "repeat button is not shown at this length" in values, values
    assert "greyed out" not in values, values


# -- ROM size and content checks ----------------------------------------------


def test_the_rom_size_limit_and_its_label_agree(retro):
    assert retro.cogmod.MAX_ROM_SIZE == 32 * 1024 * 1024
    assert retro.cogmod.MAX_ROM_SIZE_LABEL == "32 MiB"


async def test_an_oversized_attachment_is_refused_with_the_real_limit(retro):
    channel = retro.channel(9008)
    oversized = FakeAttachment(retro.cogmod.MAX_ROM_SIZE + 1, filename="attached.gb")
    ctx = retro.context(channel, attachments=[oversized])
    assert await retro.cogmod.Retro._fetch_rom(retro.cog, ctx, None) is None
    assert "32 MiB" in ctx.sent[-1]


async def test_a_twelve_mib_snes_rom_is_accepted(retro):
    ctx = retro.context(
        retro.channel(9009), attachments=[FakeAttachment(12 * 1024 * 1024, "big.sfc")]
    )
    got = await retro.cogmod.Retro._fetch_rom(retro.cog, ctx, None)
    assert got is not None and got[0] == "big.sfc"


async def test_an_html_error_page_is_caught_before_the_emulator_sees_it(retro):
    await retro.install_cores("gambatte")
    ctx = retro.context(retro.channel(9010))
    retro.serve("page.gb", b"<!DOCTYPE html><html>nope</html>")
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game="https://example.com/page.gb")
    assert "web page" in ctx.sent[-1]
    assert "Game Boy" not in ctx.sent[-1], "the message is not console specific"


async def test_a_file_too_small_to_be_a_rom_is_caught(retro):
    await retro.install_cores("gambatte")
    ctx = retro.context(retro.channel(9011))
    retro.serve("tiny.gb", b"\0" * 64)
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game="https://example.com/tiny.gb")
    assert "too small" in ctx.sent[-1]


# -- Zipped ROMs --------------------------------------------------------------


async def test_a_zipped_rom_starts_a_game_named_after_the_rom(retro):
    await retro.install_cores()
    channel = retro.channel(9300)
    ctx = retro.context(channel)
    retro.serve("ucity.zip", zip_of([("ucity.gbc", ROM_BYTES)]))
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/ucity.zip"
    )

    view = retro.cog.sessions.get(channel.id)
    assert view is not None and view.live, ctx.said()
    assert view.game_name == "ucity", "named after the ROM, not the zip"
    assert view.rom_filename.endswith(".gbc"), "the cached ROM keeps the inner extension"
    assert view.system.key == "gb", "the console came from the ROM inside"
    assert retro.cog._rom_path(view.rom_filename).read_bytes() == ROM_BYTES


async def test_a_zip_is_spotted_by_its_magic_not_its_name(retro):
    await retro.install_cores()
    channel = retro.channel(9301)
    ctx = retro.context(channel)
    retro.serve("mystery.bin", zip_of([("inside.nes", NES_BYTES)]))
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/mystery.bin"
    )
    view = retro.cog.sessions.get(channel.id)
    assert view is not None and view.system.key == "nes", ctx.said()


async def test_several_roms_in_a_zip_pick_the_first_and_say_which(retro):
    await retro.install_cores()
    channel = retro.channel(9302)
    ctx = retro.context(channel)
    retro.serve(
        "pack.zip",
        zip_of([("zzz.gbc", ROM_BYTES), ("aaa.nes", NES_BYTES), ("readme.txt", b"hello" * 50)]),
    )
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/pack.zip"
    )
    view = retro.cog.sessions.get(channel.id)
    assert view is not None and view.game_name == "aaa"
    said = ctx.said()
    assert "aaa.nes" in said and "2 playable ROMs" in said


async def test_a_rom_in_a_nested_folder_is_found_and_flattened(retro):
    await retro.install_cores()
    channel = retro.channel(9303)
    ctx = retro.context(channel)
    retro.serve("deep.zip", zip_of([("release/v1/game.gbc", ROM_BYTES)]))
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/deep.zip"
    )
    view = retro.cog.sessions.get(channel.id)
    assert view is not None and view.live
    assert "/" not in view.rom_filename


async def test_a_zip_with_nothing_playable_is_refused_with_a_listing(retro):
    await retro.install_cores()
    channel = retro.channel(9304)
    ctx = retro.context(channel)
    retro.serve("docs.zip", zip_of([("readme.txt", b"x" * 99), ("art.png", b"y" * 99)]))
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/docs.zip"
    )
    said = ctx.said()
    assert "no ROM this bot can use" in said
    assert "readme.txt" in said and "art.png" in said
    assert "Game Boy" in said, "and the consoles that would have worked"
    assert retro.cog.sessions.get(channel.id) is None


async def test_a_zip_bomb_is_refused_on_its_metadata(retro):
    await retro.install_cores()
    channel = retro.channel(9305)
    ctx = retro.context(channel)
    retro.serve("bomb.zip", zip_of([("huge.gb", b"\0" * (retro.cogmod.MAX_ROM_SIZE + 1))]))
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/bomb.zip"
    )
    assert "limit" in ctx.said()
    assert retro.cog.sessions.get(channel.id) is None


async def test_a_corrupt_zip_is_refused_without_a_traceback(retro):
    await retro.install_cores()
    channel = retro.channel(9306)
    ctx = retro.context(channel)
    retro.serve("broken.zip", b"PK\x03\x04" + b"\x00" * 4000)
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/broken.zip"
    )
    assert "zip" in ctx.said().lower()
    assert retro.cog.sessions.get(channel.id) is None


async def test_a_password_protected_zip_is_refused(retro):
    await retro.install_cores()
    channel = retro.channel(9307)
    ctx = retro.context(channel)
    locked = bytearray(zip_of([("secret.gb", ROM_BYTES)]))
    locked[locked.find(b"PK\x03\x04") + 6] |= 0x01
    locked[locked.find(b"PK\x01\x02") + 8] |= 0x01
    retro.serve("locked.zip", bytes(locked))
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/locked.zip"
    )
    assert "password-protected" in ctx.said()


async def test_an_attached_zip_works_end_to_end(retro):
    await retro.install_cores()
    payload = zip_of([("attached.gbc", ROM_BYTES)])
    channel = retro.channel(9308)
    ctx = retro.context(channel, attachments=[FakeAttachment(payload, "game.zip")])
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game=None)
    view = retro.cog.sessions.get(channel.id)
    assert view is not None and view.live, ctx.said()
    assert view.game_name == "attached"


async def test_a_plain_unzipped_rom_is_unaffected(retro):
    await retro.install_cores()
    channel = retro.channel(9309)
    ctx = retro.context(channel)
    retro.serve("raw.gbc", ROM_BYTES)
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game="https://example.com/raw.gbc")
    assert retro.cog.sessions.get(channel.id) is not None


# -- BIOS / the system directory ----------------------------------------------


@pytest.fixture
def bios(retro):
    """The BIOS commands plus a channel to run them in."""
    channel = retro.channel(9400)
    return types.SimpleNamespace(
        add=retro.cogmod.Retro.retroset_bios_add.callback,
        listing=retro.cogmod.Retro.retroset_bios_list.callback,
        remove=retro.cogmod.Retro.retroset_bios_remove.callback,
        channel=channel,
        directory=retro.cog._system_dir(),
    )


async def test_the_system_directory_lives_in_the_cog_s_data_folder(retro, bios):
    assert bios.directory == retro.data / "system"
    assert bios.directory.is_dir()


async def test_an_empty_bios_list_says_where_to_put_them(retro, bios):
    ctx = retro.context(bios.channel)
    await bios.listing(retro.cog, ctx)
    assert str(bios.directory) in ctx.sent[-1]
    assert "without one" in ctx.sent[-1], "and that most cores need none"


async def test_adding_with_nothing_attached_explains_itself(retro, bios):
    ctx = retro.context(bios.channel)
    await bios.add(retro.cog, ctx, "thing_bios.bin", None)
    assert "Attach" in ctx.sent[-1]


@pytest.mark.parametrize(
    "filename",
    ["../../etc/passwd", "/etc/passwd", "..\\..\\evil.bin", ".hidden", "a" * 80, "weird;name.bin"],
)
async def test_a_dangerous_bios_filename_is_refused(retro, bios, filename):
    ctx = retro.context(bios.channel)
    await bios.add(retro.cog, ctx, filename, "https://example.com/x.bin")
    assert "not a usable filename" in ctx.sent[-1], (filename, ctx.sent[-1])
    assert not (retro.data / "passwd").exists()


async def test_a_url_on_its_own_needs_no_filename(retro, bios):
    async def fake_download(url, max_size, label, what="file"):
        return "console_bios.bin", b"\x77" * 64

    retro.cog._download_bytes = fake_download
    ctx = retro.context(bios.channel)
    # `[p]retroset bios add <url>`: the first argument is the URL, not a name.
    await bios.add(retro.cog, ctx, "https://example.com/console_bios.bin", None)
    assert (bios.directory / "console_bios.bin").read_bytes() == b"\x77" * 64


async def test_an_attachment_on_its_own_keeps_its_own_name(retro, bios):
    ctx = retro.context(
        bios.channel, attachments=[FakeAttachment(b"\x88" * 32, "kept_bios.bin")]
    )
    await bios.add(retro.cog, ctx, None, None)
    assert (bios.directory / "kept_bios.bin").read_bytes() == b"\x88" * 32


async def test_an_attached_bios_is_stored_byte_for_byte(retro, bios):
    payload = b"\x5a" * 2048
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(payload, "thing_bios.bin")])
    await bios.add(retro.cog, ctx, "thing_bios.bin", None)
    stored = bios.directory / "thing_bios.bin"
    assert stored.is_file(), ctx.sent[-1]
    assert stored.read_bytes() == payload
    assert "thing_bios.bin" in ctx.sent[-1] and "2,048" in ctx.sent[-1]


async def test_every_file_in_a_bios_zip_is_installed(retro, bios):
    # A firmware set: several files, one of them in a folder, plus the junk
    # a Mac puts in every archive it makes.
    zipped = zip_of(
        [
            ("readme.txt", b"hi" * 40),
            ("other_bios.bin", b"\x11" * 512),
            ("dc/dc_boot.bin", b"\x22" * 256),
            ("dc/dc_flash.bin", b"\x33" * 128),
            ("__MACOSX/._other_bios.bin", b"junk"),
            (".DS_Store", b"junk"),
        ]
    )
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(zipped, "pack.zip")])
    await bios.add(retro.cog, ctx, None, None)

    assert (bios.directory / "other_bios.bin").read_bytes() == b"\x11" * 512
    assert (bios.directory / "readme.txt").is_file()
    # Folders are kept: some cores look for their firmware in one.
    assert (bios.directory / "dc" / "dc_boot.bin").read_bytes() == b"\x22" * 256
    assert (bios.directory / "dc" / "dc_flash.bin").read_bytes() == b"\x33" * 128
    # Archive noise never lands.
    assert not (bios.directory / "__MACOSX").exists()
    assert not (bios.directory / ".DS_Store").exists()

    said = ctx.sent[-1]
    assert "**4**" in said, said
    assert f"{512 + 80 + 256 + 128:,} bytes" in said
    assert "dc/dc_boot.bin" in said


async def test_a_zip_of_many_files_reports_and_lists_a_sample(retro, bios):
    entries = [(f"f{index:03d}.bin", bytes([index % 256]) * 16) for index in range(40)]
    ctx = retro.context(
        bios.channel, attachments=[FakeAttachment(zip_of(entries), "many.zip")]
    )
    await bios.add(retro.cog, ctx, None, None)
    said = " ".join(str(part) for part in ctx.sent)
    assert "**40**" in said
    assert f"and {40 - retro.cogmod.MAX_LISTED_BIOS_FILES} more" in said
    assert len(list(bios.directory.glob("f*.bin"))) == 40


async def test_a_single_file_zip_still_takes_the_name_it_was_given(retro, bios):
    solo = zip_of([("whatever.rom", b"\x22" * 256)])
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(solo, "solo.zip")])
    await bios.add(retro.cog, ctx, "renamed_bios.bin", None)
    assert (bios.directory / "renamed_bios.bin").read_bytes() == b"\x22" * 256
    assert "stored as" in ctx.sent[-1]


async def test_a_name_given_for_a_multi_file_zip_is_ignored_out_loud(retro, bios):
    pack = zip_of([("a.rom", b"\x33" * 64), ("b.rom", b"\x44" * 64)])
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(pack, "many.zip")])
    await bios.add(retro.cog, ctx, "nope_bios.bin", None)
    assert "was ignored" in ctx.sent[-1]
    assert (bios.directory / "a.rom").is_file()
    assert (bios.directory / "b.rom").is_file()
    assert not (bios.directory / "nope_bios.bin").exists()


@pytest.mark.parametrize(
    "member",
    [
        "../escape.bin",
        "/etc/passwd",
        "..\\..\\evil.bin",
        "a/../../b.bin",
        "deep/er/and/deeper/still/too_deep.bin",
    ],
)
async def test_a_zip_member_that_would_escape_is_skipped(retro, bios, member, tmp_path):
    pack = zip_of([(member, b"\x99" * 32), ("good_bios.bin", b"\xaa" * 32)])
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(pack, "evil.zip")])
    await bios.add(retro.cog, ctx, None, None)

    assert (bios.directory / "good_bios.bin").read_bytes() == b"\xaa" * 32
    assert "skipped" in ctx.sent[-1]
    # Nothing landed outside the system directory, at any depth.
    inside = {p.name for p in bios.directory.rglob("*") if p.is_file()}
    assert inside == {"good_bios.bin"}, inside
    assert not (retro.data / "escape.bin").exists()
    assert not (retro.cogs_root / "evil.bin").exists()


async def test_a_symlink_in_a_bios_zip_is_never_written(retro, bios):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        info = zipfile.ZipInfo("link_bios.bin")
        info.create_system = 3  # Unix
        info.external_attr = (0o120777 << 16)  # S_IFLNK
        archive.writestr(info, "/etc/passwd")
        archive.writestr("real_bios.bin", b"\xbb" * 32)
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(buf.getvalue(), "l.zip")])
    await bios.add(retro.cog, ctx, None, None)

    assert (bios.directory / "real_bios.bin").read_bytes() == b"\xbb" * 32
    assert not (bios.directory / "link_bios.bin").exists()
    assert "skipped" in ctx.sent[-1]


async def test_a_zip_with_nothing_usable_says_so(retro, bios):
    pack = zip_of([("../nope.bin", b"x" * 16), (".hidden", b"y" * 16)])
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(pack, "bad.zip")])
    await bios.add(retro.cog, ctx, None, None)
    assert "no BIOS file this bot can use" in ctx.sent[-1], ctx.sent[-1]


async def test_a_bios_zip_that_unpacks_too_large_is_refused(retro, bios, monkeypatch):
    retro.patch("MAX_BIOS_TOTAL_SIZE", 1024, monkeypatch)
    pack = zip_of([(f"f{i}.bin", b"\x01" * 512) for i in range(4)])
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(pack, "big.zip")])
    await bios.add(retro.cog, ctx, None, None)
    assert "limit" in ctx.sent[-1]
    assert not list(bios.directory.glob("f*.bin"))


async def test_too_many_files_in_a_bios_zip_is_refused(retro, bios, monkeypatch):
    retro.patch("MAX_BIOS_FILES", 3, monkeypatch)
    pack = zip_of([(f"f{i}.bin", b"\x01" * 8) for i in range(6)])
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(pack, "lots.zip")])
    await bios.add(retro.cog, ctx, None, None)
    assert "more than the 3" in ctx.sent[-1]
    assert not list(bios.directory.glob("f*.bin"))


async def test_a_file_in_a_zip_over_the_per_file_limit_is_skipped(retro, bios, monkeypatch):
    retro.patch("MAX_BIOS_SIZE", 256, monkeypatch)
    pack = zip_of([("huge.bin", b"\x01" * 4096), ("small_bios.bin", b"\x02" * 64)])
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(pack, "mixed.zip")])
    await bios.add(retro.cog, ctx, None, None)
    assert (bios.directory / "small_bios.bin").is_file()
    assert not (bios.directory / "huge.bin").exists()
    assert "skipped" in ctx.sent[-1]


async def test_an_oversized_or_empty_bios_is_refused(retro, bios):
    big = FakeAttachment(b"x" * (retro.cogmod.MAX_BIOS_SIZE + 1), "big.bin")
    ctx = retro.context(bios.channel, attachments=[big])
    await bios.add(retro.cog, ctx, "big_bios.bin", None)
    assert "limit" in ctx.sent[-1]
    assert not (bios.directory / "big_bios.bin").exists()

    ctx2 = retro.context(bios.channel, attachments=[FakeAttachment(b"", "empty.bin")])
    await bios.add(retro.cog, ctx2, "empty_bios.bin", None)
    assert "empty" in ctx2.sent[-1]


async def test_a_bios_downloads_from_a_url_and_a_failure_is_reported(retro, bios):
    async def fake_download(url, max_size, label, what="file"):
        if "boom" in url:
            raise retro.cogmod.DownloadError("Downloading the BIOS file failed: nope")
        return "url_bios.bin", b"\x66" * 128

    retro.cog._download_bytes = fake_download
    ctx = retro.context(bios.channel)
    await bios.add(retro.cog, ctx, "url_bios.bin", "https://example.com/bios.bin")
    assert (bios.directory / "url_bios.bin").read_bytes() == b"\x66" * 128

    await bios.add(retro.cog, ctx, "fail_bios.bin", "https://example.com/boom.bin")
    assert "failed" in ctx.sent[-1], "reported, not raised"


async def test_bios_files_can_be_listed_and_removed(retro, bios):
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(b"\x5a" * 2048, "t.bin")])
    await bios.add(retro.cog, ctx, "thing_bios.bin", None)

    ctx2 = retro.context(bios.channel)
    await bios.listing(retro.cog, ctx2)
    assert "thing_bios.bin" in ctx2.sent[-1]
    assert "2,048 bytes" in ctx2.sent[-1]

    await bios.remove(retro.cog, ctx2, "thing_bios.bin")
    assert not (bios.directory / "thing_bios.bin").exists()
    await bios.remove(retro.cog, ctx2, "thing_bios.bin")
    assert "no `thing_bios.bin`" in ctx2.sent[-1]
    await bios.remove(retro.cog, ctx2, "../../../etc/passwd")
    assert "not a usable filename" in ctx2.sent[-1]


async def test_the_emulator_is_pointed_at_the_system_directory(retro, bios):
    await retro.install_cores("gambatte")
    view, _, _ = await retro.posted_game(9401, "biostest")
    assert view.emulator.system_dir == bios.directory

    await retro.cog.hibernate(view, None)
    await view._press(retro.interaction(view, message=view.message), "a")
    assert view.emulator.system_dir == bios.directory, "a resumed emulator gets it too"


async def test_the_settings_embed_lists_the_installed_bios_files(retro, bios):
    ctx = retro.context(bios.channel, attachments=[FakeAttachment(b"\x11" * 512, "o.bin")])
    await bios.add(retro.cog, ctx, "other_bios.bin", None)
    ctx2 = retro.context(bios.channel)
    await retro.cogmod.Retro.retroset_settings.callback(retro.cog, ctx2)
    values = " ".join(field.value for field in ctx2.sent[-1]["embed"].fields)
    assert str(bios.directory) in values
    assert "other_bios.bin" in values


# -- Automatic core downloads on load -----------------------------------------


@pytest.fixture
def auto(retro, monkeypatch):
    """A second cog whose core downloads are faked, and what it attempted."""
    cog, _ = retro.make_cog()
    attempted = []

    # _download_core makes its own guarded session now, so it takes just
    # the core name.
    async def fake_download(name):
        attempted.append(name)
        if name == "snes9x":
            return False, 0, "buildbot returned status 404"
        path = cog._cores_dir() / f"{name}_libretro.so"
        path.write_bytes(b"\x7fELF")
        async with cog.config.cores() as cores:
            cores[name] = str(path)
        return True, 4, "installed"

    class NullSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    retro.patch(
        "aiohttp",
        types.SimpleNamespace(
            ClientSession=lambda **kw: NullSession(),
            ClientTimeout=lambda **kw: None,
            ClientError=Exception,
        ),
        monkeypatch,
    )
    cog._download_core = fake_download
    return cog, attempted


async def test_auto_download_is_on_by_default(retro):
    cog, _ = retro.make_cog()
    assert await cog.config.auto_download_cores() is True


async def test_every_missing_core_is_fetched_once_and_a_failure_stops_nothing(retro, auto):
    cog, attempted = auto
    await cog._auto_download_loop()
    assert set(attempted) == set(retro.sysmod.CORES)
    assert set(await cog.config.cores()) == set(retro.sysmod.CORES) - {"snes9x"}
    assert await cog.config.auto_download_attempted_at() > 0


async def test_a_reload_inside_the_cooldown_downloads_nothing(retro, auto):
    cog, attempted = auto
    await cog._auto_download_loop()
    attempted.clear()
    await cog._auto_download_loop()
    assert attempted == []


async def test_past_the_cooldown_only_the_missing_core_is_retried(retro, auto):
    cog, attempted = auto
    await cog._auto_download_loop()
    attempted.clear()
    await cog.config.auto_download_attempted_at.set(
        time.time() - retro.cogmod.AUTO_DOWNLOAD_COOLDOWN_SECONDS - 1
    )
    await cog._auto_download_loop()
    assert attempted == ["snes9x"]


async def test_a_complete_install_never_opens_a_session(retro, auto):
    cog, attempted = auto
    await cog._auto_download_loop()
    attempted.clear()
    await cog.config.auto_download_attempted_at.set(0.0)
    async with cog.config.cores() as cores:
        cores["snes9x"] = str(cog._cores_dir() / "snes9x_libretro.so")
    (cog._cores_dir() / "snes9x_libretro.so").write_bytes(b"\x7fELF")

    await cog._auto_download_loop()
    assert attempted == []
    assert await cog.config.auto_download_attempted_at() == 0.0, "not even a timestamp"


async def test_switching_it_off_downloads_nothing(retro, auto):
    cog, attempted = auto
    await cog.config.auto_download_cores.set(False)
    await cog._auto_download_loop()
    assert attempted == []


async def test_a_download_that_explodes_never_escapes_the_task(retro):
    cog, _ = retro.make_cog()

    async def boom(session, name):
        raise RuntimeError("the network is on fire")

    cog._download_core = boom
    await cog._auto_download_loop()  # must not raise


async def test_a_broken_config_never_escapes_the_task(retro):
    cog, _ = retro.make_cog()

    class AngryConfig:
        def __getattr__(self, name):
            raise RuntimeError("config is down")

    cog.config = AngryConfig()
    await cog._auto_download_loop()  # must not raise


async def test_cog_load_survives_a_doomed_download_task(retro):
    cog, _ = retro.make_cog()

    async def doomed():
        raise RuntimeError("nope")

    cog._auto_download_loop = doomed
    await cog.cog_load()
    assert cog._download_task is not None
    await asyncio.sleep(0)
    await cog.cog_unload()
    assert cog._download_task is None


async def test_the_autodownload_toggle_reports_and_clears_the_cooldown(retro):
    ctx = retro.context(retro.channel(9500))
    toggle = retro.cogmod.Retro.retroset_autodownload.callback

    await toggle(retro.cog, ctx, None)
    assert "**on**" in ctx.sent[-1]
    await toggle(retro.cog, ctx, False)
    assert await retro.cog.config.auto_download_cores() is False
    await toggle(retro.cog, ctx, None)
    assert "**off**" in ctx.sent[-1]

    await retro.cog.config.auto_download_attempted_at.set(time.time())
    await toggle(retro.cog, ctx, True)
    assert await retro.cog.config.auto_download_cores() is True
    assert await retro.cog.config.auto_download_attempted_at() == 0.0


# -- Discord rejections never kill a command ----------------------------------


async def test_a_rejected_game_message_saves_the_game_and_leaves_no_session(retro):
    await retro.install_cores("gambatte")
    channel = retro.channel(9600)
    ctx = retro.context(channel)
    real_send = ctx.send

    async def rejecting_send(content=None, **kwargs):
        if "view" in kwargs:
            raise http_error()
        return await real_send(content, **kwargs)

    ctx.send = rejecting_send
    system = retro.sysmod.system_for_extension(".gbc")
    await retro.cog._start_session(
        ctx, "doomed", "doomed", "doomed.gbc", ROM_BYTES, "attachment", system
    )

    assert retro.cog.sessions.get(channel.id) is None
    assert not FakeEmulator.instances[-1].started
    assert retro.cog._state_path(channel.id, "doomed").is_file()
    said = ctx.said()
    # Discord's own numbers are logged, never shown: "50035 Invalid Form
    # Body" is an internal detail dressed up as an explanation. See
    # Retro._http_error_message.
    assert "bug in this cog" in said
    assert "50035" not in said and "HTTP" not in said


async def test_a_forbidden_send_names_the_permission_it_needs(retro):
    await retro.install_cores("gambatte")
    channel = retro.channel(9601)
    ctx = retro.context(channel)
    real_send = ctx.send

    async def forbidden_send(content=None, **kwargs):
        if "view" in kwargs:
            raise discord.Forbidden(
                types.SimpleNamespace(status=403, reason="Forbidden"),
                {"code": 50013, "message": "Missing Permissions"},
            )
        return await real_send(content, **kwargs)

    ctx.send = forbidden_send
    system = retro.sysmod.system_for_extension(".gbc")
    await retro.cog._start_session(
        ctx, "denied", "denied", "denied.gbc", ROM_BYTES, "attachment", system
    )
    assert "Attach Files" in ctx.said()
    assert retro.cog.sessions.get(channel.id) is None


async def test_safe_send_falls_back_to_plain_text_and_then_gives_up(retro):
    ctx = retro.context(retro.channel(9602))
    real_send = ctx.send
    plain = []

    async def picky_send(content=None, **kwargs):
        if kwargs:
            raise http_error()
        plain.append(content)
        return await real_send(content)

    ctx.send = picky_send
    got = await retro.cog._safe_send(ctx, "hello", embed=object())
    assert plain == ["hello"]
    assert got is not None

    async def always_fails(content=None, **kwargs):
        raise http_error()

    ctx.send = always_fails
    assert await retro.cog._safe_send(ctx, "x") is None


# -- When the click's token is dead ------------------------------------------
#
# A `defer()` that misses Discord's three second window answers 10062 Unknown
# interaction, and from then on every edit through that token answers 10015
# Unknown Webhook. Seen in production. Both were caught and logged, and the
# press was then simply lost: it had been emulated and saved, but the channel
# was still looking at the previous clip -- indistinguishable from the cog
# dropping the press. The message itself is reachable by another route, so
# RetroView._edit takes it.


async def test_an_edit_the_click_refuses_still_lands_on_the_message(retro):
    """The fallback: the clip goes on, and nobody has to be apologised to."""
    await retro.install_cores("gambatte")
    view, _, channel = await retro.posted_game(9603, "editfail")
    interaction = retro.interaction(view, message=view.message)
    interaction.fail_edits = True
    before = len(view.message.edits)

    await view._press(interaction, "a")

    # The message was edited directly instead...
    assert len(view.message.edits) == before + 1, view.message.edits
    # ...with the clip really on it, and not an already-read file (see
    # _edit_without_interaction: a discord.File is a stream and the failed
    # attempt consumed the first one).
    attachments = view.message.edits[-1]["attachments"]
    assert len(attachments) == 1
    assert attachments[0].fp.read(), "the fallback re-sent an emptied file"
    # ...so there is nothing to whisper about.
    assert "followup.send" not in interaction.kinds(), interaction.kinds()
    assert not any(getattr(c, "disabled", False) for c in retro.playable(view))
    assert retro.cog.sessions.get(channel.id) is view


async def test_a_rescued_edit_still_arms_the_pacing_and_the_still(retro):
    """It has to be the same edit in every way that matters, not just visually.

    A clip that reached somebody's screen by the second route is still the clip
    being paced against and still the picture the next clip's opening is
    compared against. Going down the fallback and skipping note_posted would
    reintroduce both stutters that pacing and the trim exist to fix.
    """
    await retro.install_cores("gambatte")
    view, _, _ = await retro.posted_game(9604, "pacedfallback")
    view.forget_pacing()
    interaction = retro.interaction(view, message=view.message)
    interaction.fail_edits = True

    await view._press(interaction, "a")

    assert view.posted_playback() > 0.0
    assert view._posted_playback > 0.0, "the pacing gate was never armed"
    # The remembered still cannot be asserted here: FakeEmulator hands over
    # finished bytes rather than pictures, so SessionMixin._encode leaves
    # `_encoded` as None by design and there is no hash to keep. What this can
    # show is that the rescued edit went through note_posted at all, which is
    # the one call both of those facts come from.
    assert view._posted_at is not None


async def test_both_edit_routes_failing_still_tells_the_presser(retro):
    """And when neither route works, the old behaviour is what is left."""
    await retro.install_cores("gambatte")
    view, _, channel = await retro.posted_game(9605, "bothfail")
    interaction = retro.interaction(view, message=view.message)
    interaction.fail_edits = True
    view.message.fail_edits = True

    await view._press(interaction, "a")

    assert "followup.send" in interaction.kinds()
    whispers = [
        str(data.get("content", ""))
        for kind, data in interaction.log
        if kind == "followup.send"
    ]
    assert any("the game itself is fine" in text.lower() for text in whispers)
    # ...and not an HTTP status, which is what it used to say. See
    # RetroView._show.
    assert not any("HTTP" in text for text in whispers), whispers
    assert not any(getattr(c, "disabled", False) for c in retro.playable(view))
    assert retro.cog.sessions.get(channel.id) is view


async def test_a_command_edit_that_fails_is_not_retried_identically(retro):
    """The fallback is only a *second* route, never a second go at the first.

    `[p]retroreboot` edits the message directly, so there is nothing else to
    try; repeating it would double the work and the log line for nothing.
    """
    await retro.install_cores("gambatte")
    view, _, _ = await retro.posted_game(9606, "commandfail")
    view.message.fail_edits = True
    attempts = []
    real = type(view.message).edit

    async def counting(self, **kwargs):
        attempts.append(kwargs)
        return await real(self, **kwargs)

    type(view.message).edit = counting
    try:
        landed = await view.show_clip(b"clip-bytes", "a note")
    finally:
        type(view.message).edit = real

    assert landed is False
    assert len(attempts) == 1, attempts


@pytest.mark.parametrize(
    "error_name",
    ["http", "forbidden", "emulator", "disk", "archive", "download", "timeout", "aiohttp"],
)
async def test_a_known_failure_becomes_a_sentence(retro, error_name):
    from retro.emulator import EmulatorError

    cases = {
        # The code goes to the log; what the player gets is actionable.
        "http": (http_error(), "bug in this cog"),
        "forbidden": (
            discord.Forbidden(
                types.SimpleNamespace(status=403, reason="f"),
                {"code": 50013, "message": "Missing Permissions"},
            ),
            "Attach Files",
        ),
        "emulator": (EmulatorError("the core died"), "the core died"),
        "disk": (OSError(28, "No space left on device"), "disk space"),
        "archive": (retro.cogmod.archives.ArchiveError("that zip is broken"), "that zip is broken"),
        "download": (retro.cogmod.DownloadError("the download failed"), "the download failed"),
        "timeout": (asyncio.TimeoutError(), "too long"),
        "aiohttp": (retro.cogmod.aiohttp.ClientError("boom"), "download failed"),
    }
    original, expected = cases[error_name]

    ctx = retro.context(retro.channel(9604))
    ctx.command = types.SimpleNamespace(qualified_name="retro")
    ctx.bot = retro.bot

    class FakeCommandError(Exception):
        def __init__(self, wrapped):
            self.original = wrapped

    await retro.cog.cog_command_error(ctx, FakeCommandError(original))
    assert expected in str(ctx.sent[-1])


async def test_an_unknown_error_is_handed_back_to_red(retro):
    handled = []

    async def note_unhandled(ctx_, error, unhandled_by_cog=False):
        handled.append(error)

    retro.bot.on_command_error = note_unhandled
    ctx = retro.context(retro.channel(9605))
    ctx.command = types.SimpleNamespace(qualified_name="retro")
    ctx.bot = retro.bot

    class FakeCommandError(Exception):
        def __init__(self, wrapped):
            self.original = wrapped

    await retro.cog.cog_command_error(ctx, FakeCommandError(ValueError("who knows")))
    assert len(handled) == 1


async def test_missing_bot_permissions_are_named_and_not_passed_on(retro):
    handled = []

    async def note_unhandled(ctx_, error, unhandled_by_cog=False):
        handled.append(error)

    retro.bot.on_command_error = note_unhandled
    ctx = retro.context(retro.channel(9606))
    ctx.command = types.SimpleNamespace(qualified_name="retro")
    ctx.bot = retro.bot

    error = retro.cogmod.commands.BotMissingPermissions(["attach_files", "embed_links"])
    await retro.cog.cog_command_error(ctx, error)
    assert "Attach Files" in str(ctx.sent[-1]) and "Embed Links" in str(ctx.sent[-1])
    assert handled == []


async def test_refreshing_a_deleted_message_is_a_no_op(retro):
    await retro.install_cores("gambatte")
    view, _, _ = await retro.posted_game(9607, "deleted")
    view.message = None
    view.message_id = 999999999
    await view.refresh("gone")  # must not raise


# -- The command prefix in a sent string --------------------------------------
#
# Red rewrites `[p]` in a command's help text and nowhere else, so any string
# the cog *builds* has to be given the real prefix. The source-level guard is
# test_packaging.py's test_no_sent_string_carries_a_literal_command_prefix;
# these are the behavioural halves for the three paths that got it wrong.


async def test_the_disk_budget_refusal_names_the_real_prefix(retro):
    """`[p]retrosaves delete` is not a command anybody can type."""
    # A 1 MiB budget already spent on something the pruner is not allowed to
    # touch (a BIOS file), so pruning cannot save the day and the refusal
    # branch is the one that runs. That is the branch that names two
    # commands.
    await retro.cog.config.disk_budget_mb.set(1)
    (retro.cog._system_dir() / "filler.bin").write_bytes(b"x" * (900 * 1024))
    ctx = retro.context(retro.channel(9970))

    room, note = await retro.cog._make_room(
        900 * 1024, prefix=ctx.clean_prefix
    )

    assert not room, note
    assert "[p]" not in note, note
    assert f"`{ctx.clean_prefix}retrosaves delete <game>`" in note, note
    assert f"`{ctx.clean_prefix}retroset diskbudget`" in note, note


async def test_a_refused_download_says_it_in_the_channel_with_a_real_prefix(retro):
    """The same sentence, through the command that actually sends it."""
    await retro.install_cores("gambatte")
    await retro.cog.config.disk_budget_mb.set(1)
    (retro.cog._system_dir() / "filler.bin").write_bytes(b"x" * (1024 * 1024))
    ctx = retro.context(retro.channel(9971), attachments=[FakeAttachment(ROM_BYTES, "big.gbc")])
    retro.forgive_cooldowns()

    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game=None)

    said = ctx.said()
    assert "run out of room" in said, said
    assert "[p]" not in said, said
    assert ctx.clean_prefix + "retrosaves delete" in said, said


async def test_the_version_footer_names_the_reload_command_with_a_prefix(retro):
    ctx = retro.context(retro.channel(9972))
    await retro.cogmod.Retro.retroset_version.callback(retro.cog, ctx)
    said = ctx.said()
    assert "[p]" not in said, said
    assert f"`{ctx.clean_prefix}reload retro`" in said, said


# -- Discoverability: what a player can find without being the owner ----------
#
# The whole `[p]retroset` group is owner-only, so every sentence that pointed a
# player at `[p]retroset game list` pointed them at a command they cannot run.
# `[p]retro list` is the player-facing answer, and unlike a bare `[p]retro` it
# keeps working once a game is running (bare `[p]retro` resumes then).


async def test_retro_list_names_the_saved_games_and_the_playable_consoles(retro):
    await retro.install_cores("gambatte")
    await retro.cog.config.games.set(
        {"ucity": "https://example.com/ucity.gbc", "tobu": "https://example.com/tobu.gb"}
    )
    ctx = retro.context(retro.channel(9700))

    await retro.cogmod.Retro.retro_list.callback(retro.cog, ctx)

    said = ctx.said()
    assert "`ucity`" in said and "`tobu`" in said
    assert "Game Boy" in said, "and the consoles that will actually run"
    assert "retrosaves" in said, "and where to see this channel's own saves"
    assert "retrobrews" in said


async def test_retro_list_still_works_while_a_game_is_running(retro):
    """The reachability bug: bare `[p]retro` resumes once a session exists.

    `_no_rom_help` is the good content, and it used to be reachable only from
    a bare `[p]retro` in a channel with *no* session -- which is precisely not
    the moment somebody walks in and asks what else they can play.
    """
    await retro.install_cores("gambatte")
    view, ctx, _ = await retro.posted_game(9701, "running")
    assert view is not None

    before = len(ctx.sent)
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game=None)
    resumed = " ".join(str(x) for x in ctx.sent[before:])
    assert "is already running" in resumed, "bare [p]retro resumes"

    before = len(ctx.sent)
    await retro.cogmod.Retro.retro_list.callback(retro.cog, ctx)
    listing = " ".join(str(x) for x in ctx.sent[before:])
    assert "Consoles this bot can play right now" in listing


async def test_a_name_that_is_not_a_saved_game_points_at_a_reachable_command(retro):
    await retro.install_cores("gambatte")
    ctx = retro.context(retro.channel(9702))
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game="nosuchgame")
    said = ctx.said()
    assert "no saved game called" in said
    assert "retro list" in said
    assert "retroset game list" not in said, "that one is owner-only"


async def test_the_retro_docstring_points_players_at_a_reachable_command(retro):
    doc = retro.cogmod.Retro.retro.callback.__doc__
    assert "[p]retro list" in doc
    assert "[p]retroset game list" not in doc


async def test_a_game_cannot_be_saved_under_a_retro_subcommand_name(retro):
    """Otherwise the preset exists and can never be started by bare name."""
    ctx = retro.context(retro.channel(9703))
    add = retro.cogmod.Retro.retroset_game_add.callback
    await add(retro.cog, ctx, "list", "https://example.com/x.gb")
    assert "cannot be a game name" in ctx.said()
    assert not await retro.cog.config.games()

    await add(retro.cog, ctx, "ucity", "https://example.com/ucity.gbc")
    assert "ucity" in await retro.cog.config.games()


# -- "No cores are installed" is a lie while they are downloading -------------


def _downloading(retro, running=True):
    """Stand `_download_task` up as the auto-download task, finished or not."""

    class _Task:
        def done(self):
            return not running

    retro.cog._download_task = _Task()


async def test_no_cores_yet_says_they_are_still_downloading(retro):
    """The install message has just promised they arrive on their own.

    The download is silent -- nothing is posted when it starts and nothing
    when it finishes -- so for the first minute of a fresh install there
    genuinely are no cores *and* "ask the bot owner to run retroset download"
    is the wrong advice.
    """
    _downloading(retro, running=True)
    assert retro.cog._cores_downloading()
    ctx = retro.context(retro.channel(9710))
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/x.gb"
    )
    said = ctx.said()
    assert "still downloading" in said
    assert "try again in a moment" in said.lower()
    assert "Ask the bot owner" not in said


async def test_no_cores_and_nothing_downloading_asks_the_owner(retro):
    _downloading(retro, running=False)
    assert not retro.cog._cores_downloading()
    ctx = retro.context(retro.channel(9711))
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/x.gb"
    )
    said = ctx.said()
    assert "retroset download" in said
    assert "still downloading" not in said


async def test_a_missing_console_emulator_says_emulator_rather_than_core(retro):
    """"Core" is libretro's word and means nothing to a player."""
    await retro.install_cores("gambatte")
    _downloading(retro, running=False)
    nes = retro.sysmod.system_by_key("nes")
    said = retro.cog._missing_core_message("!", nes)
    assert "no Nintendo Entertainment System emulator" in said
    assert "`fceumm`" in said, "the name the owner has to type is still there"
    assert "retroset download fceumm" in said

    _downloading(retro, running=True)
    waiting = retro.cog._missing_core_message("!", nes)
    assert "still downloading" in waiting
    assert "retroset download" not in waiting


async def test_the_no_cores_path_does_not_charge_the_cooldown(retro):
    _downloading(retro, running=True)
    ctx = retro.context(retro.channel(9712))
    ctx.command = types.SimpleNamespace(reset_cooldown=lambda c: forgiven.append(c))
    forgiven = []
    await retro.cogmod.Retro.retro.callback(
        retro.cog, ctx, game="https://example.com/x.gb"
    )
    assert forgiven == [ctx]


async def test_a_name_and_an_attachment_starts_the_attachment(retro):
    """
    `[p]retro Super Mario` with the ROM attached starts the ROM.

    Typing what the game is called and attaching it is the obvious way to
    use this command, and it used to answer "there's no saved game called
    Super Mario" while holding the game it had just been handed. A preset or
    a URL still wins, because either of those names a ROM explicitly and a
    caption cannot outrank one.
    """
    await retro.install_cores()
    channel = retro.channel(9330)
    ctx = retro.context(
        channel, attachments=[FakeAttachment(ROM_BYTES, "attached.gbc")]
    )
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game="Super Mario")

    view = retro.cog.sessions.get(channel.id)
    assert view is not None and view.live, ctx.said()
    assert "no saved game called" not in ctx.said()


async def test_a_preset_still_beats_an_attachment(retro):
    """The explicit name wins: a preset resolves to a URL, a caption does not."""
    await retro.install_cores()
    retro.serve("preset.gbc", ROM_BYTES)
    await retro.cog.config.games.set({"preset": "https://example.com/preset.gbc"})
    channel = retro.channel(9331)
    ctx = retro.context(
        channel, attachments=[FakeAttachment(ROM_BYTES, "ignored.gbc")]
    )
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game="preset")

    view = retro.cog.sessions.get(channel.id)
    assert view is not None and view.game_name == "preset", ctx.said()


async def test_an_unknown_name_with_no_attachment_still_explains_itself(retro):
    """The branch that was there before is untouched when nothing is attached."""
    await retro.install_cores()
    channel = retro.channel(9332)
    ctx = retro.context(channel)
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game="nosuchgame")

    assert "no saved game called" in ctx.said()
    assert retro.cog.sessions.get(channel.id) is None


# -- Telling a slow mirror apart from a refused address -----------------------
#
# A URL that is refused, one that nothing answers and one that times out
# before a connection is made all get the same single sentence on purpose:
# three different answers are a working port scanner (see net.REFUSAL). That
# reasoning only covers what happens *before* a response arrives, though. Once
# a server has answered, its reachability is not a secret any more -- the
# person asking just learned it -- so a body that then dies or runs out of
# time can say so, and should: "that URL points somewhere the bot will not
# fetch from" sends somebody with a legitimately slow host off rewriting a URL
# that was never the problem.


async def _download_failing(retro, monkeypatch, error, *, answered):
    """Run a ROM download whose body or connection fails, and return the reply."""

    class SlowResponse:
        status = 200
        content_length = None
        content_disposition = None
        url = types.SimpleNamespace(path="/game.gbc")

        class content:
            @staticmethod
            async def iter_chunked(size):
                raise error
                yield b""  # pragma: no cover - unreachable, makes this a generator

    @contextlib.asynccontextmanager
    async def fake_guarded_get(url, **kwargs):
        if not answered:
            # Nothing ever answered: the failure happens before a response.
            raise error
        yield SlowResponse()

    monkeypatch.setattr(retro.netmod, "guarded_get", fake_guarded_get)
    with pytest.raises(retro.cogmod.DownloadError) as caught:
        await retro.cog._download_bytes(
            "https://example.com/game.gbc", 1024 * 1024, "1 MiB", "ROM"
        )
    return str(caught.value)


@pytest.mark.parametrize(
    "error",
    [asyncio.TimeoutError(), aiohttp.ClientConnectionError("dropped")],
    ids=["timeout", "connection-dropped"],
)
async def test_a_failure_before_any_answer_gives_nothing_away(
    retro, monkeypatch, error
):
    said = await _download_failing(retro, monkeypatch, error, answered=False)
    assert said == retro.netmod.REFUSAL


@pytest.mark.parametrize(
    "error",
    [asyncio.TimeoutError(), aiohttp.ClientConnectionError("dropped")],
    ids=["timeout", "connection-dropped"],
)
async def test_a_failure_after_the_server_answered_is_explained(
    retro, monkeypatch, error
):
    said = await _download_failing(retro, monkeypatch, error, answered=True)
    assert said != retro.netmod.REFUSAL
    assert "will not fetch from" not in said, "still blaming the address"
    assert "started downloading" in said
    # And it points at the thing the asker can actually do something about.
    assert "mirror" in said


async def test_a_named_rom_is_taken_out_of_a_multi_game_zip(retro):
    """
    `[p]retro sonic` with a compilation zip attached starts Sonic.

    The zip already holds the game somebody asked for, so making them unzip
    it and re-upload the one file was asking them to do by hand what the bot
    had already done in memory.
    """
    await retro.install_cores()
    payload = zip_of([("Alex Kidd.gbc", ROM_BYTES), ("Sonic.gbc", ROM_BYTES)])
    channel = retro.channel(9340)
    ctx = retro.context(channel, attachments=[FakeAttachment(payload, "pack.zip")])
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game="sonic")

    view = retro.cog.sessions.get(channel.id)
    assert view is not None and view.game_name == "Sonic", ctx.said()
    # Nothing to apologise for, so nothing is said about the other games.
    assert "alphabetical" not in ctx.said()


async def test_a_name_that_is_not_in_the_zip_still_starts_something(retro):
    """A caption that matches nothing falls back, and says what it did."""
    await retro.install_cores()
    payload = zip_of([("Alex Kidd.gbc", ROM_BYTES), ("Sonic.gbc", ROM_BYTES)])
    channel = retro.channel(9341)
    ctx = retro.context(channel, attachments=[FakeAttachment(payload, "pack.zip")])
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game="mario")

    view = retro.cog.sessions.get(channel.id)
    # Spaces become underscores on the way to disk; see _sanitize_filename.
    assert view is not None and view.game_name == "Alex_Kidd", ctx.said()
    said = ctx.said()
    assert "mario" in said and "not in it" in said
    assert "alphabetical" in said


async def test_a_multi_game_zip_with_no_name_says_how_to_pick(retro):
    """The unnamed case points at the syntax rather than at re-uploading."""
    await retro.install_cores()
    payload = zip_of([("Alex Kidd.gbc", ROM_BYTES), ("Sonic.gbc", ROM_BYTES)])
    channel = retro.channel(9342)
    ctx = retro.context(channel, attachments=[FakeAttachment(payload, "pack.zip")])
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game=None)

    view = retro.cog.sessions.get(channel.id)
    assert view is not None and view.game_name == "Alex_Kidd", ctx.said()
    said = ctx.said()
    assert "2 playable ROMs" in said
    assert "retro Sonic" in said, "it should name a game that is really in there"


# -- Two settings that multiply ------------------------------------------------


async def test_a_full_queue_can_never_make_anyone_wait_very_long(retro):
    """The guarantee that replaced the slow-drain warning.

    The depth used to be a flat five however long clips were, so a full queue
    at the five second ceiling was twenty-five seconds of waiting, and
    `[p]retroset cliplength` had to warn about it. The depth scales now (see
    RetroView.queue_depth), so the product is bounded by construction -- which
    is what makes removing that warning safe rather than merely tidy.

    Swept across the whole settable range rather than spot-checked, because
    the bound has to hold at every length somebody can choose.
    """
    viewmod, emumod = retro.viewmod, retro.emumod
    fps = emumod.DEFAULT_FPS
    worst, worst_at = 0.0, None
    seconds = emumod.MIN_CLIP_SECONDS
    while seconds <= emumod.MAX_CLIP_SECONDS + 1e-9:
        playback = emumod.playback_seconds(fps, emumod.clip_frame_count(fps, seconds))
        drain = viewmod.queue_depth(seconds) * playback
        if drain > worst:
            worst, worst_at = drain, seconds
        seconds = round(seconds + 0.05, 2)

    # Comfortably inside the ten seconds the old warning fired at, which is
    # where a queue stops reading as "mine is coming" and starts reading as
    # "it is broken".
    assert worst < 8.0, f"a full queue waits {worst:.1f}s at cliplength {worst_at}"


async def test_changing_the_clip_length_says_nothing_about_the_queue(retro):
    """There is no queue note any more, at any length."""
    cliplength = retro.cogmod.Retro.retroset_cliplength.callback
    ctx = retro.context(retro.channel(9401))

    for seconds in (0.2, 0.3, 1.0, 1.6, 4.0, 5.0):
        await cliplength(retro.cog, ctx, seconds)
        assert "full queue" not in str(ctx.sent[-1]), seconds


async def test_the_depth_falls_as_the_clip_length_rises(retro):
    """And the one second calibration point is preserved exactly."""
    depth = retro.viewmod.queue_depth
    assert depth(1.0) == retro.viewmod.MAX_QUEUED_PRESSES == 5
    assert depth(0.2) == 5, "short clips keep the whole run of taps"
    assert depth(1.6) == 3, "the default"
    assert depth(5.0) == retro.viewmod.MIN_QUEUED_PRESSES == 1
    # Monotonic: a longer clip never allows *more* waiting presses.
    depths = [depth(s) for s in (0.2, 0.5, 1.0, 1.6, 2.0, 3.0, 4.0, 5.0)]
    assert depths == sorted(depths, reverse=True), depths


# -- Owner settings: timeout, disk budget, private URLs ------------------------


async def test_the_sleep_timeout_is_clamped_and_stored(retro):
    """1 to 120 minutes, whatever the owner types; there is no "show" form."""
    timeout = retro.cogmod.Retro.retroset_timeout.callback
    ctx = retro.context(retro.channel(9420))

    for typed, stored in ((30, 30), (0, 1), (-5, 1), (1, 1), (120, 120), (500, 120)):
        await timeout(retro.cog, ctx, typed)
        assert await retro.cog.config.session_timeout_minutes() == stored, typed
        assert f"after {stored} minutes" in ctx.sent[-1], ctx.sent[-1]


async def test_the_disk_budget_is_clamped_and_stored(retro):
    diskbudget = retro.cogmod.Retro.retroset_diskbudget.callback
    ceiling = retro.storagemod.MAX_DISK_BUDGET_MB
    ctx = retro.context(retro.channel(9421))

    await diskbudget(retro.cog, ctx, 4096)
    assert await retro.cog.config.disk_budget_mb() == 4096
    assert "4,096 MiB" in ctx.said()

    # Negative is not "no limit by accident": it lands on 0, which is the
    # documented way to ask for no limit, and says so.
    await diskbudget(retro.cog, ctx, -1)
    assert await retro.cog.config.disk_budget_mb() == 0
    assert "disk budget is off" in ctx.sent[-1]

    await diskbudget(retro.cog, ctx, ceiling * 10)
    assert await retro.cog.config.disk_budget_mb() == ceiling


async def test_the_disk_budget_with_no_argument_only_reports(retro):
    diskbudget = retro.cogmod.Retro.retroset_diskbudget.callback
    await retro.cog.config.disk_budget_mb.set(2048)
    ctx = retro.context(retro.channel(9422))

    await diskbudget(retro.cog, ctx, None)

    assert await retro.cog.config.disk_budget_mb() == 2048, "showing it must not change it"
    said = ctx.said()
    assert "Game storage is using" in said, said
    assert "allowed" in said, "it should report against the budget"


async def test_the_private_url_setting_with_no_argument_shows_it(retro):
    allow = retro.cogmod.Retro.retroset_allowprivateurls.callback
    ctx = retro.context(retro.channel(9423))

    await allow(retro.cog, ctx, None)
    assert "**refused**" in ctx.sent[-1], "off is the default"

    await retro.cog.config.allow_private_urls.set(True)
    await allow(retro.cog, ctx, None)
    assert "**allowed**" in ctx.sent[-1]
    assert "allowprivateurls false" in ctx.sent[-1], "it should say how to undo it"


async def test_toggling_private_urls_changes_what_the_guard_lets_through(retro, monkeypatch):
    """
    The setting is only worth anything if the guard reads it.

    A *hostname* that resolves into the LAN, through `[p]retroset game add`'s
    up-front check, so it exercises the resolver path the setting governs.
    DNS is faked so nothing leaves the machine.
    """

    class LanResolver:
        def __init__(self, *args, **kwargs):
            pass

        async def resolve(self, host, port=0, family=0):
            return [{"hostname": host, "host": "192.168.1.10", "port": port,
                     "family": family, "proto": 0, "flags": 0}]

        async def close(self):
            pass

    monkeypatch.setattr(retro.netmod.aiohttp, "DefaultResolver", LanResolver)
    allow = retro.cogmod.Retro.retroset_allowprivateurls.callback
    add = retro.cogmod.Retro.retroset_game_add.callback
    url = "http://nas.local/roms/tobu.gb"
    ctx = retro.context(retro.channel(9424))

    await add(retro.cog, ctx, "tobu", url)
    assert "will not be fetched" in ctx.sent[-1], ctx.sent[-1]
    assert "tobu" not in await retro.cog.config.games()

    await allow(retro.cog, ctx, True)
    assert await retro.cog.config.allow_private_urls() is True
    await add(retro.cog, ctx, "tobu", url)
    assert (await retro.cog.config.games())["tobu"] == url, ctx.sent[-1]

    await allow(retro.cog, ctx, False)
    assert await retro.cog.config.allow_private_urls() is False
    await add(retro.cog, ctx, "tobu2", url)
    assert "will not be fetched" in ctx.sent[-1], "turning it off must re-arm the guard"


# -- Extensions that are refused on purpose ------------------------------------


async def test_a_bin_rom_is_told_why_and_what_to_do(retro):
    """
    `.bin` is the commonest ROM extension in the wild and the worst reply.

    It is refused deliberately -- the extension carries no console at all, so
    claiming it would mean loading somebody's disc track as a Mega Drive game
    -- but the reasoning only ever existed as a comment, so the channel got
    "isn't a console this bot knows" and no way forward. The way forward, for
    the case people actually hit, is to rename a Genesis ROM to `.md`.
    """
    await retro.install_cores()
    channel = retro.channel(9410)
    ctx = retro.context(channel, attachments=[FakeAttachment(ROM_BYTES, "sonic.bin")])
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game=None)

    said = ctx.said()
    assert "does not say which console" in said, said
    assert "`.md`" in said, "it should say what to rename it to"
    # Still lists what does work, as it always did.
    assert "Game Boy" in said
    assert retro.cog.sessions.get(channel.id) is None


async def test_a_disc_image_says_it_is_a_disc_image(retro):
    await retro.install_cores()
    channel = retro.channel(9411)
    ctx = retro.context(channel, attachments=[FakeAttachment(ROM_BYTES, "game.cue")])
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game=None)
    assert "CD image" in ctx.said(), ctx.said()


async def test_a_genuinely_unknown_extension_keeps_the_plain_reply(retro):
    """Nothing to explain about a `.txt`, so it gets the answer it always had."""
    await retro.install_cores()
    channel = retro.channel(9412)
    ctx = retro.context(channel, attachments=[FakeAttachment(ROM_BYTES, "notes.txt")])
    await retro.cogmod.Retro.retro.callback(retro.cog, ctx, game=None)
    said = ctx.said()
    assert "isn't a console this bot knows" in said, said
    assert "Supported file types" in said


def test_every_refused_extension_can_explain_itself():
    """The two tables cannot drift apart, because there is only one of them.

    They were two literals and this asserted them equal. Now the set *is*
    ``frozenset(AMBIGUOUS_REASONS)``, so equality is a tautology and what is
    worth checking instead is that the derivation is still what systems.py
    does -- an extension added to the dict shows up in the set on its own, and
    an extension can no longer be refused with no explanation to give.
    """
    from retro import systems

    assert systems.AMBIGUOUS_EXTENSIONS == frozenset(systems.AMBIGUOUS_REASONS)
    assert len(systems.AMBIGUOUS_EXTENSIONS) == 11, sorted(systems.AMBIGUOUS_EXTENSIONS)
    assert all(
        systems.ambiguous_reason(extension)
        for extension in systems.AMBIGUOUS_EXTENSIONS
    )
    for extension, reason in systems.AMBIGUOUS_REASONS.items():
        assert reason.strip(), extension
        assert f"`.{extension}`" in reason, extension
    # Case and a leading dot are both accepted, because callers have both.
    assert systems.ambiguous_reason(".BIN") == systems.ambiguous_reason("bin")
    assert systems.ambiguous_reason(".gb") is None


# -- The Resume button has no command in front of it ---------------------------


async def test_the_channel_bucket_is_keyed_on_the_channel_id(retro):
    """
    The bucket has to bite for a *click*, not just for a command.

    It is keyed on a channel id now rather than on whatever object the caller
    happens to hold. It used to be handed a Context by one caller and an
    Interaction by the other, and the helper's `except` would have turned a
    lookup that failed on one of them into a rate limit that silently never
    applied at all.
    """
    cog = retro.cog
    rate = retro.cogmod.CHANNEL_START_COOLDOWN_RATE

    # Same channel, charged the whole bucket: the last one must be refused.
    delays = [cog._channel_start_delay(9420) for _ in range(rate + 1)]
    assert delays[:rate] == [0.0] * rate, delays
    assert delays[rate] > 0.0, "the channel bucket never bit"

    # A different channel has its own bucket.
    assert cog._channel_start_delay(9421) == 0.0


async def test_a_second_resume_in_a_channel_is_refused_while_one_is_running(retro):
    """
    Each retired message has its own lock, so only the cog can see the channel.

    A channel can hold several retired messages, each with a Resume button.
    Clicking two of them used to start two evict-save-boot cycles at once,
    fighting over the one core slot.
    """
    await retro.install_cores("gambatte")
    view, ctx, channel = await retro.posted_game(9422, "resumable")
    await retro.cogmod.Retro.retroend.callback(retro.cog, ctx)
    retired = next(iter(retro.cog.retired.values()))

    # Pretend a resume is already in flight for this channel.
    retro.cog._resuming.add(channel.id)
    try:
        interaction = retro.interaction(view, message=view.message)
        await retro.cog.resume_retired(retired, interaction)
    finally:
        retro.cog._resuming.discard(channel.id)

    assert interaction.kinds() == ["response.send_message"]
    (_, said), = interaction.log
    assert said["ephemeral"] is True
    assert "already starting" in said["content"], said["content"]
    # Nothing was booted for the refused click.
    assert retro.cog.sessions.get(channel.id) is None


async def test_the_gate_is_released_when_a_resume_finishes(retro):
    """A gate that is not released is a channel that can never resume again."""
    await retro.install_cores("gambatte")
    view, ctx, channel = await retro.posted_game(9423, "releases")
    await retro.cogmod.Retro.retroend.callback(retro.cog, ctx)
    retired = next(iter(retro.cog.retired.values()))

    await retro.cog.resume_retired(
        retired, retro.interaction(view, message=view.message)
    )
    assert channel.id not in retro.cog._resuming, "the gate was left closed"
    assert retro.cog.sessions.get(channel.id) is not None, "it should have resumed"


async def test_resuming_does_not_hand_the_starter_rights_to_the_clicker(retro):
    """
    Resume brings back a game somebody else may have started.

    The starter is what decides who may sleep, reboot or wipe a game (see
    permissions.may_manage), so the person who clicks **Resume** must not
    inherit those rights just by clicking. `RetroView.boot` takes `None` as
    the starter on that path, which means "leave it alone" — it used to take
    a whole Context purely to read `ctx.author.id`, which is why resume had
    to hand-roll the boot instead of calling it.
    """
    await retro.install_cores("gambatte")
    view, ctx, channel = await retro.posted_game(9440, "someonelse")
    original_starter = view.starter_id
    assert original_starter is not None

    await retro.cogmod.Retro.retroend.callback(retro.cog, ctx)
    retired = next(iter(retro.cog.retired.values()))

    # A *different* person clicks Resume.
    clicker = types.SimpleNamespace(
        id=original_starter + 1, display_name="Passerby"
    )
    interaction = retro.interaction(view, user=clicker, message=view.message)
    await retro.cog.resume_retired(retired, interaction)

    resumed = retro.cog.sessions.get(channel.id)
    assert resumed is not None, "the game should have come back"
    assert resumed.starter_id == original_starter, (
        "clicking Resume must not make the clicker the starter"
    )


# -- `[p]retrodiagnose`: what this install can actually do ---------------------
#
# Deliberately not asserted against a particular verdict for libretro.py, Pillow
# or the video driver: whether those are installed is a property of the machine
# running the suite, not of the cog (see tests/conftest.py, which skips the
# emulator suite for exactly that reason). What is asserted is that every
# section is reported and that a missing library is *said* rather than raised --
# the whole value of the command is that it still answers on a broken install.


async def test_retrodiagnose_reports_every_section(retro):
    ctx = retro.context(retro.channel(9301))

    await retro.cogmod.Retro.retrodiagnose.callback(retro.cog, ctx)

    said = ctx.said()
    for heading in ("Build", "Runtime", "Cores", "BIOS", "Storage", "Sessions"):
        assert f"**{heading}**" in said, (heading, said)
    assert "[p]" not in said, said
    # Python is the one runtime fact that cannot be missing.
    assert platform.python_version() in said, said


async def test_retrodiagnose_says_when_no_cores_are_installed(retro):
    ctx = retro.context(retro.channel(9302))

    await retro.cogmod.Retro.retrodiagnose.callback(retro.cog, ctx)

    said = ctx.said()
    assert "None installed" in said, said
    assert f"{ctx.clean_prefix}retroset download" in said, said


async def test_retrodiagnose_names_each_installed_core(retro):
    await retro.install_cores("gambatte", "fceumm")
    ctx = retro.context(retro.channel(9303))

    await retro.cogmod.Retro.retrodiagnose.callback(retro.cog, ctx)

    said = ctx.said()
    assert "`gambatte`" in said and "`fceumm`" in said, said
    # Never loaded, so it must not claim the core is known to work.
    assert "never loaded yet" in said, said


async def test_retrodiagnose_calls_a_core_working_once_its_options_are_known(retro):
    await retro.install_cores("gambatte")
    await retro.cog.config.core_option_definitions.set(
        {"gambatte": {"gambatte_gb_colorization": {"default": "auto"}}}
    )
    ctx = retro.context(retro.channel(9304))

    await retro.cogmod.Retro.retrodiagnose.callback(retro.cog, ctx)

    said = ctx.said()
    assert "options known" in said, said
    assert "never loaded yet" not in said, said


async def test_a_deep_retrodiagnose_reports_a_core_that_will_not_load(retro, monkeypatch):
    """The reason `deep` exists: a present-but-broken core looks fine without it."""
    await retro.install_cores("gambatte")

    def explode(path, options=None):
        raise RuntimeError("undefined symbol: retro_run")

    monkeypatch.setattr(retro.cogmod, "probe_core_options", explode)
    ctx = retro.context(retro.channel(9305))

    await retro.cogmod.Retro.retrodiagnose.callback(retro.cog, ctx, True)

    said = ctx.said()
    assert "will not load" in said, said
    assert "undefined symbol: retro_run" in said, said


async def test_a_deep_retrodiagnose_reports_a_core_that_loads(retro, monkeypatch):
    await retro.install_cores("gambatte")
    monkeypatch.setattr(
        retro.cogmod, "probe_core_options", lambda path, options=None: {"a": {}, "b": {}}
    )
    ctx = retro.context(retro.channel(9306))

    await retro.cogmod.Retro.retrodiagnose.callback(retro.cog, ctx, True)

    said = ctx.said()
    assert "loads, 2 option(s)" in said, said


async def test_retrodiagnose_counts_the_sessions_and_the_cores_they_hold(retro):
    """The one number nothing else the owner can look at would show."""
    await retro.install_cores("gambatte")
    view, _, channel = await retro.posted_game(9307, "diagnosed")
    ctx = retro.context(retro.channel(9308))

    await retro.cogmod.Retro.retrodiagnose.callback(retro.cog, ctx)

    said = ctx.said()
    assert "1 session(s)" in said, said
    assert f"the cap is {retro.cogmod.MAX_LIVE_EMULATORS}" in said, said
    assert f"`{view.slug}`" in said, said
    assert str(channel.id) in said, said


async def test_retrodiagnose_says_no_games_are_running_when_none_are(retro):
    ctx = retro.context(retro.channel(9309))

    await retro.cogmod.Retro.retrodiagnose.callback(retro.cog, ctx)

    assert "No games are running." in ctx.said()


# -- Autocomplete: learning a game's name while typing it ---------------------
#
# `[p]retro <name>` needs the name up front, and the only way to learn one was
# to run `[p]retro list` first. These callbacks are what make `/retro play` and
# `/retroset coreoptions` answerable without that second command.


async def autocompleting(retro, name, current, *args):
    """Call one of the cog's autocomplete callbacks and return the names.

    The interaction is a bare namespace on purpose: none of these callbacks
    touches it, and a test that had to build a convincing one would be
    asserting something about the harness instead of about the cog.
    """
    callback = getattr(retro.cogmod.Retro, name)
    choices = await callback(retro.cog, types.SimpleNamespace(), *args, current)
    return [choice.name for choice in choices]


async def test_typing_nothing_offers_every_saved_game(retro):
    await retro.cog.config.games.set(
        {"ucity": "u", "libbet": "l", "dmg-acid2": "d"}
    )

    assert await autocompleting(retro, "retro_game_autocomplete", "") == [
        "dmg-acid2",
        "libbet",
        "ucity",
    ]


async def test_a_game_matches_on_any_part_of_its_name_in_any_case(retro):
    """The memorable part of `pokemon-red-1996` is in the middle of it."""
    await retro.cog.config.games.set(
        {"pokemon-red-1996": "p", "zelda": "z", "Metroid": "m"}
    )

    assert await autocompleting(retro, "retro_game_autocomplete", "RED") == [
        "pokemon-red-1996"
    ]
    assert await autocompleting(retro, "retro_game_autocomplete", "metroid") == [
        "Metroid"
    ]
    assert await autocompleting(retro, "retro_game_autocomplete", "nope") == []


async def test_no_more_choices_are_offered_than_discord_will_show(retro):
    """Discord silently drops a longer list, so the cap has to be ours."""
    await retro.cog.config.games.set({f"game{n:03d}": "u" for n in range(60)})

    offered = await autocompleting(retro, "retro_game_autocomplete", "")

    assert len(offered) == retro.cogmod.MAX_AUTOCOMPLETE_CHOICES
    # Sorted, so the cap lands on a predictable set rather than on whatever
    # order the stored dict happened to have.
    assert offered == sorted(offered)
    assert offered[0] == "game000"


async def test_an_autocomplete_that_cannot_read_the_games_offers_nothing(retro):
    """Raising would show the person typing nothing at all, with no clue why."""

    class Angry:
        async def __call__(self):
            raise RuntimeError("the config is down")

    retro.cog.config.games = Angry()

    assert await autocompleting(retro, "retro_game_autocomplete", "u") == []


def namespace(**kwargs):
    """Stand in for `interaction.namespace`: the options already filled in."""
    return types.SimpleNamespace(namespace=types.SimpleNamespace(**kwargs))


async def completing(retro, name, current, **filled):
    """A coreoptions autocomplete, with the other options already answered."""
    callback = getattr(retro.cogmod.Retro, name)
    choices = await callback(retro.cog, namespace(**filled), current)
    return [(choice.name, choice.value) for choice in choices]


DEFINITIONS = {
    "gambatte": {
        "gambatte_gb_colorization": {
            "default": "auto",
            "values": ["auto", "GBC", "SGB", "internal"],
        },
        "gambatte_gb_internal_palette": {"default": "GBC - Grayscale", "values": []},
    },
    "fceumm": {"fceumm_region": {"default": "Auto", "values": ["Auto", "NTSC", "PAL"]}},
}


async def test_only_installed_cores_are_offered(retro):
    await retro.install_cores("gambatte", "fceumm")

    offered = await completing(retro, "retroset_coreoptions_autocomplete_core", "")

    assert [name for name, _ in offered] == ["fceumm", "gambatte"]


async def test_the_option_keys_offered_are_the_named_core_s_own(retro):
    """Reading one slash option off another is what makes this answerable."""
    await retro.cog.config.core_option_definitions.set(DEFINITIONS)

    offered = await completing(
        retro, "retroset_coreoptions_autocomplete_key", "", core="gambatte"
    )

    assert [value for _, value in offered] == [
        "gambatte_gb_colorization",
        "gambatte_gb_internal_palette",
    ]
    assert "fceumm_region" not in [value for _, value in offered]


async def test_an_option_key_matches_on_the_part_worth_typing(retro):
    await retro.cog.config.core_option_definitions.set(DEFINITIONS)

    offered = await completing(
        retro, "retroset_coreoptions_autocomplete_key", "COLOR", core="gambatte"
    )

    assert [value for _, value in offered] == ["gambatte_gb_colorization"]


async def test_a_core_whose_options_were_never_read_offers_no_keys(retro):
    """It must not load one to find out: see CoresMixin._cached_definitions."""
    await retro.install_cores("gambatte")

    assert await completing(
        retro, "retroset_coreoptions_autocomplete_key", "", core="gambatte"
    ) == []
    assert await completing(
        retro, "retroset_coreoptions_autocomplete_key", "", core=""
    ) == []


async def test_the_values_offered_are_the_ones_the_core_declared(retro):
    await retro.cog.config.core_option_definitions.set(DEFINITIONS)

    offered = await completing(
        retro,
        "retroset_coreoptions_autocomplete_value",
        "",
        core="gambatte",
        key="gambatte_gb_colorization",
    )

    # `reset` first, then the core's own values in the core's own order, with
    # the default marked rather than moved.
    assert offered == [
        ("reset", "reset"),
        ("auto (default)", "auto"),
        ("GBC", "GBC"),
        ("SGB", "SGB"),
        ("internal", "internal"),
    ]


async def test_an_option_with_no_declared_values_still_offers_reset(retro):
    await retro.cog.config.core_option_definitions.set(DEFINITIONS)

    offered = await completing(
        retro,
        "retroset_coreoptions_autocomplete_value",
        "",
        core="gambatte",
        key="gambatte_gb_internal_palette",
    )

    assert offered == [("reset", "reset")]


async def test_typing_narrows_the_values_and_can_exclude_reset(retro):
    await retro.cog.config.core_option_definitions.set(DEFINITIONS)

    offered = await completing(
        retro,
        "retroset_coreoptions_autocomplete_value",
        "PA",
        core="fceumm",
        key="fceumm_region",
    )

    assert offered == [("PAL", "PAL")]


async def test_a_value_autocomplete_for_an_unknown_key_offers_only_reset(retro):
    await retro.cog.config.core_option_definitions.set(DEFINITIONS)

    assert await completing(
        retro,
        "retroset_coreoptions_autocomplete_value",
        "",
        core="gambatte",
        key="not_a_real_key",
    ) == [("reset", "reset")]


# -- The game picker: the library as something to click -----------------------
#
# The names used to be a sentence in the middle of a wall of help text, and
# starting one meant reading a name and then typing it. The dropdown is the same
# list, and picking from it re-runs the real command rather than reimplementing
# any of the start path -- see RetroView.GamePickerView.


def picker_of(ctx):
    """The GamePickerView attached to the last message this context sent.

    Read off the messages rather than off ``ctx.sent``, which records the
    content of a send that had one and only falls back to the keywords.
    """
    for message in reversed(list(ctx.channel.messages.values())):
        view = (getattr(message, "kwargs", None) or {}).get("view")
        if view is not None:
            return view
    return None


async def test_the_help_reply_carries_a_dropdown_of_the_saved_games(retro):
    await retro.install_cores("gambatte")
    await retro.cog.config.games.set({"ucity": "u", "libbet": "l"})
    ctx = retro.context(retro.channel(9320))

    await retro.cog._no_rom_help(ctx)

    picker = picker_of(ctx)
    assert picker is not None, ctx.sent
    options = picker.children[0].options
    assert [option.value for option in options] == ["libbet", "ucity"]
    assert "pick one from the menu below" in " ".join(
        s for s in ctx.sent if isinstance(s, str)
    )


async def test_a_bot_with_no_saved_games_gets_no_empty_dropdown(retro):
    """Discord refuses a select with no options, taking the whole reply with it."""
    await retro.install_cores("gambatte")
    ctx = retro.context(retro.channel(9321))

    await retro.cog._no_rom_help(ctx)

    assert picker_of(ctx) is None
    assert "no games saved by name yet" in " ".join(
        s for s in ctx.sent if isinstance(s, str)
    )


async def test_no_more_games_are_offered_than_a_select_will_hold(retro):
    await retro.install_cores("gambatte")
    await retro.cog.config.games.set({f"game{n:03d}": "u" for n in range(40)})
    ctx = retro.context(retro.channel(9322))

    await retro.cog._no_rom_help(ctx)

    options = picker_of(ctx).children[0].options
    assert len(options) == retro.viewmod.MAX_SELECT_OPTIONS


async def test_picking_a_game_runs_the_real_command_as_whoever_clicked(retro):
    """The whole design: one start path, charged to the person who clicked it."""
    await retro.install_cores("gambatte")
    retro.serve("chosen.gbc", ROM_BYTES)
    await retro.cog.config.games.set({"chosen": "https://example.com/chosen.gbc"})
    channel = retro.channel(9323)
    ctx = retro.context(channel)
    await retro.cog._no_rom_help(ctx)
    picker = picker_of(ctx)

    clicker = FakeUser(uid=4242, name="Passerby")
    interaction = retro.interaction(picker, user=clicker, message=picker.message)
    await picker.start(interaction, "chosen")

    # It built an invocation rather than starting the game itself...
    assert retro.bot.invoked, "the command was never invoked"
    invoked = retro.bot.invoked[-1]
    assert invoked.content == "!retro chosen"
    assert invoked.author is clicker, "the cooldowns must be the clicker's"
    # ...and the game really started in the channel.
    started = retro.cog.sessions.get(channel.id)
    assert started is not None and started.slug == "chosen"


async def test_a_picker_with_nothing_to_copy_says_what_to_type(retro):
    await retro.install_cores("gambatte")
    await retro.cog.config.games.set({"ucity": "u"})
    picker = retro.viewmod.GamePickerView(retro.cog, ["ucity"])
    interaction = retro.interaction(picker, message=None)

    await picker.start(interaction, "ucity")

    assert not retro.bot.invoked
    said = (interaction.log[-1][1].get("content") or "").lower()
    assert "retro ucity" in said


async def test_a_start_that_explodes_is_reported_not_swallowed(retro, monkeypatch):
    await retro.install_cores("gambatte")
    await retro.cog.config.games.set({"ucity": "u"})
    ctx = retro.context(retro.channel(9324))
    await retro.cog._no_rom_help(ctx)
    picker = picker_of(ctx)

    async def explode(context):
        raise RuntimeError("the bot fell over")

    monkeypatch.setattr(retro.bot, "invoke", explode)
    interaction = retro.interaction(picker, message=picker.message)

    await picker.start(interaction, "ucity")  # must not raise

    said = " ".join(
        str(entry[1].get("content") or "") for entry in interaction.log
    ).lower()
    assert "did not start" in said


async def test_a_timed_out_picker_greys_itself_out(retro):
    await retro.install_cores("gambatte")
    await retro.cog.config.games.set({"ucity": "u"})
    ctx = retro.context(retro.channel(9325))
    await retro.cog._no_rom_help(ctx)
    picker = picker_of(ctx)

    await picker.on_timeout()

    assert all(child.disabled for child in picker.children)
    assert picker.message.edits, "the dropdown still looks clickable"


# -- Timings: where a press really spends its time ----------------------------
#
# The numbers come from the press path itself rather than from a test harness,
# so these drive a real press and read what it recorded. See retro/metrics.py
# for why the three are kept apart.


async def test_a_press_records_the_three_things_it_spends_time_on(retro):
    await retro.install_cores("gambatte")
    view, _, _ = await retro.posted_game(9330, "timed")
    # Measured across the press alone. Booting a game does not go through
    # _emulate_clip -- RetroView.boot has its own path -- so what is already
    # recorded here is not assumed either way.
    names = ("core wait", "emulate", "encode")
    before = {name: retro.cog.metrics.stat(name).count for name in names}

    await view._press(retro.interaction(view, message=view.message), "a")

    for name in names:
        assert retro.cog.metrics.stat(name).count > before[name], name


async def test_a_press_that_fails_is_still_timed(retro, monkeypatch):
    """A slow press that then failed is exactly the one worth knowing about."""
    await retro.install_cores("gambatte")
    view, _, _ = await retro.posted_game(9331, "timedfail")
    before = retro.cog.metrics.stat("emulate").count

    async def explode(*args, **kwargs):
        raise retro.emumod.EmulatorError("the core fell over")

    monkeypatch.setattr(retro.cog, "run_in_emulator_thread", explode)
    await view._press(retro.interaction(view, message=view.message), "a")

    assert retro.cog.metrics.stat("emulate").count > before


async def test_retrodiagnose_reports_the_timings(retro):
    await retro.install_cores("gambatte")
    view, _, _ = await retro.posted_game(9332, "diagtimed")
    await view._press(retro.interaction(view, message=view.message), "a")
    ctx = retro.context(retro.channel(9333))

    await retro.cogmod.Retro.retrodiagnose.callback(retro.cog, ctx)

    said = ctx.said()
    assert "**Timing**" in said, said
    assert "encode" in said and "emulate" in said, said


async def test_retrodiagnose_on_an_idle_bot_says_nothing_was_pressed(retro):
    ctx = retro.context(retro.channel(9334))

    await retro.cogmod.Retro.retrodiagnose.callback(retro.cog, ctx)

    assert "Nothing has been pressed since the cog loaded." in ctx.said()
