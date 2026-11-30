"""Project+ 3.2.1 menu knowledge for scripted runs: where the game keeps the
scene, character-select and stage-select state, and recipes that drive them
with controller input only (memory is read, never written, except test-only
RNG seeding / frame-hold helpers).

The character-select and stage-select offsets and the player-state values
come from Brawl Online's harness library (harness/ppharness/brawl.py in its
repository), which credits several of them to Orca. They and the other
offsets here are verified live on RSBE01 rev 2, Project+ 3.2.1.
"""
import math
import time

from harness import Timeout

# gfSceneManager instance pointer; +0x4 current scene, +0x10 current sequence,
# each an object whose first word points at its name.
SCENE_MANAGER = 0x805A0060
GAME_GLOBAL = 0x805A00E0

# Character select (scSelctCharacter): scene+0x400 -> its task; task+0x44 +
# 4*n -> player area n (area 0 is P1; in Training area 1 is the CPU).
CSS_TASK = 0x400
CSS_AREAS = 0x44
AREA_HAND = 0x1A8       # -> hand
AREA_KIND = 0x1B4       # 0 empty, 1 human, 2 CPU
AREA_CHARACTER = 0x1B8  # CSS icon id of the token (or under the held token)
AREA_COSTUME = 0x1BC    # costume index
AREA_TOKEN_HELD = 0x1F8  # u8
HAND_TARGET = 0x80      # what the hand points at, see HAND_*
HAND_X = 0x90           # float, y up
HAND_Y = 0x94
HAND_GRID_HOLDING = 7   # over the icon grid with a token in hand

# Stage select (scSelStage): scene+0x3AC -> task.
SSS_TASK = 0x3AC
SSS_CURSOR = 0x200      # -> cursor; +0x3C x, +0x40 y (y up)
SSS_STATE = 0x224       # 0 while choosing
SSS_HOVERED = 0x244     # page position + 2 under the cursor, 0 for none
SSS_TAKEN_KIND = 0x258

# gmGlobalModeMelee (GameGlobal+0x8): byte 0x8 holds the game mode in its top
# six bits, +0x1A the stage kind, players at +0x98 (0x5C each: +0 character
# kind, +1 0 human / 1 CPU / 3 none, +5 costume file number).
MODE_TRAINING = 0xD
MODE_VERSUS = 0x0
MELEE_STAGE = 0x1A
MELEE_PLAYERS = 0x98
MELEE_PLAYER_SIZE = 0x5C

# g_GameFrame.frameCounter (GameGlobal heap): 1 on a match's first simulated
# frame, +1 per simulated frame; it stops while Training is paused.
GAME_FRAME_COUNTER = 0x901812A4

# scMelee+0x54 -> stOperatorRuleMelee; +0xDF is set once the match has started.
# scMelee+0x68 -> StOperatorInfoTraining; +0x128 is 1 while pause menu is open.
MELEE_RULE = 0x54
RULE_STARTED = 0xDF
MELEE_INFO = 0x68
INFO_TRAINING_MENU_OPEN = 0x128

# Character select icon grid on P+ 3.2.1, top row first: (name, icon id).
CSS_GRID = [
    [("mario", 0x00), ("luigi", 0x09), ("peach", 0x0D), ("wario", 0x15), ("yoshi", 0x05),
     ("bowser", 0x0C), ("donkey_kong", 0x01), ("diddy_kong", 0x1A), ("captain_falcon", 0x0A)],
    [("fox", 0x07), ("falco", 0x13), ("wolf", 0x25), ("link", 0x02), ("toon_link", 0x24),
     ("zelda", 0x0E), ("sheik", 0x0F), ("ganondorf", 0x14)],
    [("pikachu", 0x08), ("jigglypuff", 0x23), ("mewtwo", 0x2E), ("squirtle", 0x2B),
     ("ivysaur", 0x2C), ("charizard", 0x2A), ("lucario", 0x20), ("samus", 0x03),
     ("zero_suit_samus", 0x04)],
    [("ness", 0x0B), ("lucas", 0x19), ("kirby", 0x06), ("meta_knight", 0x16),
     ("king_dedede", 0x1F), ("marth", 0x11), ("roy", 0x2D), ("ike", 0x21)],
    [("game_and_watch", 0x12), ("rob", 0x22), ("ice_climbers", 0x10), ("pit", 0x17),
     ("random", 0x29), ("olimar", 0x18), ("snake", 0x26), ("sonic", 0x27), ("knuckles", 0x30)],
]
CSS_ROW_Y = [13.0, 10.0, 7.0, 4.0, 1.3]
CSS_COL_X0 = (-25.4, -22.2)
CSS_COL_STEP = 6.35
CSS_ID = {}
CSS_POS = {}
for _r, _row in enumerate(CSS_GRID):
    for _c, (_name, _id) in enumerate(_row):
        CSS_ID[_name] = _id
        CSS_POS[_name] = (CSS_COL_X0[_r % 2] + CSS_COL_STEP * _c, CSS_ROW_Y[_r])
