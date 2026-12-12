"""
Clips: the arithmetic, the encoder, and the fast frame grab.

Everything in here is a plain function of numbers, bytes or Pillow images.
Nothing in here touches libretro, so it imports and tests with no core, no
shared object and no ``libretro.py`` installed at all -- which is what makes
the clip arithmetic (and the pixel-exactness of the fast frame grab) cheap
enough to cover in the fast test suite. Pillow is needed to *encode* a clip
and is imported lazily, so even that is only paid for by the callers that do
it. Encoding is the only direction: nothing here reads a clip back.

Four groups:

* the clip/timing arithmetic -- seconds in, emulated frames out;
* the animation encoder;
* the fast frame grab, which decodes a video driver's framebuffer with
  Pillow instead of letting libretro.py convert it a pixel at a time;
* what becomes of a captured clip between the emulator and the channel --
  :func:`picture_hash`, :func:`captured_playback`,
  :func:`trim_repeated_opening` and :func:`shrink_clip`.

The first three meet in retro/emulator.py, which wraps its own methods around
them so a caller with an emulator in hand does not have to reach past it. The
fourth does not and should not: retro/session.py imports those four names
straight from here, because every one of them runs *after* the capture, with
the emulator lock given back, and none of them has a core to ask anything of.

:class:`EmulatorError` lives here rather than next to the emulator because
both halves raise it and this is the half that cannot import the other one.
``retro.emulator`` re-exports the names of this module that the rest of the
cog imports from *there* -- a deliberate subset rather than everything below;
see its ``__all__``, and the test in tests/test_clips.py that holds it to
exactly that list.
"""

import hashlib
import io
import logging
import math
import typing

# Deliberately the same logger as retro/emulator.py, which this was split out
# of: the name is what an operator turns up in a logging config, and moving
# code between files is no reason to invalidate that.
log = logging.getLogger("red.robloach.retro.emulator")


class EmulatorError(RuntimeError):
    """Raised when the emulator cannot be started or run."""


# How many seconds of play one clip shows, and how many frames per second the
# clip itself is encoded at. Sampling every 4th emulated frame is enough to
# read the action and keeps the clip a quarter of the size.
#
# One second is the default because a turn is a round trip: press, wait for
# the clip to encode and upload, look at it, press again. Four seconds of
# footage made every one of those round trips four times as long to watch and
# to record, and almost all of it was the game sitting still after the press
# had already played out. A second shows the press land and its result, which
# is what the next press is decided from.
#
# On the timing: animated WebP stores each frame's duration in *milliseconds*,
# so 15 fps against a 59.73 fps core is 4 emulated frames per clip frame and
# exactly 67ms per frame -- a 1 second clip is 60 emulated frames and 15
# pictures, one per whole step with no tail (see capture_plan), and measures
# 1.005s, which is 0.4% slow and invisible. 20 fps would land on a round 50ms
# and match the emulated time exactly, at about 39% more bytes and 32% more
# encoding time, so 15 stays the default.
#
# Lowering it was measured and rejected. Now that a frame is posted at the
# console's own resolution (see MIN_CLIP_WIDTH) the encode is small enough
# that dropping a third of the pictures buys very little, and it buys it by
# making the animation visibly choppier. One second of real motion, best of
# three on a Raspberry Pi 5, encode time and bytes:
#
#              15 fps (15 pics)   12 fps (12)     10 fps (10)
#   NES         32.5ms / 1,682    24.0ms / 1,400  17.6ms / 1,202
#   SNES        71.4ms / 26,934   55.6ms / 23,428 49.8ms / 20,956
#
# So 10 fps saves 15ms on a NES clip and 22ms on a SNES one, out of the 77ms
# and 128ms a whole clip takes end to end. Not worth a third of the frames.
#
# Those times were measured while capture_plan still opened every clip on
# frame 0, which made each column one picture longer (16, 13 and 11). The
# ragged tail is gone and the counts above are what the plan produces now, so
# the timings are a hair pessimistic and the comparison between the columns --
# which is what chose 15 -- is unaffected.
CLIP_SECONDS = 1.6
CLIP_FPS = 15

# Bounds for the configurable clip length, which is a float: 0.8 is a real
# answer, and at these lengths the difference between 0.8 and 1 is a fifth of
# the turn.
#
# The floor is 0.2s rather than something smaller because of what a clip is
# made of. At 59.73 fps it is 12 emulated frames: three pictures at CLIP_FPS
# (frames 3, 7 and 11), so still an animation, and an input budget of 11
# frames (see input_budget) which is ~184ms of button hold -- well above the
# ~100ms where a game polling its controller a few times a second can miss a
# press entirely. Halve it again and the clip is 6 frames, two pictures and a
# budget of three frames, i.e. a press that may not register at all and a
# "clip" nobody can read.
#
# The ceiling is 5s, and used to be 15 with nothing behind it. Three costs
# grow with the clip -- encode time, the uncompressed working set and the
# turn itself -- and all three are linear in it, so this constant is the only
# thing bounding any of them.
#
# Encode first. Measured on a Raspberry Pi 5 against the real cores, best of
# three, one press end to end (emulate, then encode; the encode is the half
# that runs with the emulator lock released, see encode_clip):
#
#                        pics   emulate   encode    total   native RAM
#   gambatte / uCity, which animates every frame (320x288 posted)
#     1s                   15     48ms     24ms      72ms     1.1 MiB
#     4s                   60    105ms     54ms     160ms     4.0 MiB
#     5s                   75    131ms     64ms     195ms     5.0 MiB
#     15s                 224    366ms    205ms     571ms    14.8 MiB
#   fceumm / nestest with a direction held (293x224 posted)
#     1s                   15     48ms      8ms      57ms     2.6 MiB
#     4s                   60    192ms     24ms     216ms    10.0 MiB
#     5s                   75    243ms     28ms     272ms    12.5 MiB
#     15s                 226    802ms     83ms     885ms    37.1 MiB
#
# (The times were measured while capture_plan opened every clip on frame 0,
# i.e. with one more picture per row than the pics column now says. The tail
# it added was one emulated frame long and the rows are a hair pessimistic
# because of it; nothing about the shape of the trade moves.)
#
# Encode time is linear in pictures past the first clip (which carries a
# fixed few milliseconds of setup): 0.84-0.91ms a picture on the Game Boy and
# 0.37-0.39ms on the NES at every length from 4s up.
#
# Those are the two cheapest consoles here, and they are not what the ceiling
# is for. The expensive case is a Super Nintendo in hi-res, which posts at
# 597x448 (see MIN_CLIP_WIDTH) and which the WEBP_METHOD table below measures
# at 342ms of encode for a one second clip and 1,863ms for a four second one
# at the settings this ships with. At the same per-picture rate 15 seconds is
# 224 pictures and roughly 7 seconds of encode, for one button press, on the
# thread every channel's emulation shares. 5 seconds is 75 pictures and
# roughly 2.3 -- still the slowest thing this cog does, but bounded, and only
# reachable by someone who asked for it.
#
# Second, the working set. A recording holds every picture as an
# uncompressed native-size Pillow image until the encode has finished (see
# CapturedClip.images), so the peak is pictures x frame bytes. 512x448 RGB is
# 688 KiB a picture, which is the "native RAM" column above taken to the
# console that has the biggest frames:
#
#                    1s         5s        15s
#   SNES hi-res     9.8 MiB   49.2 MiB   147.0 MiB
#   Game Boy        1.0 MiB    4.9 MiB    14.8 MiB
#
# 147 MiB of images for one press is not a thing a bot sharing a host should
# be askable for from a chat box.
#
# Third, the turn, which is the same argument that made CLIP_SECONDS one
# second rather than four -- a press is a round trip, and the clip is the
# part the player spends watching. At 15 seconds the watching is fifteen
# times the default and almost all of it is a game that has finished
# reacting. The pacing gate charges the whole of it, too: an edit waits for
# the clip it replaces to have had its complete playing time on screen (see
# MAX_PACE_SECONDS in retro/timing.py), so a full queue of three at 15
# seconds would be three quarters of a minute of drain. The gate used to cap
# a wait at 1.25s, which made a long clip look free and was not -- it was
# paid in footage that was emulated, encoded, uploaded and then replaced
# before anybody saw it. Priced honestly, 15 seconds is not a length a chat
# box should be able to ask for.
#
# 5 seconds still covers the thing the long end was wanted for -- letting a
# cutscene or a long text box play out without pressing anything -- at five
# times the default. :func:`clamp_clip_seconds` is on every path that reads
# the setting, so an installation configured at 15 before this changed is
# clamped down on read rather than needing a migration.
MIN_CLIP_SECONDS = 0.2
MAX_CLIP_SECONDS = 5.0