CSS_NAME = {v: k for k, v in CSS_ID.items()}
CSS_ROSTER = 0x70
CSS_ROSTER_COUNT = 0x138
CSS_SLOT_POS = [CSS_POS[_name] for _row in CSS_GRID for _name, _ in _row]

# Stage select page 0: 3 rows of 7 icons.
SSS_ROW_Y = [-4.0, -8.3, -14.3]
SSS_COL_X0 = -17.5
SSS_COL_STEP = 6.55
SSS_HOVER_BASE = 2
STAGES = {
    "final_destination": (0x02, 10),
    "battlefield": (0x01, 17),
    "smashville": (0x21, 16),
    "pokemon_stadium_2": (0x2E, 18),
    "yoshis_story": (0x2A, 0),
    "dream_land": (0x2D, 12),
}


class NavError(RuntimeError):
    pass


# ---- readers ---------------------------------------------------------------

def scene(emu):
    """(scene name, sequence name, scene object); names are None when unknown."""
    manager = emu.ptr(SCENE_MANAGER)
    if manager is None:
        return None, None, None
    obj = emu.ptr(manager + 0x4)
    seq = emu.ptr(manager + 0x10)
    name = emu.cstr(emu.ptr(obj)) if obj else None
    seq_name = emu.cstr(emu.ptr(seq)) if seq else None
    return name, seq_name, obj


def css_area(emu, index):
    """dict of one CSS player area, or None outside the character select."""
    name, _, obj = scene(emu)
    if name != "scSelctCharacter":
        return None
    task = emu.ptr(obj + CSS_TASK)
    area = emu.ptr(task + CSS_AREAS + 4 * index) if task else None
    if area is None:
        return None
    raw = emu.read(area + AREA_KIND, 0x48)
    out = {
        "area": area,
        "kind": int.from_bytes(raw[0:4], "big"),
        "character": int.from_bytes(raw[4:8], "big"),
        "costume": int.from_bytes(raw[8:12], "big"),
        "held": raw[AREA_TOKEN_HELD - AREA_KIND] != 0,
        "target": None, "x": None, "y": None,
    }
    hand = emu.ptr(area + AREA_HAND)
    if hand:
        out["target"] = emu.u32(hand + HAND_TARGET)
        out["x"], out["y"] = emu.f32(hand + HAND_X), emu.f32(hand + HAND_Y)
    return out


def css_grid(emu):
    """The icon ids of the character select grid, slot by slot."""
    name, _, obj = scene(emu)
    if name != "scSelctCharacter":
        return None
    task = emu.ptr(obj + CSS_TASK)
    n = emu.u32(task + CSS_ROSTER_COUNT)
    return [emu.u32(task + CSS_ROSTER + 4 * i) for i in range(min(n, 50))]


def icon_pos(emu, character):
    """Hand coordinates of `character`'s icon in the grid shown."""
    icons = css_grid(emu)
    if icons is None or CSS_ID[character] not in icons:
        raise NavError(f"{character} is not on the character select's grid")
    return CSS_SLOT_POS[icons.index(CSS_ID[character])]


def sss(emu):
    """dict of the stage select's cursor and state, or None outside it."""
    name, _, obj = scene(emu)
    if name != "scSelStage":
        return None
    task = emu.ptr(obj + SSS_TASK)
    cursor = emu.ptr(task + SSS_CURSOR) if task else None
    if cursor is None:
        return None
    return {
        "x": emu.f32(cursor + 0x3C), "y": emu.f32(cursor + 0x40),
        "state": emu.u32(task + SSS_STATE),
        "hovered": emu.u32(task + SSS_HOVERED),
        "taken": emu.u32(task + SSS_TAKEN_KIND),
    }


def melee_setup(emu):
    """What the menus handed to the match: game mode, stage, players."""
    mode = emu.ptr(emu.ptr(GAME_GLOBAL) + 0x8) if emu.ptr(GAME_GLOBAL) else None
    if mode is None:
        return None
    raw = emu.read(mode + MELEE_PLAYERS, 4 * MELEE_PLAYER_SIZE)
    players = []
    for i in range(4):
        p = raw[i * MELEE_PLAYER_SIZE:(i + 1) * MELEE_PLAYER_SIZE]
        players.append({"kind": p[0], "state": p[1], "costume_file": p[5]})
    return {"mode": emu.u8(mode + 0x8) >> 2, "stage": emu.u16(mode + MELEE_STAGE), "players": players}


def match_started(emu):
    name, _, obj = scene(emu)
    if name != "scMelee":
        return False
    rule = emu.ptr(obj + MELEE_RULE)
    return bool(rule) and emu.u8(rule + RULE_STARTED) != 0


# ---- steering --------------------------------------------------------------

STEER_TIERS = ((4.0, 100.0), (1.2, 60.0), (0.0, 30.0))
STEER_NEAR = 0.3
STEER_SETTLE = 12
DROP_NEAR = 0.6
STEER_PROBES = ((0.0, 0.0), (0.5, 0.0), (-0.5, 0.0), (0.0, 0.5), (0.0, -0.5))


def stick_toward(x, y, tx, ty):
    """Main-stick value moving a cursor at (x, y) toward (tx, ty) (y up)."""
    dx, dy = tx - x, ty - y
    dist = math.hypot(dx, dy)
    if dist < 0.05:
        return 128, 128
    tilt = next(t for limit, t in STEER_TIERS if dist >= limit)
    return int(round(128 + dx / dist * tilt)), int(round(128 + dy / dist * tilt))


def _settled(emu, done, port):
    emu.neutral(port)
    for _ in range(STEER_SETTLE):
        emu.advance(1)
        if done():
            emu.advance(4)
            if done():
                return True
    return False


def _approach(emu, read_xy, tx, ty, done, port, frames):
    start = emu.polls()
    while emu.polls() - start < frames:
        if done() and _settled(emu, done, port):
            return True
        x, y = read_xy()
        if math.hypot(tx - x, ty - y) < STEER_NEAR:
            return _settled(emu, done, port)
        emu.hold(port, stick=stick_toward(x, y, tx, ty))
        emu.advance(1)
    emu.neutral(port)
    return False


def steer(emu, what, read_xy, tx, ty, done, port=0, timeout_frames=600):
    for attempt in range(2):
        for ox, oy in STEER_PROBES:
            if _approach(emu, read_xy, tx + ox, ty + oy, done, port, timeout_frames):
                return
            x, y = read_xy()
            if math.hypot(tx + ox - x, ty + oy - y) >= STEER_NEAR:
                break
        if attempt == 0:
            emu.neutral(port)
            emu.advance(30)
    emu.neutral(port)
    raise Timeout(f"{what} (cursor at {read_xy()}, aimed at ({tx:.1f}, {ty:.1f}))")


# ---- recipes ---------------------------------------------------------------