# The fewest emulated frames a clip may be, whatever it was asked for. At
# CLIP_FPS against a 60 fps core one picture is four frames, so six frames is
# two pictures (emulated frames 4 and -- because the closing frame is always
# photographed, see capture_plan -- 6), which is the least that is still an
# animation, and leaves room for a press plus the aftermath picture
# :func:`input_budget` keeps clear of input.
#
# MIN_CLIP_SECONDS is well clear of it on every console here: 0.2s is 10
# frames even on a 50 fps PAL core, which at a step of 3 is three whole
# pictures plus the 1-frame closing one capture_plan appends -- four in all.
# So this is a floor for a core that reports a strange frame rate, not
# something the settings can reach.
#
# It is applied in clip_frame_count() and nowhere else, which is the honest
# scope of it: it bounds every clip length that came from a setting, and
# nothing else. record_frames() clamps what it is handed to max(1, frames)
# only. This used to claim to be "a floor for direct callers of record()" too,
# which was wrong twice over -- record() has no production caller left (see
# retro/session.py, which captures and encodes in two halves so the encode can
# run with the emulator lock given back), and a direct caller of it would
# bypass this floor anyway.
MIN_CLIP_FRAMES = 6

# -- The seam: where one clip stops and the next one starts -------------------
#
# A picture is taken *after* an emulated frame, never before one, so the
# picture at index ``i`` is the game after ``i + 1`` frames and the last
# picture of a clip is the game after all ``frames`` of them (see
# :func:`capture_plan`, which always photographs the closing frame). The next
# clip picks the console up on the very next frame. **The emulation is
# therefore one unbroken run, every time, on every console**: press, clip,
# press, clip covers frames 1..N, N+1..2N, 2N+1..3N with nothing emulated
# twice, nothing skipped, and no way for the console to get ahead of what has
# been posted. The still picture left in the channel is the state the next
# clip starts from, exactly.
#
# The *pictures* are a cadence laid over that run, one every ``step`` frames,
# and the cadence does not break at a clip boundary either: a 60 frame Game
# Boy clip photographs absolute frames 4, 8 ... 60 and the next one 64, 68 ...
# 120. Four frames between every pair of pictures, including the pair that
# straddles the seam. (It used to be 1, 5 ... 57, 60 then 61, 65 ..., so the
# gaps around a boundary went 3, 1, 4 -- a stutter built into the arithmetic,
# on top of the one the opening picture caused. See capture_plan.)
#
# That is the contract, it is what ``[p]retro``'s Wait button always did, and
# it is worth stating in one place because two of the things that used to live
# here broke it.
#
# **The pre-roll, and why it is gone.** A clip that opened with a press used to
# run the press out *unphotographed* -- up to a quarter of a second of it --
# until the picture stopped being the one the previous clip had left standing
# in the channel, and only then start recording. It was written for a real
# report ("when I click the button, the clip seems to replay a bit from the
# previous clip"), because one frame after a button goes down a game that was
# sitting still is still sitting still, so the opening picture was the closing
# picture over again.
#
# It did not fix that report, and it cost the seam to not fix it. Measured on
# this Raspberry Pi 5 against the real cores and ROMs, four consecutive one
# second clips each, default 160ms hold, the button held from frame 0 of every
# clip -- emulated frames between the last picture of one clip and the first
# picture of the next ("seam"), and whether that first picture is byte
# identical to the last one ("again?"):
#
#                                    with the pre-roll     without it
#   core / ROM              button    seam      again?    seam    again?
#   gambatte / uCity         down     1,1,16    n,n,y     1,1,1   n,n,y
#   gambatte / Libbet        down    16,1,16    y,n,y     1,1,1   y,y,y
#   fceumm / nestest         start   16,16,16   y,y,y     1,1,1   y,y,y
#   fceumm / nestest         down     2,2,2     n,n,n     1,1,1   y,y,y
#   gambatte / dmg-acid2     a       16,16,16   y,y,y     1,1,1   y,y,y
#   ...any of the above, with no press at all   1,1,1     1,1,1
#
# The seam was ``1 + the frames the pre-roll used``, exactly, in every row.
# And wherever the screen was *static* -- a menu, an overworld, a paused game,
# which is most of what this cog is actually played on -- the pre-roll ran its
# whole 15 frame bound, found nothing, opened the clip on the repeated picture
# anyway, and charged a quarter of a second of game time (251ms on a Game Boy)
# per press for it. That
# is the report, still, with the fix that was supposed to answer it switched
# on: "the new clips still seem to start right before the previous clip
# ended".
#
# So the pre-roll is removed rather than retuned. No bound could have saved it:
# the only way to escape a repeated opening picture is to skip forward until
# the picture changes, and on a screen that never changes that is either a
# jump (what it did) or an unbounded one (worse).
#
# **Sampling the end of each span, and why that is not the pre-roll again.**
# Removing the pre-roll left the report standing on most games, because
# :func:`capture_plan` still opened every clip on frame 0 -- the one frame on
# which, by construction, nothing can have happened yet. The press goes down
# before frame 0 and the shutter fell one frame later. Measured here as the
# first emulated frame whose picture differs at all, button held from frame 0:
# gambatte/uCity 1, fceumm/nestest 2, snes9x 4, mgba 11. So on everything but
# a game that was already animating, the opening picture was the closing
# picture of the previous clip, byte for byte, held for a whole step.
#
# capture_plan now photographs each span at its *end* instead, which gives the
# console ``step`` frames -- 67ms at CLIP_FPS -- to answer the button before
# the first picture is taken. This costs no game time and skips no frame:
# frames 0..step-2 are still emulated and are still counted in the first
# picture's duration. That is the difference from the pre-roll, which paid for
# its clean opening picture in skipped console frames and blew the seam open.
#
# Measured on this Raspberry Pi 5, one second clips, default 160ms hold, after
# a first press so the screen is where a *second* press finds it -- opening
# pictures that are the held one again, out of the sixteen the old plan took
# and the fifteen this one does:
#
#   fceumm / nestest      down     1 of 16  ->  0 of 15   the reported case
#   gambatte / Libbet     start    1 of 16  ->  0 of 15   answers on frame 3
#   gambatte / uCity      down     0 of 16  ->  0 of 15   already animating
#   fceumm / nestest      start   16 of 16  -> 15 of 15   ignores the button
#   gambatte / Libbet     down    16 of 16  -> 15 of 15   ignores the button
#   gambatte / dmg-acid2  a       16 of 16  -> 15 of 15   never moves at all
#
# The bottom three are the honest reading and must stay that way: the game has
# not moved, and the clip says so rather than skipping forward looking for a
# change it will never find. The encoder folds that run of identical pictures
# into one stored frame with their durations added together (see
# :func:`encode_animation`), so it is a held picture and not a stutter, and a
# clip of a static screen is still a full length clip -- not the 17ms flash
# that the *trim* of leading duplicates, tried and rejected before the
# pre-roll, turned it into.
#
# A core slower than ``step`` can still open on a repeated picture: mgba's 11
# frames is nearly three pictures' worth, so a GBA clip may hold its opening
# picture once or twice before the game answers, and so can any console on a
# game that takes its time (a commercial RPG opening a text box).
#
# **That last case is where the trim came back, and where it stops.** See
# :func:`trim_repeated_opening`: an opening picture byte-identical to the
# still the previous clip left in the channel is the viewer looking at the
# same frame twice, so it is dropped along with its duration -- but only
# while there is a picture after it that is genuinely new, and never at all
# on the frozen screen above. The rejected version had no such exemption: it
# trimmed a static clip down to the one picture it was obliged to keep and
# played a 1005ms clip as a 17ms flash. The three bottom rows of the table
# above are exactly the input that broke it and are exactly what it now
# leaves alone.
#
# The trim is also not a substitute for sampling the end of each span, and
# does not make that arithmetic a lever again: it drops *playback*, never
# emulation. Every frame of the window is still run, in order, exactly once,
# and the clip still ends on the window's final frame, so the seam is
# untouched by it.
#
# **The frame rate is not a lever on any of this**, which is the first thing
# that was tried. :func:`capture_plan` photographs the final frame whatever
# the cadence is, so the emulation is unbroken at every CLIP_FPS -- measured
# at 10, 15, 20 and 60 against all five rows above. All CLIP_FPS changes is
# how many pictures fill a clip and, with them, how many frames of reaction
# time the opening picture is given: a higher rate is a sharper animation and
# a slightly earlier shutter, which is a trade in the wrong direction on a
# slow core and the reason 15 is not raised to answer mgba.