def boot_to_training_css(emu, timeout_frames=60 * 120):
    """From power-on to Training's character select (holds L through P+ boot)."""
    emu.hold(0, buttons=["L"])
    emu.wait_for("the character select screen after boot",
                 lambda: scene(emu)[0] == "scSelctCharacter", timeout_frames, every=5)
    emu.neutral(0)
    name, seq, _ = scene(emu)
    if seq != "sqTraining":
        raise NavError(f"booted to {name} / {seq}, not Training")

    def ready():
        p1, cpu = css_area(emu, 0), css_area(emu, 1)
        return p1 and cpu and p1["kind"] == 1 and cpu["kind"] == 2 and p1["held"]
    emu.wait_for("the P1 and CPU panels", ready, 600, every=2)
    emu.advance(20)


def _hand_xy(emu):
    a = css_area(emu, 0)
    if a is None:
        raise NavError(f"left the character select ({scene(emu)[:2]})")
    return a["x"], a["y"]


def _hand_over(emu, character, holding):
    a = css_area(emu, 0)
    if a is None or a["target"] != HAND_GRID_HOLDING:
        return False
    tx, ty = icon_pos(emu, character)
    return (css_area(emu, 1 if holding == "cpu" else 0)["character"] == CSS_ID[character]
            and math.hypot(a["x"] - tx, a["y"] - ty) < DROP_NEAR)


def _drop_p1_token(emu, character):
    tx, ty = icon_pos(emu, character)
    steer(emu, f"P1's token onto {character}", lambda: _hand_xy(emu), tx, ty,
          lambda: _hand_over(emu, character, "p1"))
    emu.press(0, ["A"])
    emu.wait_for(f"P1's token to drop on {character}", lambda: not css_area(emu, 0)["held"], 30)
    if css_area(emu, 0)["character"] != CSS_ID[character]:
        raise NavError(f"P1's token landed on {css_area(emu, 0)['character']:#x}, not {character}")


def _pick_up_token(emu, character, area):
    tx, ty = icon_pos(emu, character)
    steer(emu, f"P1's hand onto the token on {character}", lambda: _hand_xy(emu), tx, ty,
          lambda: (css_area(emu, 0)["target"] == 3
                   and math.hypot(_hand_xy(emu)[0] - tx, _hand_xy(emu)[1] - ty) < 2.0))
    emu.press(0, ["A"])
    emu.wait_for(f"the token on {character} to be picked up", lambda: css_area(emu, area)["held"], 30)


def _drop_cpu_token(emu, character):
    tx, ty = icon_pos(emu, character)
    steer(emu, f"the CPU token onto {character}", lambda: _hand_xy(emu), tx, ty,
          lambda: _hand_over(emu, character, "cpu"))
    emu.press(0, ["A"])
    emu.wait_for(f"the CPU token to drop on {character}", lambda: not css_area(emu, 1)["held"], 30)
    if css_area(emu, 1)["character"] != CSS_ID[character]:
        raise NavError(f"CPU token landed on {css_area(emu, 1)['character']:#x}, not {character}")


def pick_characters(emu, p1, cpu, p1_costume=0):
    if cpu is None:
        if p1 is not None:
            _drop_p1_token(emu, p1)
        step_costume(emu, p1_costume)
        return
    cpu_now = CSS_NAME.get(css_area(emu, 1)["character"])
    if cpu_now is None:
        raise NavError(f"CPU token on unknown icon {css_area(emu, 1)['character']:#x}")
    park = None
    if cpu_now == p1 and cpu != p1:
        park = next(n for n in ("mario", "luigi", "peach") if n not in (cpu_now, cpu))
    _drop_p1_token(emu, park or p1)
    if cpu_now != cpu:
        _pick_up_token(emu, cpu_now, 1)
        _drop_cpu_token(emu, cpu)
    if park:
        _pick_up_token(emu, park, 0)
        _drop_p1_token(emu, p1)
    step_costume(emu, p1_costume)


def step_costume(emu, p1_costume):
    for _ in range(40):
        if css_area(emu, 0)["costume"] == p1_costume:
            return
        emu.press(0, ["X"], frames=3, after=6)
    raise NavError(f"P1's costume stuck at {css_area(emu, 0)['costume']}, wanted {p1_costume}")


def press_until(emu, what, buttons, until, timeout_frames, every=60, port=0):
    start = emu.polls()
    while emu.polls() - start < timeout_frames:
        emu.press(port, buttons)
        try:
            return emu.wait_for(what, until, every, every=2)
        except Timeout:
            continue
    raise Timeout(f"{what} (gave up after {timeout_frames} frames)")


def pick_stage(emu, stage):
    kind, position = STAGES[stage] if isinstance(stage, str) else (None, stage)
    emu.wait_for("the stage select cursor", lambda: sss(emu), 600, every=2)
    emu.advance(20)
    row, col = divmod(position, 7)
    tx, ty = SSS_COL_X0 + SSS_COL_STEP * col, SSS_ROW_Y[row]

    def cursor():
        s = sss(emu)
        if s is None:
            raise NavError(f"left the stage select ({scene(emu)[:2]})")
        return s["x"], s["y"]
    steer(emu, f"the stage cursor onto {stage}", cursor, tx, ty,
          lambda: sss(emu)["hovered"] == position + SSS_HOVER_BASE)
    emu.press(0, ["A"])
    taken = emu.wait_for(f"the stage select to take {stage}",
                         lambda: (sss(emu) or {}).get("taken") or scene(emu)[0] != "scSelStage", 120)
    if kind is not None and taken is not True and taken != kind:
        raise NavError(f"the stage select took stage kind {taken:#x}, not {stage}")


def choose_on_css(emu, p1, cpu, p1_costume=0):
    def ready():
        p, c = css_area(emu, 0), css_area(emu, 1)
        return p and p["kind"] == 1 and c and c["kind"] == 2
    emu.wait_for("the P1 and CPU panels", ready, 600, every=2)
    emu.advance(20)
    area = css_area(emu, 0)
    if not area["held"]:
        on = CSS_NAME.get(area["character"])
        if on is None:
            raise NavError(f"P1's token on unknown icon {area['character']:#x}")
        _pick_up_token(emu, on, 0)
    pick_characters(emu, p1, cpu, p1_costume)


def wait_match_start(emu, timeout_frames=60 * 60):
    emu.wait_for("the match scene", lambda: scene(emu)[0] == "scMelee", timeout_frames, every=5)
    emu.wait_for("the match to start", lambda: match_started(emu), 60 * 30, every=1)


def start_training_match(emu, p1, cpu, stage="final_destination", p1_costume=0, seed_rng=False, during=None):
    choose_on_css(emu, p1, cpu, p1_costume)
    press_until(emu, "the stage select", ["START"], lambda: scene(emu)[0] == "scSelStage", 600)
    pick_stage(emu, stage)
    if seed_rng is True:
        seed_match_rng(emu)
    elif seed_rng:
        seed_match_rng(emu, seed=seed_rng)
    if during is not None:
        during(emu)
    wait_match_start(emu)
    setup = melee_setup(emu)
    if setup["mode"] != MODE_TRAINING or (isinstance(stage, str) and setup["stage"] != STAGES[stage][0]):
        raise NavError(f"match setup is mode {setup['mode']:#x}, stage {setup['stage']:#x}")
    if [p["state"] for p in setup["players"][:2]] != [0, 1]:
        raise NavError(f"match players are {setup['players'][:2]}, wanted a human and a CPU")
    return setup


def enter_training_match(emu, p1="mario", cpu="fox", stage="final_destination", p1_costume=0, seed_rng=False):
    boot_to_training_css(emu)
    return start_training_match(emu, p1, cpu, stage, p1_costume, seed_rng)


def game_frame(emu):
    return emu.u32(GAME_FRAME_COUNTER)


def pause_at_game_frame(emu, target):
    while game_frame(emu) < target - 20:
        emu.advance(5)
    emu.h.call("pause")
    for _ in range(200):
        now = game_frame(emu)
        if now >= target:
            if now != target:
                raise NavError(f"stepped past game frame {target} (at {now})")
            return now
        emu.h.call("frame_advance", n=1)
    raise NavError(f"game frame {target} not reached by stepping (at {game_frame(emu)})")


# g_taskScheduler (RSBE01_02 symbol): bit 0x8 of byte +0xB stops game tasks while drawing continues.
TASK_SCHEDULER = 0x805A0068
SCHEDULER_FLAGS = 0xB
SCHEDULER_STOP_TASKS = 0x8