# Animated WebP, encoded losslessly, is the one format a clip is ever posted
# in, and GIF is not worth reintroducing as an alternative: measured on a 4
# second clip, WebP is 24.4 KiB against a 53.2 KiB GIF on a moving Game Boy
# screen and 248 KiB against 998 KiB on the SNES, *and* pixel-exact rather
# than quantized down to 64 colours. It costs 0.15s more to encode on the
# Game Boy and 1.3s on the SNES, which is the price of being exact. GIF also
# stores frame durations in centiseconds, so it cannot hold the 67ms a frame
# of a 15 fps clip lasts (see CLIP_FPS) without playing ~4.5% slow.
CLIP_EXTENSION = ".webp"

# How hard libwebp is told to work. These are not exposed as settings: they
# are a speed/size trade with one right answer, and the answer is measured
# rather than guessed. Every combination below is *lossless*, so none of this
# costs a single pixel of fidelity.
#
# Measured on a Raspberry Pi 5, three kinds of real content at three clip
# lengths, best of three runs each (bytes / encode ms):
#
#                       method=0              method=1
#                    min=T      min=F      min=T      min=F
#   Game Boy, mostly still (uCity, 2 distinct pictures)
#     0.5s        1140/10     1140/7      588/12      588/8
#     1s          1140/16     1140/12     588/17      588/10
#     4s          1594/50     1650/31    1016/52     1056/42
#   Game Boy, real motion (an animated title screen, every picture distinct)
#     0.5s      10128/32    11218/19    5380/55     6408/33
#     1s        15448/52    19538/40    9550/110   11248/79
#     4s        30892/133   40176/132  21552/232   25058/177
#   Super Nintendo, rotozoom with a direction held (597x448, all distinct)
#     0.5s      19290/129   27536/93   14870/248   22276/143
#     1s        40012/251   57750/181  31012/477   47232/342
#     4s       219540/1231 303988/907 172004/2313 253682/1863
#
# minimize_size is switched off. It costs 30-40% more encode time on every
# clip and buys nothing where bytes could ever matter:
#
#   * on a still screen it saves 0% (the encoder has already merged the
#     identical pictures into one);
#   * on real motion it saves 15-34%, of a file that is 6-47 KiB at the
#     default clip length -- under 1% of the 8 MiB this cog assumes it may
#     attach;
#   * on the pathological case, 240 frames of pure 4x4 noise, it saves
#     *0.0%* (12.59 MiB either way) and still costs 4.3 seconds. The one
#     input big enough to be rejected by Discord is the one input
#     minimize_size cannot shrink, so it is not what keeps clips postable --
#     `Retro._send_clip` handling an over-limit attachment is.
#
# That is also why there is no "minimize_size above N seconds" rule: the
# longer clips are the ones whose bytes are least compressible, so a
# threshold would spend the most time in the case with the least to gain.
#
# method stays at 1. On a Game Boy -- the console this cog is played on most,
# and the only one whose frames are small -- method=1 is both *smaller* and
# *faster* than method=0 on a still screen, and 38-43% smaller for 2x the
# time on a moving one. method=0 is only a clear time win on large busy
# frames (the SNES row: 181ms against 342ms at 1s) and it pays 22% more bytes
# for it on every clip from every console. method>=5 was measured earlier at
# 20-370x the time for no measurable saving, and method=6 takes minutes.
#
# A per-console or per-frame-size method was measured once the frames got
# smaller (see MIN_CLIP_WIDTH) and rejected: shrinking the picture took the
# absolute cost of method=1 out of the range where the trade was interesting.
# One second of real motion at the resolutions now posted:
#
#                        method=0            method=1
#   NES     293x224   18.8ms /  6,362    31.0ms /  1,682
#   SNES    299x224   69.4ms / 74,390   117.2ms / 39,780
#
# method=1 is 3.8x smaller on the NES for 12ms and 47% smaller on the SNES
# for 48ms. It was the 195ms the 2x upscale cost that made method=0 look
# attractive on a SNES clip, and that upscale is gone.
#
# quality is a no-op here and is left at 100 for clarity: in lossless mode
# libwebp reads it as an effort dial, and dropping it to 75 or 50 produced
# byte-identical Game Boy clips and *larger* SNES ones (45,662 against 40,012
# at method=0) for no useful time saving.
WEBP_METHOD = 1
WEBP_MINIMIZE_SIZE = False

# -- Grabbing a frame ---------------------------------------------------------
#
# libretro.py's ArrayVideoDriver.screenshot() converts the core's native
# framebuffer into RGBA in a *per-pixel Python loop*: 23,040 iterations for a
# 160x144 Game Boy frame, 21ms of the ~55ms a captured picture used to cost on
# a Raspberry Pi 5. A one second clip is fifteen pictures, so that loop was
# 41% of the whole recording.
#
# Pillow can do exactly the same conversion in C, because every pixel format
# libretro defines is one Pillow already has a raw decoder for. Decoding the
# driver's buffer in place -- with the driver's own pitch as the stride, so
# the padding cores leave at the end of each row is skipped rather than
# copied -- is ~100x faster (0.17ms against 21ms on gambatte) and, with the
# lookup table below, byte-for-byte identical to what screenshot() returns.
#
# This reaches into ArrayVideoDriver's private attributes, which is a hazard:
# libretro.py is free to rename any of them. Every access is therefore
# guarded and the official screenshot() is still there as the fallback, so a
# libretro.py that has moved on gets slow rather than broken. The
# pixel-identity tests in tests/test_emulator.py are what would notice.

#: libretro pixel format -> the Pillow raw decoder that reads it. libretro's
#: names describe the channel order in a little-endian *word*, Pillow's
#: describe it in memory, which is why they look reversed: RGB565's low byte
#: holds blue, so in byte order it is "BGR;16".
FAST_RAW_MODES = {
    "RGB565": "BGR;16",
    "XRGB8888": "BGRX",
    "RGB1555": "BGR;15",
}

#: Rotation -> the Pillow transpose that reproduces libretro.py's own
#: rotation of the same name, or None when no transpose is needed.
#:
#: **Rotation.NINETY is deliberately absent and must stay absent.**
#: libretro.py 0.6.0 and 0.11.1 alike compute its starting offset as
#: ``(width - 4) * height * 4`` where a 90 degree rotation needs
#: ``(width - 1) * ...``, so the rows come out cyclically shifted by three
#: and the three that wrap round overwrite the bottom of the picture. There
#: is therefore no correct path for it at all -- the official screenshot() is
#: the broken one -- and silently fixing it here would make the fast and slow
#: grabs of the same frame disagree. So the fast path stands down and the
#: frame goes the slow way. No console in systems.py asks for a rotation (an
#: emulator test holds them to it), so this is a guard against a future core.
#:
#: ONE_EIGHTY and TWO_SEVENTY are correct upstream and are proved
#: byte-identical to it (see tests/test_frame_grab.py).
FAST_ROTATIONS = {
    "NONE": None,
    "ONE_EIGHTY": "ROTATE_180",
    "TWO_SEVENTY": "ROTATE_270",
}