def hold_game_still(emu, still):
    sched = emu.ptr(TASK_SCHEDULER)
    if sched is None:
        raise NavError("no task scheduler")
    flags = emu.u8(sched + SCHEDULER_FLAGS)
    flags = flags | SCHEDULER_STOP_TASKS if still else flags & ~SCHEDULER_STOP_TASKS
    emu.h.call("write_mem", addr=sched + SCHEDULER_FLAGS, hex=f"{flags:02x}")


# Random number state (RSBE01_02 symbols): g_mtRand, secondary mtRand, and C rand state.
RNG_SEEDS = [(0x805A00B8 + 4, "1badb002"), (0x805A0420 + 4, "1badb002"),
             (0x8059FF58, "0000000000000001")]


def seed_match_rng(emu, max_steps=3000, seed=None):
    emu.wait_for("the match scene", lambda: scene(emu)[0] == "scMelee", 60 * 60, every=1)
    emu.h.call("pause")
    try:
        for _ in range(max_steps):
            if game_frame(emu) == 1:
                for addr, value in RNG_SEEDS:
                    if seed is not None and len(value) == 8:
                        value = f"{seed:08x}"
                    emu.h.call("write_mem", addr=addr, hex=value)
                return
            emu.h.call("frame_advance", n=1)
        raise NavError(f"the match's first frame was not reached (counter {game_frame(emu)})")
    finally:
        emu.h.call("resume")


def screenshot_at_game_frame(emu, name, target, settle_s=0.5):
    pause_at_game_frame(emu, target)
    hold_game_still(emu, True)
    emu.h.call("resume")
    time.sleep(settle_s)
    shot = emu.screenshot(name)
    time.sleep(settle_s)
    check = emu.screenshot(name + "-check")
    hold_game_still(emu, False)
    return shot, check


# ---- Versus (sqVsMelee) ----------------------------------------------------

def boot_to_versus_css(emu, players, timeout_frames=60 * 120):
    """Power-on to the Versus character select with `players` human players."""
    emu.hold(0, buttons=["X"])
    emu.wait_for("the character select screen after boot",
                 lambda: scene(emu)[0] == "scSelctCharacter", timeout_frames, every=5)
    emu.neutral(0)
    if scene(emu)[1] != "sqVsMelee":
        raise NavError(f"booted to {scene(emu)[:2]}, not Versus")
    emu.advance(30)
    for port in range(players):
        emu.press(port, ["A"])
        emu.wait_for(f"player {port + 1} to join", lambda: css_area(emu, port)["kind"] == 1, 120, every=2)
    emu.advance(10)


def _own_hand_xy(emu, port):
    a = css_area(emu, port)
    if a is None:
        raise NavError(f"left the character select ({scene(emu)[:2]})")
    return a["x"], a["y"]


def drop_own_token(emu, port, character):
    tx, ty = icon_pos(emu, character)

    def over():
        a = css_area(emu, port)
        return a["target"] == HAND_GRID_HOLDING and a["character"] == CSS_ID[character]
    steer(emu, f"P{port + 1}'s token onto {character}", lambda: _own_hand_xy(emu, port), tx, ty,
          over, port=port)
    emu.press(port, ["A"])
    emu.wait_for(f"P{port + 1}'s token to drop", lambda: not css_area(emu, port)["held"], 30)
    if css_area(emu, port)["character"] != CSS_ID[character]:
        raise NavError(f"P{port + 1}'s token landed on {css_area(emu, port)['character']:#x}")


def enter_versus_match(emu, characters, stage="final_destination"):
    boot_to_versus_css(emu, len(characters))
    for port, character in enumerate(characters):
        drop_own_token(emu, port, character)
    press_until(emu, "the stage select", ["START"], lambda: scene(emu)[0] == "scSelStage", 600)
    pick_stage(emu, stage)
    wait_match_start(emu)
    setup = melee_setup(emu)
    if setup["mode"] != MODE_VERSUS:
        raise NavError(f"match setup is mode {setup['mode']:#x}, not Versus")
    return setup