def _channel_expansion_table(bits: int) -> list:
    """
    One channel's 8-bit values, remapped from Pillow's rounding to libretro's.

    A 5- or 6-bit channel has to be stretched to 8 bits, and the two
    implementations disagree by a hair: Pillow scales (``c * 255 // hi``)
    while libretro.py replicates the high bits (``c << (8 - bits) | c >> ...``).
    On a 5-bit channel that is a difference of at most 1 on 21 of the 32
    possible values -- invisible, but not *identical*. Identical is worth
    having because :func:`fast_frame_image` stands down to ``screenshot()``
    for whole classes of frame, so both paths can be used within one session
    and their pictures must not differ at all.

    Only the values a decoded channel can actually hold are remapped; the rest
    of the table is the identity, so applying it to a channel that was already
    8 bits would do nothing.
    """
    high = (1 << bits) - 1
    table = list(range(256))
    for value in range(high + 1):
        table[value * 255 // high] = (value << (8 - bits)) | (value >> (2 * bits - 8))
    return table


#: pixel format -> a 768 entry Image.point() table (R, then G, then B), or
#: None for a format that needs no correction. XRGB8888 is already 8 bits per
#: channel, so Pillow's decoder copies the bytes through untouched.
FAST_POINT_TABLES = {
    "RGB565": (
        _channel_expansion_table(5) + _channel_expansion_table(6) + _channel_expansion_table(5)
    ),
    "RGB1555": _channel_expansion_table(5) * 3,
    "XRGB8888": None,
}

#: How many distinct reasons to remember having logged. Two of the reasons
#: below interpolate the frame geometry the *core* chose, so a core that
#: changes geometry mid-game can mint new strings indefinitely -- and this is
#: a module-level set in a process that runs for months.
MAX_SLOW_GRAB_REASONS = 64

#: Reasons the fast grab has already been logged as unavailable, so a core
#: that cannot use it says so once instead of once per frame (fifteen times a
#: clip, several clips a minute). Bounded by MAX_SLOW_GRAB_REASONS.
_SLOW_GRAB_LOGGED: set = set()


def _note_slow_frame_grab(reason: str) -> None:
    """Log, once per reason per process, that the fast frame grab stood down."""
    if reason not in _SLOW_GRAB_LOGGED:
        if len(_SLOW_GRAB_LOGGED) >= MAX_SLOW_GRAB_REASONS:
            # Something is generating reasons rather than hitting one, so
            # start again rather than growing. The worst this costs is that a
            # reason already reported is reported a second time.
            _SLOW_GRAB_LOGGED.clear()
        _SLOW_GRAB_LOGGED.add(reason)
        log.debug(
            "Reading the video driver's framebuffer directly is not possible (%s); "
            "falling back to libretro.py's own screenshot(), which is slower.",
            reason,
        )


def _frame_dimensions(driver) -> typing.Optional[typing.Tuple[int, int, int]]:
    """
    ``(width, height, pitch)`` of the driver's last frame, or None.

    libretro.py <= 0.6.x keeps these as three attributes; 0.7+ replaced them
    with a single ``_frame_dims`` namedtuple. Both are read here so the fast
    path applies on either, and anything else falls back.
    """
    dims = getattr(driver, "_frame_dims", None)
    if dims is not None:
        values = (
            getattr(dims, "width", None),
            getattr(dims, "height", None),
            getattr(dims, "pitch", None),
        )
    else:
        values = (
            getattr(driver, "_last_width", None),
            getattr(driver, "_last_height", None),
            getattr(driver, "_last_pitch", None),
        )
    if not all(isinstance(value, int) for value in values):
        # Before the first video refresh these are all None, which is the one
        # case that is completely normal and not worth a log line.
        return None
    if not all(value > 0 for value in values):
        return None
    return typing.cast(typing.Tuple[int, int, int], values)


def fast_frame_image(driver, Image):
    """
    A video driver's current frame as an RGB image, or None to use screenshot().

    None means "nothing here is wrong, but this frame is not one we know how
    to read": a driver that is not an ArrayVideoDriver, a pixel format or
    rotation not in the tables above, a framebuffer shorter than the
    dimensions claim, or a libretro.py that has renamed an attribute. Every
    one of those is a fallback rather than an error.
    """
    frame = getattr(driver, "_frame", None)
    if frame is None:
        return None
    dimensions = _frame_dimensions(driver)
    if dimensions is None:
        return None
    width, height, pitch = dimensions

    pixel_format = getattr(driver, "_pixel_format", None)
    raw_mode = FAST_RAW_MODES.get(getattr(pixel_format, "name", None))
    if raw_mode is None:
        _note_slow_frame_grab(f"pixel format {getattr(pixel_format, 'name', pixel_format)!r}")
        return None
    if pitch < width * getattr(pixel_format, "bytes_per_pixel", 0):
        _note_slow_frame_grab(f"a pitch of {pitch} is too small for {width} pixels")
        return None

    rotation = getattr(driver, "_rotation", None)
    rotation_name = getattr(rotation, "name", None)
    if rotation_name not in FAST_ROTATIONS:
        _note_slow_frame_grab(f"rotation {rotation_name or rotation!r}")
        return None
    transpose = FAST_ROTATIONS[rotation_name]

    # A memoryview rather than bytes(frame[:n]): the array slice would copy
    # the buffer and bytes() would copy it again, and Pillow's raw decoder is
    # happy to read the driver's own memory. 0.17ms -> 0.05ms on a NES frame.
    # It is released before returning: ArrayVideoDriver replaces its array
    # rather than resizing it, so an exported view cannot actually block a
    # refresh, but a view on someone else's buffer is not a thing to leave
    # lying around.
    buffer = None
    try:
        buffer = memoryview(frame)
        if buffer.itemsize != 1:
            _note_slow_frame_grab(f"a framebuffer of {buffer.itemsize}-byte items")
            return None
        wanted = pitch * height
        if buffer.nbytes < wanted:
            _note_slow_frame_grab(f"a {buffer.nbytes} byte framebuffer where {wanted} was needed")
            return None
        image = Image.frombuffer("RGB", (width, height), buffer[:wanted], "raw", raw_mode, pitch, 1)
        table = FAST_POINT_TABLES[pixel_format.name]
        if table is not None:
            # A C loop over the whole image, ~0.02ms, and what makes this
            # exactly equal to screenshot() rather than merely equivalent.
            image = image.point(table)
        if transpose is not None:
            image = image.transpose(getattr(Image.Transpose, transpose))
        return image
    except Exception as exc:  # a Pillow without one of these raw decoders
        _note_slow_frame_grab(f"Pillow could not decode {raw_mode!r} ({exc})")
        return None
    finally:
        if buffer is not None:
            try:
                buffer.release()
            except BufferError:  # something is still holding a slice of it
                pass


def fast_frame_size(driver):
    """
    A video driver's frame size, without converting a single pixel.

    ``output_size()`` only ever wanted the height, and paid for a full
    screenshot() to get it -- which is why recording fifteen pictures used to
    convert sixteen frames. The width and height are swapped for a sideways
    rotation, exactly as screenshot() does it.
    """
    dimensions = _frame_dimensions(driver)
    if dimensions is None:
        return None
    width, height, _pitch = dimensions
    rotation = getattr(driver, "_rotation", None)
    rotation_name = getattr(rotation, "name", None)
    if rotation_name in ("NINETY", "TWO_SEVENTY"):
        # Sideways: the picture is as tall as the frame is wide. This covers
        # NINETY even though fast_frame_image does not, because the *size* of
        # a 90 degree rotation is right even where libretro.py's pixels are
        # not.
        return height, width
    if rotation_name in ("NONE", "ONE_EIGHTY"):
        return width, height
    return None

# -- Clip arithmetic ----------------------------------------------------------
#
# Seconds in, frames out. These are plain functions of a frame rate rather
# than methods so the view can lay a press schedule out before a core has
# been loaded (to decide whether to draw the repeat button at all, and what
# number to put on it) and so the arithmetic can be tested without one.
# RetroEmulator's methods of the same names (retro/emulator.py) are thin
# wrappers that pass the core's own fps.


def frame_count(fps: float, seconds: float) -> int:
    """How many emulated frames last roughly this long, at least one."""
    return max(1, round(float(fps) * float(seconds)))


def clip_frame_count(fps: float, seconds: float) -> int:
    """
    How many emulated frames one clip of this length covers.

    Never fewer than MIN_CLIP_FRAMES, so a clip is always an animation with
    room for a press in it.
    """
    return max(MIN_CLIP_FRAMES, frame_count(fps, seconds))


def capture_step(fps: float, clip_fps: int = CLIP_FPS) -> int:
    """
    How many emulated frames one picture of the clip covers.

    4 for a 15 fps clip off a 59.73 fps Game Boy. Only every ``step``-th
    emulated frame is captured, which is what makes the clip a quarter of the
    size for no loss of readability.
    """
    rate = max(1, min(round(float(fps)), int(clip_fps)))
    return max(1, round(float(fps) / rate))


def capture_plan(
    frames: int, step: int
) -> typing.List[typing.Tuple[int, int]]:
    """
    Which emulated frames of a clip are photographed, and for how long each.

    Returns ``[(frame index, emulated frames that picture stands for), ...]``,
    oldest first, where the index is the 0-based frame of the recording --
    exactly what ``RetroEmulator.record_frames`` counts with. The picture taken
    on index ``i`` shows the game after ``i + 1`` emulated frames and stands
    for the run of frames *ending* on it, so the durations always add up to
    ``frames``: the clip this plans plays for exactly as long as it emulated,
    with nothing dropped off either end. (The one thing that may drop pictures
    afterwards is :func:`trim_repeated_opening`, and it only ever drops an
    opening the viewer is already looking at.)

    **Each span is photographed at its end, not its start.** A 60 frame Game
    Boy clip at ``step`` 4 is frames 3, 7, 11 ... 59 -- fifteen pictures, every
    one of them worth exactly four emulated frames. It used to be 0, 4, 8 ...
    56, 59: sixteen pictures with a ragged ``3, 1`` tail, and an opening
    picture taken after a single emulated frame.

    That one frame was the whole of a reported stutter. A press is scheduled
    on frame 0 (see ``timing.press_plan``), and one frame after a button goes
    down almost nothing has happened yet -- measured as the first emulated
    frame whose picture differs at all, with the button held from frame 0:

        gambatte / uCity      down    1     (it animates every frame anyway)
        fceumm / nestest      down    2
        snes9x / rotozoom     a       4
        mgba / GBA homebrew   a      11

    So on everything but a game that is already moving, the picture taken on
    frame 0 was byte-identical to the one the previous clip had left standing
    in the channel, and the clip opened by showing it again for a whole step of
    playback. Sampling at the *end* of the span gives the console ``step``
    frames -- 67ms at CLIP_FPS -- to answer the button before the shutter, which
    is enough for every core above but the Game Boy Advance, where one repeated
    opening picture is still possible and is the game's own latency being told
    honestly. Nothing is skipped to achieve this: frames 0, 1 and 2 are still
    emulated, and still counted in the first picture's duration.

    **The last frame is always photographed**, whatever ``step`` is -- appended
    when it is not already on the cadence -- because the picture the clip
    finishes on, and holds (clips are encoded with ``loop=1``), is the exact
    state the *next* clip carries on from. Without it the clip stopped on the
    last frame that happened to fall on the cadence while the frames after it
    were emulated but never shown, so the still picture sitting in the channel
    between presses was up to ``step - 1`` frames behind the console. That is
    the seam, it does not depend on ``step``, and it is why the clip's frame
    rate is not a lever on any of this -- see the seam block above.

    The timing is therefore uniform except for that appended tail: 60 frames at
    ``step`` 4 is fifteen 4-frame pictures and no tail at all, and 30 frames is
    ``4,4,4,4,4,4,4,2`` -- seven whole pictures and a 2-frame one on frame 29.
    Nothing is appended when ``frames`` is a whole multiple of ``step``.

    Short windows degrade sanely rather than specially: with ``frames`` below
    ``step`` the cadence yields nothing at all and the clip is the single
    closing picture, standing for every frame there was (``frames=2``,
    ``step=4`` is ``[(1, 2)]``).
    """
    frames = max(1, int(frames))
    step = max(1, int(step))
    indices = list(range(step - 1, frames, step))
    if not indices or indices[-1] != frames - 1:
        indices.append(frames - 1)
    # Each picture stands for the frames between the previous shutter and its
    # own, so the first one covers frame 0 up to and including itself -- which
    # is what makes the durations tile the window with no hole and no overlap.
    previous = [-1] + indices[:-1]
    return [
        (index, index - earlier)
        for index, earlier in zip(indices, previous, strict=True)
    ]


def clip_plan(
    fps: float, frames: int, clip_fps: int = CLIP_FPS
) -> typing.List[typing.Tuple[int, int]]:
    """
    :func:`capture_plan` in milliseconds: which frames, shown for how long.

    ``[(frame index, that picture's duration in ms), ...]``, oldest first --
    exactly the durations ``RetroEmulator.record_frames`` captures with, and
    therefore exactly what ends up in the clip's ANMF chunks. A picture
    stands for the ``covered`` emulated frames ending on it and is shown for
    as long as those frames took to emulate, which is what makes the clip play
    for as long as the window it photographed (see CLIP_FPS for the 0.4% the
    millisecond rounding costs). A 60 frame Game Boy clip is fifteen 67ms
    pictures and nothing else.

    The floor of 1ms is the encoder's: WebP reads a duration of 0 as "as fast
    as the decoder can manage". It is applied here so that what this returns
    is what really gets written.

    ``fps`` is clamped to at least 1, which is what every other function here
    does with a frame rate it has to divide by.
    """
    rate = max(1.0, float(fps))
    step = capture_step(rate, clip_fps)
    return [
        (index, max(1, round(1000 * covered / rate)))
        for index, covered in capture_plan(frames, step)
    ]


def playback_seconds(fps: float, frames: int, clip_fps: int = CLIP_FPS) -> float:
    """
    How long the clip of a window this long plays for, in seconds.

    The sum of :func:`clip_plan`'s durations, i.e. the clip's real playing
    time rather than the nominal ``frames / fps``: a 60 frame Game Boy clip
    emulates 1.0046 seconds and plays for 1.005, because each picture's
    duration is a whole number of milliseconds.

    This is what the message edits are paced against -- a clip is not
    replaced until it has had its playing time on screen -- which is why it
    is worth being the *encoded* duration rather than an approximation of it.
    See MAX_PACE_SECONDS in retro/timing.py.

    It measures a window, not a clip, and stays that way on purpose: it has
    to be answerable before there is a clip to read. A clip that went out
    whole plays for exactly this long; one whose opening pictures were
    dropped as already-on-screen plays for this *minus* the durations that
    went with them, and that figure is :func:`captured_playback` of the clip
    that is really being posted. See :func:`trim_repeated_opening`.
    """
    return sum(duration for _, duration in clip_plan(fps, frames, clip_fps)) / 1000.0


def input_budget(fps: float, frames: int, clip_fps: int = CLIP_FPS) -> int:
    """
    The last frame of a clip that a button may still be released on.

    Everything scheduled into a clip has to be *up* by this frame, because
    the picture captured on it is the last one the clip has that is worth a
    whole step of playback, and a clip whose closing pictures are still
    mid-press does not show the player what their press did. Only every
    ``capture_step``-th frame is captured, so this is the last frame on that
    cadence, not simply ``frames - 1``: :func:`capture_plan` may append a
    closing picture worth as little as one emulated frame, and a release seen
    only there is a release that flashes past in 17ms.

    The cadence is ``step - 1, 2 * step - 1, ...`` (see :func:`capture_plan`,
    which photographs the *end* of each span), so the last frame on it is
    ``(frames // step) * step - 1`` -- 59 of a 60 frame Game Boy clip, 27 of a
    30 frame one, 235 of the 239 a four second clip runs. It used to be one
    step earlier in the phase, because the cadence used to start on frame 0;
    the guarantee underneath is unchanged, and so is its worst case.

    That guarantee: frames ``budget`` through ``frames - 1`` are clear of
    input, which is ``frames % step + 1`` emulated frames -- between one and
    ``step`` of them -- and the picture taken *on* the budget is the first one
    that shows the release. It is photographed by definition, and the appended
    closing picture (when there is one) comes after it, so the aftermath is
    always at least one whole picture and sometimes two. One emulated frame is
    not enough for most games to have *drawn* the release -- see the latency
    table in :func:`capture_plan` -- so this is a floor on where input may
    stop, not a claim about pixels.

    **One aftermath picture, and why it is not a dial.** What is being bought
    is that the last picture worth a whole step of playback shows the game
    *after* the press rather than still under it, and one picture on the
    capture cadence is the whole of what that takes. It is a visible picture
    rather than an invisible frame precisely because the budget frame is
    photographed by definition and the appended closing picture comes after
    it. This spent a while as a ``MIN_AFTERMATH_FRAMES = 1`` constant, read
    here as ``reserved = max(1, int(MIN_AFTERMATH_FRAMES)) - 1`` -- which is
    always ``0``, so the formula the paragraph above quotes was already the
    unconditional answer. Nothing ever varied the constant and no test
    parametrised it, so it was a dial with one value and a line of arithmetic
    that could only ever evaluate to zero. Reserving a *second* picture would
    cost a whole step of every clip -- a fifteenth of a second at CLIP_FPS,
    and a fifth of a 0.2s clip -- to say something the closing picture already
    says.

    At four seconds this is 235 of 239 frames and no schedule ever came near
    it. At a fifth of a second it is 11 of 12, and it is what stops a 400ms
    hold, or the repeat button's three taps, from running off the end of the
    recording.
    """
    frames = max(1, int(frames))
    step = capture_step(fps, clip_fps)
    return max(1, (frames // step) * step - 1)


# -- How big the posted picture is -------------------------------------------
#
# A frame is drawn at a whole-number multiple of the console's own height and
# the width follows from the aspect ratio the core reports, so a NES frame
# comes out 4:3-ish instead of tall and narrow and the resize stays NEAREST
# (pixel art must never be smoothed). The only question is the multiple, and
# it used to be a flat 2 for anything up to 256 pixels tall.
#
# That was wasted work on every console bigger than a handheld. Discord scales
# an attached image down to the message column, so a 597x448 SNES clip is
# shrunk again in the client while costing ~4x the encode of a native-sized
# one. Measured on a Raspberry Pi 5, one second of real motion per console,
# best of three (a 1s clip is 60 emulated frames and 15 pictures):
#
#                     pixels     emulate   Pillow   encode    total    bytes
#   Game Boy   1x    160x144      20.7ms    6.4ms    6.9ms   31.6ms    3,576
#              2x    320x288      20.7ms    6.4ms   21.2ms   48.3ms    3,962
#   NES        1x    293x224      41.1ms    3.7ms   32.5ms   77.2ms    1,682
#              2x    585x448      41.1ms    8.9ms  124.9ms  174.9ms    1,920
#   SNES       1x    299x224      47.6ms    9.1ms   71.4ms  128.1ms   26,934
#              2x    597x448      47.6ms   16.6ms  201.5ms  265.7ms   33,482
#   Genesis    1x    293x224      43.6ms    -        23.1ms       -   12,700
#              2x    585x448      51.0ms    -        68.2ms       -   16,440
#   Master Sys 1x    293x192      29.4ms    -         6.4ms       -    1,554
#              2x    585x384      34.7ms    -        28.8ms       -    1,986
#
# So doubling a TV console costs 2.3-4x the encode and *more* bytes, for a
# picture Discord shrinks anyway: dropping to 1x takes a NES clip from 175ms
# to 77ms and a SNES clip from 266ms to 128ms, both roughly halved end to
# end. The Game Boy is the opposite case and genuinely needs the double --
# 160x144 is not readable on a phone -- and it costs 17ms there.
#
# Hence a rule in terms of the *posted* width rather than a per-core table:
# double (and double again) only while the picture would be narrower than
# MIN_CLIP_WIDTH, and never at all once it is as wide as the frame itself.
#
# MIN_CLIP_WIDTH has to sit in (240, 293] to say what the measurements say:
# above 240 so the Game Boy (160 wide at 1x) and the Game Boy Advance (240)
# still double, and at or below 293 so the NES does not. 280 is the middle of
# that window. The consoles land at:
#
#   Game Boy        160x144 -> 320x288     (2x, unchanged, and pinned by a test)
#   Game Boy Adv.   240x160 -> 480x320     (2x, unchanged)
#   NES             256x224 -> 293x224     (1x, was 585x448)
#   Super Nintendo  256x224 -> 299x224     (1x, was 597x448)
#   ...in hi-res    512x448 -> 597x448     (1x, unchanged)
#   Genesis         256x224 -> 293x224     (1x, was 585x448)
#   Master System   256x192 -> 293x192     (1x, was 585x384)
#
# Every row above is a frame size and aspect ratio read off the real core.
# Three cases follow from the same rule rather than from a measurement,
# because no freely-redistributable ROM was to hand for them: a
# 320-pixel-wide Genesis mode (320x224 at the 1.306 the core reports) doubles
# to 585x448, and the Neo Geo Pocket (160x152) and PC Engine (256x232) should
# land at roughly 320x304 and 303x232. Worth re-measuring the day somebody
# plays one.
#
# 293-303 pixels is a little under the 320-400 a message column would ideally
# be filled with, and there is nothing in between to pick: the next multiple
# is 585, because the height multiple is a whole number and the width follows
# from a fixed aspect ratio. Thirty pixels of width is not worth 100-200ms of
# every button press, so the narrower one wins.
#
# One knock-on worth knowing about: the old cutoff happened to give a SNES
# the same 597x448 in both its resolutions, and now lo-res is 299x224 and
# hi-res 597x448. A game that switches mid-session therefore posts clips of
# two different sizes, one press to the next, which costs nothing now that a
# clip is only ever encoded and posted on its own. Making them agree would
# mean either doubling every SNES clip again or throwing away half the
# columns of a hi-res one.
#
# The second condition -- never narrower than the frame -- is what stops the
# aspect correction from *losing* pixels. A Genesis game in its 320-pixel
# mode would be 293 wide at 1x, which with NEAREST means dropping 27 columns
# of somebody's picture, so it doubles instead. Widening 256 to 293 only
# repeats columns, which is the ordinary cost of a non-square pixel.
#
#: The narrowest a clip is posted at, before the frame's own width has a say.
MIN_CLIP_WIDTH = 280

#: The most a frame is ever enlarged. Nothing here reaches it -- the widest
#: thing needing two is the Game Boy Advance -- so it is a backstop against a
#: core reporting a tiny frame or a nonsense aspect ratio, which would
#: otherwise have this multiplying until the width cleared MIN_CLIP_WIDTH.
MAX_CLIP_SCALE = 2

#: The widest and narrowest width:height ratio believed from a core. Real
#: consoles sit between a rotated arcade monitor (3:4, 0.75) and the Virtual
#: Boy (384x224, ~1.71); a quarter to eight leaves room for anything odder
#: while still refusing the ratio that asks Pillow for a picture a hundred
#: billion pixels wide. Outside it, or not finite, the frame's own shape wins.
ASPECT_RANGE = (0.25, 8.0)


def clip_scale(
    frame_width: int,
    frame_height: int,
    aspect: float,
    max_scale: int = MAX_CLIP_SCALE,
) -> int:
    """
    How many times over to draw a frame of this size, 1 or more.

    The smallest whole number that makes the picture at least
    MIN_CLIP_WIDTH wide *and* at least as wide as the frame itself, capped at
    ``max_scale``. See the block above for the measurements behind both
    conditions. ``max_scale`` of 1 means "native", which is what the
    screenshot helpers in the tests ask for.

    The frame size and the aspect ratio are trusted as given: positive, and a
    ratio that means something. :func:`clip_size` is where a geometry read off
    a core is made sane -- clamped to at least 1x1, and a ratio that is not
    finite or not plausible replaced by the frame's own shape -- and it is the only production
    caller there is, so normalising a second time in here was three lines
    doing nothing twice. Worse, because clip_size passes the *already
    normalised* ratio down, this function's own zero-aspect fallback could not
    be reached from the only path that leads to it. The one place that
    fallback has to survive is clip_size, where a test pins
    ``clip_size(160, 144, 0.0) == (320, 288)``.

    ``max_scale`` is still floored at 1 below, because clip_size hands its own
    through untouched and a ceiling of zero would otherwise mean "no picture".
    """
    wanted = max(int(MIN_CLIP_WIDTH), frame_width)
    scale = 1
    while scale < max(1, int(max_scale)):
        if max(1, round(frame_height * scale * aspect)) >= wanted:
            break
        scale += 1
    return scale


def clip_aspect(frame_width: int, frame_height: int, aspect: float) -> float:
    """
    The aspect ratio to draw at: the core's, unless it is nonsense.

    Zero, negative, NaN, infinity, or anything outside ASPECT_RANGE means
    "assume square pixels", i.e. the frame's own shape. Infinity would
    otherwise raise OverflowError out of round(), and 1e9 would ask Pillow
    for a picture wider than any machine has memory for.
    """
    try:
        ratio = float(aspect)
    except (TypeError, ValueError):
        ratio = 0.0
    low, high = ASPECT_RANGE
    if math.isfinite(ratio) and low <= ratio <= high:
        return ratio
    return frame_width / frame_height


def clip_size(
    frame_width: int,
    frame_height: int,
    aspect: float,
    max_scale: int = MAX_CLIP_SCALE,
) -> typing.Tuple[int, int]:
    """
    The size a frame of this shape should be posted at, in pixels.

    The height is a whole multiple of the console's own (see
    :func:`clip_scale`) and the width follows from the aspect ratio the core
    reports, so a Game Boy's square pixels land on exactly 320x288 and a NES
    frame is 4:3-ish rather than tall and narrow.

    This is where a frame size and an aspect ratio are made sane, once, for
    both halves of the answer: a core that has not finished initialising can
    report a zero or nonsense geometry, and a ratio :func:`clip_aspect`
    rejects means "assume square pixels", i.e. the frame's own shape. :func:`clip_scale`
    trusts what it is handed and is given the normalised values from here.
    """
    frame_width = max(1, int(frame_width))
    frame_height = max(1, int(frame_height))
    ratio = clip_aspect(frame_width, frame_height, aspect)
    scale = clip_scale(frame_width, frame_height, ratio, max_scale)
    height = max(1, frame_height * scale)
    return max(1, round(height * ratio)), height


def clamp_clip_seconds(value: typing.Any) -> float:
    """
    Whatever was configured, as a clip length this cog will actually record.

    Every path that reads a clip length goes through here: the setting is a
    float now, but an installation that set `[p]retroset cliplength 4` before
    it was has a plain ``int`` in Config (which is a perfectly good float),
    and a hand-edited settings file can hold anything at all. Rounding to
    hundredths keeps the number something that can be printed back without
    trailing noise, and 10ms is well under one frame of any console here.

    Clamping on *read* rather than on write is what makes lowering
    MAX_CLIP_SECONDS safe. An installation that set 15 while the ceiling was
    15 still has 15 in Config; the next session to read it gets 5, nothing
    raises, and the stored number is corrected the next time anybody runs
    `[p]retroset cliplength` (which clamps through here too). The same is
    true of a value below MIN_CLIP_SECONDS and of a value that is not a
    number at all.
    """
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return float(CLIP_SECONDS)
    if not math.isfinite(seconds):
        return float(CLIP_SECONDS)
    return float(min(MAX_CLIP_SECONDS, max(MIN_CLIP_SECONDS, round(seconds, 2))))


def format_seconds(seconds: float, places: int = 2) -> str:
    """
    A clip length as short as it can honestly be written.

    ``1.0`` -> ``"1"``, ``0.8`` -> ``"0.8"``, ``0.25`` -> ``"0.25"``. Nobody
    wants to read "1.0 seconds" for the default. ``places`` is for a figure
    that is an approximation rather than a setting, where a third decimal
    would be noise: at ``places=1``, 3.0135 seconds reads "3".
    """
    value = round(float(seconds), max(0, int(places)))
    if value == int(value):
        return str(int(value))
    return f"{value:g}"


def describe_seconds(seconds: float, places: int = 2) -> str:
    """``1.0`` -> ``"1 second"``, ``0.8`` -> ``"0.8 seconds"``."""
    text = format_seconds(seconds, places)
    return f"{text} second" if text == "1" else f"{text} seconds"

# -- Encoding a clip ----------------------------------------------------------
#
# Everything below works on Pillow images rather than on a running core, so it
# is importable and testable with nothing but Pillow.


def _pillow():
    """Import Pillow, turning a missing dependency into an EmulatorError."""
    try:
        from PIL import Image
    except Exception as exc:  # ImportError or a broken install
        raise EmulatorError(f"Pillow could not be loaded: {exc}") from exc
    return Image


def encode_animation(
    images, duration_ms, *, lossless: bool = True, quality: int = 100
) -> bytes:
    """
    Turn a list of same-sized Pillow images into one animated WebP.

    ``duration_ms`` is either a list with one entry per frame or a single
    duration for all of them. The cog itself only ever passes a list, because
    :func:`capture_plan` gives the closing picture a shorter nominal duration
    than the rest -- but the scalar form is not dead: ``tests/fakes.py``
    builds its stand-in clips with ``encode_animation(images, FAKE_FRAME_MS)``
    and every fast test that reads a clip back depends on it. It is also the
    honest shape for "all the same length", which is what a caller with no
    capture plan in hand has.
    """
    buffer = io.BytesIO()
    if isinstance(duration_ms, (list, tuple)):
        durations = [max(1, int(value)) for value in duration_ms]
    else:
        durations = max(1, int(duration_ms))
    try:
        images[0].save(
            buffer,
            format="WEBP",
            save_all=True,
            append_images=images[1:],
            duration=durations,
            # loop=1 plays the clip through exactly once and holds its last
            # frame, which is what makes the picture left in the channel the
            # state the next press carries on from; loop=0 would mean
            # "forever" and fill a busy channel with flickering.
            loop=1,
            # Lossless, at quality 100, is what every ordinary clip is: these
            # are flat-shaded console frames with hard edges, which is
            # exactly what lossless WebP is good at, and a lossy pass on
            # sprite art shows its mistakes. The knobs exist for one case --
            # a clip too big for the server to accept, where a visibly
            # softer picture beats no picture at all. See shrink_clip.
            lossless=lossless,
            # See WEBP_METHOD and WEBP_MINIMIZE_SIZE, which carry the
            # measurements these three numbers were chosen from.
            quality=quality,
            method=WEBP_METHOD,
            minimize_size=WEBP_MINIMIZE_SIZE,
        )
    except Exception as exc:
        raise EmulatorError(f"The clip could not be encoded: {exc}") from exc
    return buffer.getvalue()


class CapturedClip(typing.NamedTuple):
    """A recorded-but-not-yet-encoded clip: what ``record_frames`` hands over.

    Everything :func:`encode_clip` needs and nothing that touches a core,
    which is the point of splitting the two: capturing frames needs the
    emulator (and therefore whatever lock serializes access to it), encoding
    them does not, so a caller can capture under the lock, release it, and
    encode -- the most expensive CPU step of a button press -- while the next
    press is already emulating.
    """

    #: The captured pictures as Pillow images, oldest first, each at the
    #: core's own resolution rather than the posted size. That is what makes
    #: holding a clip's worth of them cheap: the posted picture is up to
    #: MAX_CLIP_SCALE times the frame in each direction (a Game Boy's 160x144
    #: posts at 320x288), so output-sized frames cost scale-squared the
    #: memory of native ones for no information at all -- the enlargement
    #: only ever repeats pixels.
    images: typing.List
    #: Milliseconds each picture is shown for, one entry per image; see
    #: :func:`clip_plan`, whose durations these are.
    durations: typing.List[int]
    #: The ``(width, height)`` the clip is posted at (see :func:`clip_size`),
    #: decided from the first captured frame and pinned there, so a core that
    #: changes resolution mid-clip (libretro's SET_GEOMETRY; the SNES does)
    #: cannot change the answer part-way through.
    size: typing.Tuple[int, int]


#: How many bytes of BLAKE2b stand in for one captured picture.
#:
#: 16, because the only question ever asked of it is "is this the same
#: picture?" between two consecutive clips of the same console. A 128-bit
#: digest collides once in 2**64 comparisons by the birthday bound, and a
#: session makes one comparison per press; the cost of being wrong is one
#: opening picture dropped that need not have been, which is a sixteenth of a
#: second of a clip. The reason it is a hash at all is memory: see
#: :func:`picture_hash`.
PICTURE_HASH_BYTES = 16


def picture_hash(image) -> bytes:
    """
    A fingerprint of one captured picture, for "is this the same frame?".

    A hash rather than the picture, because the thing that has to remember
    one is a *session*, across the gap between one press and the next, and a
    picture is not a small thing to hold onto: a SNES hi-res frame is 512x448
    RGB, 688 KiB, and there is one live session per channel. Sixteen bytes is
    43,000 times smaller and answers the only question anybody asks of it.

    Taken over ``tobytes()``, i.e. the raw pixels at the core's own
    resolution, so it is exactly as strict as the comparison
    :func:`encode_clip` already makes when it spots a run of identical frames
    -- byte-identical, not "looks similar". Two pictures that differ by one
    pixel are two different pictures here, which is the honest answer: the
    game moved.

    BLAKE2b rather than sha256 because it is the faster of the two on the
    64-bit hosts this runs on and takes a digest size directly. It is not a
    security boundary -- nobody is choosing the frames -- so the choice is
    purely speed and width.

    **Why there are two of these and why they stay two.** :func:`encode_clip`
    asks the identical question of consecutive pictures and answers it with
    ``tobytes()`` directly rather than through here, which reads like a
    duplicated mechanism and is not one: the two have opposite constraints.
    This digest is *kept* -- a session holds it across the gap between one
    press and the next, one live session per channel -- so it has to be small,
    and a full picture is not. The one in encode_clip is thrown away by the
    end of the loop that built it, so it only has to be cheap, and it already
    has the bytes in hand for the resize it is deciding about.

    Keying encode_clip on this function was measured rather than reasoned
    about, on this Raspberry Pi 5, and it is a straight loss. The aspect
    correction means **every** console's posted size differs from its native
    one (160x144 -> 320x288, 256x224 -> 293x224; see :func:`clip_size`), so
    the run detection runs on all of them and never skips the ``tobytes()``
    -- the hash would be paid 15 times a press at the default clip length and
    75 times at the ceiling, purely to avoid holding one 69-688 KiB ``bytes``
    object for the length of one loop. A one second clip of a still screen,
    best of three:

        Game Boy 15 pictures      12.9ms -> 15.1ms
        NES      15 pictures      13.7ms -> 16.3ms
        SNES hi-res, 5s, moving    2.06s -> 2.20s

    So: two mechanisms, deliberately, and this is the one place the shared
    definition of "the same picture" is written down -- the raw pixels at the
    core's own resolution, compared byte for byte.
    """
    return hashlib.blake2b(
        image.tobytes(), digest_size=PICTURE_HASH_BYTES
    ).digest()


def captured_playback(captured: CapturedClip) -> float:
    """
    How long an already-captured clip plays for, in seconds.

    :func:`playback_seconds` answers the same question from the *window*, in
    advance and without a clip in hand, and the two agree for any clip that
    went out whole. This one reads the durations that are really about to be
    written into the clip's ANMF chunks, which is what the pacing gate needs
    once :func:`trim_repeated_opening` has been given a chance to drop some
    of them. The ``max(1, ...)`` is the encoder's own floor (see
    :func:`encode_animation`), applied here so the two totals cannot disagree
    about a duration of zero.
    """
    return sum(max(1, int(value)) for value in captured.durations) / 1000.0


def trim_repeated_opening(
    captured: CapturedClip, last_picture: typing.Optional[bytes]
) -> CapturedClip:
    """
    Drop the opening pictures that are already the picture on screen.

    ``last_picture`` is :func:`picture_hash` of the final picture of the clip
    the session last *posted* -- the still sitting in the channel, since a
    clip plays through once and holds its last frame. Any opening picture of
    this clip that is byte-identical to it would be that same still shown
    again, so it is dropped along with its duration, and the clip opens on
    the first picture that is actually new.

    This is the insurance behind "none of the previous clip is shown in the
    new one", and it is needed because :func:`capture_plan` can only give the
    console ``step`` frames -- 67ms at CLIP_FPS -- to answer the button
    before the shutter falls. Measured first-reaction latencies, button held
    from frame 0: gambatte/uCity 1 frame, fceumm/nestest 2, snes9x 4,
    **mgba 11**. Eleven frames is nearly three pictures, so a Game Boy
    Advance clip really can open on two or three copies of the still it is
    replacing, and a game slower to react than any of those (a commercial
    RPG stepping a text box) can do it on any console.

    Three rules, and every one of them is load-bearing:

    * **the final picture is never dropped.** It is the seam anchor -- the
      state the next clip carries on from, exactly (see the seam block at the
      top of this file) -- so the search only ever runs over
      ``images[:-1]``.
    * **a clip is never emptied.** Falls out of the rule above: there is
      always at least one picture left.
    * **a frozen screen is left completely alone.** If *every* picture is the
      one already on screen then the game has not moved, and the clip saying
      so for its whole length is the honest answer. Trimming that case down
      to the single picture the rule above obliges us to keep is the "17ms
      flash" the trim-of-leading-duplicates was tried and rejected for once
      already, before the pre-roll; the seam block above says so and this is
      what honours it. The encoder folds such a run into one stored frame
      with the durations added together, so it costs a few hundred bytes and
      plays as a held picture rather than as a stutter.

    ``last_picture`` of None -- a fresh session, or one whose picture on
    screen has stopped being its own (see ``RetroView.forget_pacing``) --
    means there is nothing to compare against and the clip goes out whole.
    So does a ``captured`` with no images to look at, which is what a
    stand-in emulator that carries finished bytes hands over.

    Costs one ``tobytes()`` and one BLAKE2b per leading duplicate and one
    more for the picture that ends the run: sub-millisecond on a native-size
    frame, against the tens of milliseconds the encode it precedes takes.
    """
    images = getattr(captured, "images", None)
    if not last_picture or not images or len(images) < 2:
        return captured
    repeated = 0
    for image in images[:-1]:
        if picture_hash(image) != last_picture:
            break
        repeated += 1
    if repeated == 0:
        return captured
    if repeated == len(images) - 1 and picture_hash(images[-1]) == last_picture:
        # Nothing moved for the whole clip. See the third rule above.
        return captured
    return captured._replace(
        images=images[repeated:], durations=captured.durations[repeated:]
    )


def encode_clip(
    captured: CapturedClip, *, lossless: bool = True, quality: int = 100
) -> bytes:
    """Turn a :class:`CapturedClip` into the WebP bytes the cog posts.

    The other half of ``RetroEmulator.record``, and deliberately a plain
    function of the captured data rather than a method: it needs no core, so
    a caller serializing emulator access can run it with the lock released.

    Each picture is enlarged from the core's resolution to ``captured.size``
    with NEAREST here -- the same single resize the recording used to do per
    frame at capture time, so the bytes that come out are identical -- and
    only once per *run* of identical pictures: libwebp already merges
    identical consecutive frames (which is why a static screen costs a
    handful of bytes, see :func:`encode_animation`), so resizing every copy
    of a picture the encoder was about to fold away was pure waste. Spotting
    a run costs one ``tobytes()`` per native-sized frame, which is far
    cheaper than the resize it skips.

    That ``tobytes()`` is the same "is this the same picture?" question
    :func:`picture_hash` answers with a digest, asked here without one on
    purpose: the key lives and dies inside this loop, so it only has to be
    cheap, whereas a hash is what something that has to *remember* a picture
    between presses needs. picture_hash carries the measurements behind
    keeping both.

    A picture whose size is not ``captured.size`` -- every frame of a 1x
    console, and any frame from a mid-clip geometry change -- goes straight
    from its own resolution to the posted one in that single step, never
    through a chain, so no frame handed to the encoder can disagree with its
    siblings about the size.
    """
    images, durations, size = captured
    Image = _pillow()
    size = tuple(size)
    posted = []
    last_key = None
    last_resized = None
    for image in images:
        if image.size != size:
            key = (image.size, image.tobytes())
            if key != last_key:
                last_key = key
                last_resized = image.resize(size, Image.NEAREST)
            image = last_resized
        posted.append(image)
    return encode_animation(posted, durations, lossless=lossless, quality=quality)


#: What to try, in order, when a lossless clip is bigger than the server will
#: accept. Each step is (lossless, quality, scale-of-the-posted-size).
#:
#: The order is "give up the least first". Lossy at 80 is the cheapest thing
#: that helps and is still perfectly readable on console art; 60 is visibly
#: soft but legible; halving the picture is the last resort, because a
#: smaller screen costs everybody in the channel something a slightly mushier
#: one does not.
#:
#: The alternative -- what this cog did before -- was to post it, let Discord
#: refuse it, and tell the player to ask the owner to lower `cliplength`.
#: That spends the whole round trip (emulate, encode, upload) before
#: failing, the press is gone, and the person told to change a setting is
#: usually not the person who can.
CLIP_SHRINK_STEPS = (
    (False, 80, 1.0),
    (False, 60, 1.0),
    (False, 60, 0.5),
)


def shrink_clip(
    captured: CapturedClip, limit: int, current: typing.Optional[bytes]
) -> bytes:
    """
    Re-encode a clip until it fits ``limit`` bytes, or give up gracefully.

    Only ever reached when the ordinary lossless encode came out too big for
    the server it is going to (Discord's per-guild attachment limit, which
    boosting raises). Tries CLIP_SHRINK_STEPS in order and returns the first
    result that fits.

    ``current`` is what the caller already has -- the lossless encode that
    was too big -- and passing it is what makes this safe, because **lossy
    is not reliably smaller here**. These are flat-shaded console frames with
    large areas of one colour and hard edges: lossless WebP is extremely good
    at exactly that, and a lossy pass can come out *many times larger* by
    spending bits on the edges it is trying to approximate. (Measured on a
    synthetic 320x288 pattern: 1.1 KB lossless against 188 KB at quality 80.)
    So every attempt is compared against what the caller already had, and
    nothing bigger is ever handed back.

    Which is why it has no default. It used to default to None, i.e. to the
    one mode this docstring spends a paragraph arguing against, and a default
    that contradicts the documented contract is an invitation nobody should
    be offered -- every caller passes it, and a caller that genuinely has
    nothing to compare against can still say so by passing None explicitly.

    If nothing fits, the **smallest** candidate is returned rather than an
    error: the caller still has to hand Discord something, a clip that is
    merely probably-too-big is worth the attempt, and the existing 40005
    handling is the backstop underneath it. Never raises anything an
    ordinary encode would not.
    """
    smallest = current
    if current is not None and len(current) <= limit:
        return current
    for lossless, quality, scale in CLIP_SHRINK_STEPS:
        if scale != 1.0:
            width, height = captured.size
            resized = (max(1, int(width * scale)), max(1, int(height * scale)))
            attempt = captured._replace(size=resized)
        else:
            attempt = captured
        encoded = encode_clip(attempt, lossless=lossless, quality=quality)
        if len(encoded) <= limit:
            return encoded
        if smallest is None or len(encoded) < len(smallest):
            smallest = encoded
    return smallest
