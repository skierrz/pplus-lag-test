# Project+ 3.2.1 (RSBE01 rev 2) Lossless Adapter Lag Test Payload
#
# Assembled at fixed unused MEM1 scratch space 0x80003900 and installed via
# Dolphin [OnFrame] conditional patches (GameSettings/RSBE01.ini) or conditional
# Wii Gecko codes appended to an isolated EmissaryRecomp RSBE01.gct (zero SD
# card mutation).
#
# Timing architecture (0-frame parity with fighter gameplay actions on screen):
#   In Brawl / Project+ 3.2.1, gfApplication::mainLoop executes:
#     1. gfApplication::update (0x80017618) -> ipPad::update (0x8004A9EC) -> fighter simulation
#     2. renderNormal (0x8001789C) -> fn_80023AE4 (VIWaitForRetrace + GXCopyDisp of PREVIOUS EFB)
#        -> gfTaskScheduler::render (draws CURRENT frame into EFB) -> gfKeepFrameBuffer::render
#   Latching button state synchronously right after ipPad::update (0x800176A4),
#   pulling Camera 0's eye straight back from origin along +Z inside gfCamera::calc
#   (0x80018778, eye = (0, 0, +1536), target = (0, 0, 0), keeping Camera 0's FOV
#   completely unmodified), and drawing a Camera-0 3D Z-tested pure white/black
#   background plane behind the playable stage plus 4 outer world-space matte quads
#   at the end of renderNormal (0x800179B4, AFTER all 3D stage, skybox, fighter,
#   lighting, VFX, and HUD draw calls render into EFB) keeps the full un-chopped
#   miniature 3D stage and fighters centered at origin above ~99% pure #FFFFFF /
#   #000000 (including wide unobstructed vertical-center left/right bands), while
#   guaranteeing exact delta = 0 frame parity with fighter actions (JumpSquat,
#   Shield, Fox Shine) across offline Dolphin, Brawl Online rollback,
#   EmissaryRecomp, Brawlback, and Wii.
#
# Runtime state block at 0x80003F80 (untouched by [OnFrame], zero-initialized):
#   +0x00: u32 boot_redirected (0 -> 1 after sqBoot redirects to sqVsMelee)
#   +0x04: u32 rumble_frames   (frames elapsed in started scMelee)
#   +0x08: u32 quad_color      (0 = init->white, 0xFFFFFFFF white, 0x000000FF black)
#   +0x0C: u32 quad_draws      (count of full-screen quads rendered)
#   +0x10: u32 last_buttons    (last ports 0..3 gfPadStatus button mask latched at ipPad)
#   +0x14: u32 rumble_pulses   (count of PADControlMotor on-bursts issued)
#   +0x18: u32 in_melee_active (1 while in started scMelee, 0 otherwise)
#
# Six conditional hook sites (RSBE01 rev 2):
#   1. 0x8002D644 (gfSceneManager::setNextSequence + 4, orig 0x7C0802A6 mflr r0):
#      b hook_set_next_seq       - boot straight into sqVsMelee (placed +4 past
#                                  prologue so Syringe hooks at 0x8002D640 stay intact)
#   2. 0x806DCE28 (sqVsMelee::setNext state 15, resident sora_scene, orig 0x93AF0008):
#      b hook_sqvsmelee_state15  - skip CSS/SSS -> 2P Human 99-stock infinite-time stage + ASL
#   3. 0x80110310..0x80110314 (scMelee pause input check, orig 0x3CA08046, 0x38A5D908):
#      li r3, 0; blr             - suppress pause against adapter setup macro
#   4. 0x800176A4 (bl ipPad::update in gfApplication::update, orig 0x48033349):
#      bl hook_ip_pad_update     - synchronously latch ports 0..3 buttons & quad color for frame F
#   5. 0x800179B4 (bl fn_800374DC at end of renderNormal, orig 0x4801FB29):
#      bl hook_post_render       - boot-ready rumble + draw frame F Z-tested white/black background
#   6. 0x80018778 (gfCamera::calc entry, orig 0x9421FE70 stwu r1, -400(r1)):
#      b hook_cam_calc           - pull Camera 0 eye back in +Z (normal FOV untouched)

.equ PAYLOAD_BASE,          0x80003900
.equ STATE_BASE,            0x80003F80

# Verified RSBE01 rev 2 global data pointers (function targets in lag_test_payload.ld)
.equ G_GF_CAMERA_MANAGER,   0x8059FFC0
.equ G_GF_PAD_SYSTEM,       0x805A0040
.equ G_GF_SCENE_MANAGER,    0x805A0060
.equ G_GAME_GLOBAL,         0x805A00E0
.equ ASL_BTN_MASK_ADDR,     0x800B9EA2 # P+ 3.2.1 Alt Stage Loader u16 button mask

.equ GX_FIFO_HI,            0xCC00
.equ GX_FIFO_LO,            0x8000

.equ RUMBLE_HOLD_FRAMES,    600        # Up to 10.0 s boot-ready rumble (stops early on first button input)
.equ RUMBLE_MIN_FRAMES,     30         # Minimum 0.5 s rumble before early-stop on button input
.equ STAGE_DEFAULT,         0x2D       # Dream Land HD (Default)
.equ STAGE_ASL_DEFAULT,     0x0000     # Default HD stage (no ASL alt)
.equ BG_Z_PLANE_HI_DEFAULT, 0xC2F0     # -120.0f IEEE-754 hi16 (behind full stage & Whispy)
.equ CAM_EYE_Z_HI,          0x44C0     # +1536.0f IEEE-754 hi16 (origin +Z zoom-out, normal FOV)
.equ MATTE_X_NEG_HI,        0xC300     # -128.0f world X left edge of centered stage window
.equ MATTE_X_POS_HI,        0x4300     # +128.0f world X right edge of centered stage window
.equ MATTE_Y_TOP_HI,        0x4320     # +160.0f world Y top edge of centered stage window
.equ MATTE_Y_BOT_HI,        0xC2A0     # -80.0f  world Y bottom edge of centered stage window
.equ CHAR_MARIO,            0x00
.equ CHAR_FOX,              0x07
.equ VERSUS_STOCKS,         99         # 99 stocks (matches standard lag-test ruleset)

.equ BTN_A,                 0x0100
.equ BTN_X,                 0x0400

.section .text
.globl _start
_start:

# ----------------------------------------------------------------------------
# Hook 1: gfSceneManager::setNextSequence + 4 (0x8002D644)
# Args: r3 = gfSceneManager*, r4 = const char* seqName, r5 = int arg
# Placed at +4 (displacing `mflr r0`) so Syringe/PPOnline hooks installed at
# 0x8002D640 relocate the original `stwu r1, -32(r1)` safely before jumping
# here. Redirects sqBoot's first sequence transition to "sqVsMelee", arg = 0.
# ----------------------------------------------------------------------------
.globl hook_set_next_seq
hook_set_next_seq:
    lis     r11, STATE_BASE@h
    ori     r11, r11, STATE_BASE@l
    lwz     r12, 0x00(r11)              # boot_redirected
    cmpwi   r12, 0
    bne     .Lseq_orig

    # Verify current sequence is "sqBoot" (first 4 bytes == 'sqBo' 0x7371426F)
    lwz     r12, 0x10(r3)               # mgr->currentSequence
    cmpwi   r12, 0
    beq     .Lseq_orig
    lwz     r12, 0x00(r12)              # seq->name
    cmpwi   r12, 0
    beq     .Lseq_orig
    lwz     r0, 0x00(r12)
    lis     r12, 0x7371                 # "sq"
    ori     r12, r12, 0x426F            # "Bo"
    cmpw    r0, r12
    bne     .Lseq_orig

    # Mark redirected and switch target to "sqVsMelee", arg = 0
    li      r0, 1
    stw     r0, 0x00(r11)
    lis     r4, str_sqVsMelee@h
    ori     r4, r4, str_sqVsMelee@l
    li      r5, 0

.Lseq_orig:
    mflr    r0                          # displaced original instruction at 0x8002D644
    b       FN_SET_NEXT_SEQ_CONT

# ----------------------------------------------------------------------------
# Hook 2: sqVsMelee::setNext state 15 (0x806DCE28)
# Project+ patches sqVsMelee::start() to enter state 15 immediately.
# Invariants from sqVsMelee::setNext prologue:
#   r14 = 8 (state 8 -> scMemoryChange(0) -> state 9 scMelee),
#   r15 = this, r22 = 0x805A0000, r25 = 0, r29 = 3, r30 = 1.
# Configures 2P Human Versus (P1 Mario on GC Port 1, P2 Fox on GC Port 2),
# 99 stocks, infinite time (0 min), no items, pause off, sets the P+ 3.2.1
# Alt Stage Loader mask at 0x800B9EA2, runs sqVsMelee::setupMelee (0x806DCE94)
# with the selected stage, and jumps to state 8 via 0x806DCE70.
# ----------------------------------------------------------------------------
.globl hook_sqvsmelee_state15
hook_sqvsmelee_state15:
    # Initialize gmSelCharData cleanly (sets all 4 slots to None, nameId=0x78)
    bl      FN_INIT_SEL_CHAR_DATA

    lwz     r3, 0x00E0(r22)             # g_GameGlobal
    lwz     r4, 0x0010(r3)              # gmSelCharData

    # P1 (+0xB8): Mario (0x00), Human (0), Costume 0, Controller 1 (GC Port 1)
    li      r5, CHAR_MARIO
    stb     r5, 0x00B8(r4)
    stb     r25, 0x00B9(r4)             # state = 0 (Human)
    stb     r25, 0x00BD(r4)             # costume = 0
    li      r5, 1
    stb     r5, 0x00BF(r4)              # controllerNo = 1 (GC Port 1)

    # P2 (+0x114): Fox (0x07), Human (0), Costume 0, Controller 2 (GC Port 2)
    li      r5, CHAR_FOX
    stb     r5, 0x0114(r4)
    stb     r25, 0x0115(r4)             # state = 0 (Human)
    stb     r25, 0x0119(r4)             # costume = 0
    li      r5, 2
    stb     r5, 0x011B(r4)              # controllerNo = 2 (GC Port 2)

    # Configure Versus rules in gmRules (g_GameGlobal+0x1C):
    # Stock mode (1), 99 stocks, handicap off (0), 1.0x damage (10),
    # infinite time (0), friendly fire on (1), pause off (0).
    lwz     r4, 0x001C(r3)              # gmRules
    li      r5, 1
    stb     r5, 0x0002(r4)              # rule = 1 (Stock)
    li      r5, VERSUS_STOCKS
    stb     r5, 0x0004(r4)              # stockCount = 99
    stb     r25, 0x0005(r4)             # handicap = 0 (OFF)
    li      r5, 10
    stb     r5, 0x0006(r4)              # damageRatio = 10 (1.0x)
    stb     r25, 0x0008(r4)             # stockTimeLimit = 0 (infinite)
    li      r5, 1
    stb     r5, 0x0009(r4)              # teamAttack = 1 (ON)
    stb     r25, 0x000A(r4)             # pauseSwitch = 0 (OFF)

    # Disable all items (itemSwitch frequency byte +0x00 = 0)
    bl      FN_GET_ITEM_SWITCH
    stb     r25, 0x0000(r3)

    # Set Project+ 3.2.1 Alt Stage Loader (ASL) u16 button mask at 0x800B9EA2.
    # r25 == 0 here, so `ori r5, r25, imm16` encodes any unsigned 16-bit mask
    # cleanly without sign extension and is directly patchable by payload.py.
    lis     r11, ASL_BTN_MASK_ADDR@ha
.globl patch_asl_mask
patch_asl_mask:
    ori     r5, r25, STAGE_ASL_DEFAULT
    sth     r5, ASL_BTN_MASK_ADDR@l(r11)

    # Call sqVsMelee::setupMelee(this, stage_id)
    mr      r3, r15
.globl patch_stage_id
patch_stage_id:
    li      r4, STAGE_DEFAULT
    bl      FN_SQVSMELEE_SETUP

    # Transition to state 8 (scMemoryChange(0) -> state 9 scMelee)
    stw     r14, 0x0008(r15)
    li      r16, 1
    b       FN_SQVSMELEE_LOOP

# ----------------------------------------------------------------------------
# Internal leaf helper: is_started_melee
# Returns r3 = 1 when current scene is "scMelee\0" and stOperatorRuleMelee+0xDF != 0,
# else r3 = 0. Clobbers only r0, r3, r11, r12.
# ----------------------------------------------------------------------------
is_started_melee:
    li      r3, 0
    lis     r11, G_GF_SCENE_MANAGER@ha
    lwz     r11, G_GF_SCENE_MANAGER@l(r11)
    cmpwi   r11, 0
    beqlr
    lwz     r12, 0x04(r11)              # curScene
    cmpwi   r12, 0
    beqlr
    lwz     r11, 0x00(r12)              # curScene->name
    cmpwi   r11, 0
    beqlr
    lwz     r0, 0x00(r11)
    lis     r12, 0x7363                 # "sc"
    ori     r12, r12, 0x4D65            # "Me"
    cmpw    r0, r12
    bnelr
    lwz     r0, 0x04(r11)
    lis     r12, 0x6C65                 # "le"
    ori     r12, r12, 0x6500            # "e\0" (excludes "scMemoryChange")
    cmpw    r0, r12
    bnelr
    lis     r12, G_GF_SCENE_MANAGER@ha
    lwz     r12, G_GF_SCENE_MANAGER@l(r12)
    lwz     r12, 0x04(r12)              # curScene
    lwz     r11, 0x54(r12)              # scMelee->m_operatorRule
    cmpwi   r11, 0
    beqlr
    lbz     r0, 0xDF(r11)               # match started flag
    cmpwi   r0, 0
    beqlr
    li      r3, 1
    blr

# ----------------------------------------------------------------------------
# Hook 4: Called in place of `bl ipPad::update` at 0x800176A4 (gfApplication::update)
# Args: r3 = ipPad*
# Returns: r3 = original ipPad::update return value (bool)
# Synchronously latches ports 0..3 buttons & updates STATE_QUAD_COLOR at the exact
# moment fighters read input for simulation frame F, eliminating async pad read-ahead.
# Stack layout (frame size 0x70):
#   +0x08..+0x47: gfPadStatus temp buffer (0x40 bytes)
#   +0x50: saved ipPad::update return value (r3)
#   +0x54: saved r28 (STATE_BASE)
#   +0x58: saved r29 (buttons OR)
#   +0x5C: saved r30 (quad RGBA color)
#   +0x60: saved r31 (port loop counter)
#   +0x74: saved LR
# ----------------------------------------------------------------------------
.globl hook_ip_pad_update
hook_ip_pad_update:
    stwu    r1, -0x70(r1)
    mflr    r0
    stw     r0, 0x74(r1)
    stw     r28, 0x54(r1)
    stw     r29, 0x58(r1)
    stw     r30, 0x5C(r1)
    stw     r31, 0x60(r1)

    bl      FN_IP_PAD_UPDATE
    stw     r3, 0x50(r1)
    cmpwi   r3, 0
    beq     .Lip_done

    lis     r28, STATE_BASE@h
    ori     r28, r28, STATE_BASE@l
    bl      is_started_melee
    stw     r3, 0x18(r28)               # in_melee_active (engages Camera 0 zoom on frame 0)
    cmpwi   r3, 0
    beq     .Lip_done

    # Read all 4 GameCube ports via gfPadSystem::getGamePadStatus (exact same source ipPad just read)
    li      r29, 0                      # merged button bits (ports 0..3)
    li      r31, 0                      # port = 0..3
.Lip_pad_loop:
    lis     r3, G_GF_PAD_SYSTEM@ha
    lwz     r3, G_GF_PAD_SYSTEM@l(r3)
    cmpwi   r3, 0
    beq     .Lip_pad_done
    mr      r4, r31
    addi    r5, r1, 0x08                # &pad_buf
    bl      FN_GET_GAME_PAD
    lbz     r0, 0x40(r1)                # pad_buf[0x38] == gfPadError
    cmpwi   r0, 0
    bne     .Lip_pad_next
    lwz     r0, 0x08(r1)                # pad_buf.buttons
    or      r29, r29, r0
.Lip_pad_next:
    addi    r31, r31, 1
    cmpwi   r31, 4
    blt     .Lip_pad_loop

.Lip_pad_done:
    stw     r29, 0x10(r28)              # telemetry: last_buttons (for frame F)

    # Update latched background color for frame F: default white, X -> white, else A -> black
    lwz     r30, 0x08(r28)              # quad_color
    cmpwi   r30, 0
    bne     .Lip_check_btns
    li      r30, -1                     # 0xFFFFFFFF (pure white)

.Lip_check_btns:
    andi.   r0, r29, BTN_X
    beq     .Lip_check_a
    li      r30, -1                     # 0xFFFFFFFF (pure white)
    b       .Lip_store_color
.Lip_check_a:
    andi.   r0, r29, BTN_A
    beq     .Lip_store_color
    li      r30, 0x00FF                 # 0x000000FF (pure black, opaque alpha)
.Lip_store_color:
    stw     r30, 0x08(r28)

.Lip_done:
    lwz     r3, 0x50(r1)
    lwz     r31, 0x60(r1)
    lwz     r30, 0x5C(r1)
    lwz     r29, 0x58(r1)
    lwz     r28, 0x54(r1)
    lwz     r0, 0x74(r1)
    mtlr    r0
    addi    r1, r1, 0x70
    blr

# ----------------------------------------------------------------------------
# Hook 5: Called in place of `bl fn_800374DC` (gfHomeMenu::render) at 0x800179B4,
# the final call of gfApplication::renderNormal (AFTER gfTaskScheduler::render,
# gfKeepFrameBuffer::render, and any P+ debug overlays draw frame F into EFB,
# and BEFORE frame F+1's GXCopyDisp copies frame F's EFB to XFB).
# Args: r3 = gfHomeMenu*, r4 = gfDraw*
# Stack layout (frame size 0x30):
#   +0x10: saved r28 (STATE_BASE)
#   +0x14: saved r29 (latched buttons)
#   +0x18: saved r30 (latched quad RGBA color for frame F)
#   +0x1C: saved r31 (loop counter / scratch)
#   +0x34: saved LR
# ----------------------------------------------------------------------------
.globl hook_post_render
hook_post_render:
    stwu    r1, -0x30(r1)
    mflr    r0
    stw     r0, 0x34(r1)
    stw     r28, 0x10(r1)
    stw     r29, 0x14(r1)
    stw     r30, 0x18(r1)
    stw     r31, 0x1C(r1)

    # Run original fn_800374DC(r3, r4) first (preserves GX projection for everything before us)
    bl      FN_HOME_MENU_RENDER

    lis     r28, STATE_BASE@h
    ori     r28, r28, STATE_BASE@l
    bl      is_started_melee
    stw     r3, 0x18(r28)               # in_melee_active
    cmpwi   r3, 0
    beq     .Lpr_done

    lwz     r29, 0x10(r28)              # last_buttons latched by hook_ip_pad_update

    # --- Step A: Boot-ready rumble pulse (up to 600 frames / 10s, stops early on input) ---
    lwz     r31, 0x04(r28)              # rumble_frames
    cmplwi  r31, RUMBLE_HOLD_FRAMES
    bgt     .Lrumble_done
    beq     .Lrumble_stop

    # If at least RUMBLE_MIN_FRAMES have elapsed and any button was pressed, stop rumble cleanly
    cmplwi  r31, RUMBLE_MIN_FRAMES
    blt     .Lrumble_on
    cmpwi   r29, 0
    bne     .Lrumble_stop

.Lrumble_on:
    addi    r0, r31, 1
    stw     r0, 0x04(r28)
    lwz     r11, 0x14(r28)
    addi    r11, r11, 1
    stw     r11, 0x14(r28)
    li      r31, 0
.Lrumble_on_loop:
    mr      r3, r31
    li      r4, 1
    bl      FN_PAD_CONTROL_MOTOR
    addi    r31, r31, 1
    cmpwi   r31, 4
    blt     .Lrumble_on_loop
    b       .Lrumble_done

.Lrumble_stop:
    li      r0, RUMBLE_HOLD_FRAMES + 1
    stw     r0, 0x04(r28)
    li      r31, 0
.Lrumble_off_loop:
    mr      r3, r31
    li      r4, 0
    bl      FN_PAD_CONTROL_MOTOR
    addi    r31, r31, 1
    cmpwi   r31, 4
    blt     .Lrumble_off_loop

.Lrumble_done:
    # Load frame F's synchronously latched background color (default pure white)
    lwz     r30, 0x08(r28)
    cmpwi   r30, 0
    bne     .Lhave_color
    li      r30, -1                     # 0xFFFFFFFF (pure white)
    stw     r30, 0x08(r28)
.Lhave_color:

    # Increment draw counter
    lwz     r11, 0x0C(r28)
    addi    r11, r11, 1
    stw     r11, 0x0C(r28)

    # --- Step B: Pure white/black background plane BEHIND the 3D stage & fighters ---
    # All normal-FOV 3D stage, skybox, fighter, lighting, VFX, and HUD draw calls have
    # already rendered into EFB. Using Camera 0's unmodified 3D projection & view matrix
    # (gfCamera::setGX), draw one Z-tested quad (GX_LESS, Z-write OFF) at Z = -120.0f
    # behind the playable stage, followed by four Z-test-OFF world-space matte quads at
    # Z = 0.0f outside the centered stage cutout (X in [-128, +128], Y in [-80, +160]).
    # Skyboxes, distant islands/ocean, outer stadium bleachers, and HUD outside the
    # miniature centered stage become pure #FFFFFF / #000000 with zero FOV distortion
    # while 100% of the stage's real 3D GPU workload still executes every frame.
    bl      FN_DRAW_PRIM_ENV

    li      r3, 0                       # GX_BM_NONE (direct overwrite)
    li      r4, 1                       # GX_BL_ONE
    li      r5, 0                       # GX_BL_ZERO
    li      r6, 0                       # GX_LO_CLEAR
    bl      FN_GX_SET_BLEND_MODE

    li      r3, 1
    bl      FN_GX_SET_COLOR_UPD
    li      r3, 1
    bl      FN_GX_SET_ALPHA_UPD

    li      r3, 0                       # GX_CULL_NONE
    bl      FN_GX_SET_CULL_MODE

    # Load Camera 0 (g_gfCameraManager->m_cameras[0]) unmodified 3D projection & view matrix
    lis     r3, G_GF_CAMERA_MANAGER@ha
    lwz     r3, G_GF_CAMERA_MANAGER@l(r3)
    cmpwi   r3, 0
    beq     .Lpr_restore_z
    bl      FN_CAM_SET_GX

    li      r3, 0
    li      r4, 0
    li      r5, 640
    li      r6, 528
    bl      FN_GX_SET_SCISSOR

    bl      FN_GX_CLEAR_VTX_DESC
    li      r3, 9                       # GX_VA_POS
    li      r4, 1                       # GX_DIRECT
    bl      FN_GX_SET_VTX_DESC
    li      r3, 11                      # GX_VA_CLR0
    li      r4, 1                       # GX_DIRECT
    bl      FN_GX_SET_VTX_DESC

    li      r3, 1                       # GX_VTXFMT1
    li      r4, 9                       # GX_VA_POS
    li      r5, 1                       # GX_POS_XYZ
    li      r6, 4                       # GX_F32
    li      r7, 0
    bl      FN_GX_SET_VTX_ATTR

    li      r3, 1                       # GX_VTXFMT1
    li      r4, 11                      # GX_VA_CLR0
    li      r5, 1                       # GX_CLR_RGBA
    li      r6, 5                       # GX_RGBA8
    li      r7, 0
    bl      FN_GX_SET_VTX_ATTR

    # Z-tested background pass: compare_enable=true, GX_LESS(1), update_enable=false
    li      r3, 1
    li      r4, 1
    li      r5, 0
    bl      FN_GX_SET_Z_MODE

    li      r3, 0x98                    # GX_TRIANGLESTRIP
    li      r4, 1                       # GX_VTXFMT1
    li      r5, 4                       # 4 vertices
    bl      FN_GX_BEGIN

    lis     r12, GX_FIFO_HI
    ori     r12, r12, GX_FIFO_LO
    lis     r5, 0xC743                  # -50000.0f (0xC7435000)
    ori     r5, r5, 0x5000
    lis     r6, 0x4743                  # +50000.0f (0x47435000)
    ori     r6, r6, 0x5000
.globl bg_z_plane_insn
bg_z_plane_insn:
    lis     r8, BG_Z_PLANE_HI_DEFAULT   # -120.0f behind full playable stage & Whispy Woods

    # V0: (-50000, +50000, Z_plane)
    stw     r5, 0(r12)
    stw     r6, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # V1: (-50000, -50000, Z_plane)
    stw     r5, 0(r12)
    stw     r5, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # V2: (+50000, +50000, Z_plane)
    stw     r6, 0(r12)
    stw     r6, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # V3: (+50000, -50000, Z_plane)
    stw     r6, 0(r12)
    stw     r5, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # Step B2: Four Z-test-OFF world-space matte quads at Z = 0.0f around the centered
    # playable stage cutout (X in [-128, +128], Y in [-80, +160]).
    li      r3, 0                       # compare_enable = false
    li      r4, 7                       # GX_ALWAYS
    li      r5, 0                       # update_enable = false
    bl      FN_GX_SET_Z_MODE

    li      r3, 0x80                    # GX_QUADS
    li      r4, 1                       # GX_VTXFMT1
    li      r5, 16                      # 4 quads * 4 vertices
    bl      FN_GX_BEGIN

    lis     r12, GX_FIFO_HI
    ori     r12, r12, GX_FIFO_LO
    lis     r7, 0xC743                  # -50000.0f
    ori     r7, r7, 0x5000
    lis     r8, 0x4743                  # +50000.0f
    ori     r8, r8, 0x5000
    lis     r9, MATTE_X_NEG_HI          # -128.0f
    lis     r10, MATTE_X_POS_HI         # +128.0f
    li      r11, 0                      # Z = 0.0f

    # Left matte: X in [-50000, -128], Y in [-50000, +50000]
    mr      r3, r7
    mr      r4, r9
    mr      r5, r8
    mr      r6, r7
    bl      emit_quad_z0

    # Right matte: X in [+128, +50000], Y in [-50000, +50000]
    mr      r3, r10
    mr      r4, r8
    mr      r5, r8
    mr      r6, r7
    bl      emit_quad_z0

    # Top matte: X in [-128, +128], Y in [+160, +50000]
    mr      r3, r9
    mr      r4, r10
    mr      r5, r8
    lis     r6, MATTE_Y_TOP_HI
    bl      emit_quad_z0

    # Bottom matte: X in [-128, +128], Y in [-50000, -80]
    mr      r3, r9
    mr      r4, r10
    lis     r5, MATTE_Y_BOT_HI
    mr      r6, r7
    bl      emit_quad_z0

.Lpr_restore_z:
    # Restore Z-write enabled so next frame's GXCopyDisp EFB Z-clear works cleanly
    li      r3, 0
    li      r4, 7                       # GX_ALWAYS
    li      r5, 1                       # update_enable = true
    bl      FN_GX_SET_Z_MODE

.Lpr_done:
    lwz     r31, 0x1C(r1)
    lwz     r30, 0x18(r1)
    lwz     r29, 0x14(r1)
    lwz     r28, 0x10(r1)
    lwz     r0, 0x34(r1)
    mtlr    r0
    addi    r1, r1, 0x30
    blr

# ----------------------------------------------------------------------------
# Internal leaf helper: emit_quad_z0
# Emits 4 XYZ+RGBA8 vertices for one GX_QUADS rectangle at Z = r11 (0.0f).
# Args: r3 = x0, r4 = x1, r5 = y_top, r6 = y_bot, r11 = z, r12 = GX_FIFO, r30 = rgba.
# Clobbers nothing (leaf helper; preserves r7..r12, r30).
# ----------------------------------------------------------------------------
emit_quad_z0:
    stw     r3, 0(r12)
    stw     r5, 0(r12)
    stw     r11, 0(r12)
    stw     r30, 0(r12)

    stw     r4, 0(r12)
    stw     r5, 0(r12)
    stw     r11, 0(r12)
    stw     r30, 0(r12)

    stw     r4, 0(r12)
    stw     r6, 0(r12)
    stw     r11, 0(r12)
    stw     r30, 0(r12)

    stw     r3, 0(r12)
    stw     r6, 0(r12)
    stw     r11, 0(r12)
    stw     r30, 0(r12)
    blr

# ----------------------------------------------------------------------------
# Hook 6: gfCamera::calc entry (0x80018778, orig 0x9421FE70 `stwu r1, -400(r1)`)
# Args: r3 = gfCamera*
# Pulls Camera 0 eye straight back from origin to (0, 0, +1536) looking at
# (0, 0, 0) during active scMelee without modifying FOV (+0xD8). Keeps the full
# miniature 3D stage and fighters cleanly centered at origin above ~99% pure
# white/black background.
# ----------------------------------------------------------------------------
.globl hook_cam_calc
hook_cam_calc:
    lis     r11, STATE_BASE@h
    ori     r11, r11, STATE_BASE@l
    lwz     r12, 0x18(r11)              # in_melee_active
    cmpwi   r12, 0
    beq     .Lcc_orig

    lis     r12, G_GF_CAMERA_MANAGER@ha
    lwz     r12, G_GF_CAMERA_MANAGER@l(r12)
    cmpw    r3, r12                     # Camera 0 only
    bne     .Lcc_orig

    li      r11, 0                      # 0.0f
    stw     r11, 0x60(r3)               # m_targetPos.x = 0.0f
    stw     r11, 0x64(r3)               # m_targetPos.y = 0.0f
    stw     r11, 0x68(r3)               # m_targetPos.z = 0.0f
    stw     r11, 0x6C(r3)               # m_centerPos.x = 0.0f
    stw     r11, 0x70(r3)               # m_centerPos.y = 0.0f

    lis     r11, CAM_EYE_Z_HI           # +1536.0f
    stw     r11, 0x74(r3)               # m_centerPos.z = +1536.0f (origin zoom-out)

    # Clear cached-dir (0x04) & rotate (0x20) bits and set target+center (0x03)
    # so gfCamera::calc computes the exact look-at matrix with unmodified FOV
    lhz     r11, 0xF8(r3)
    andi.   r11, r11, 0xFFDB
    ori     r11, r11, 0x0003
    sth     r11, 0xF8(r3)

.Lcc_orig:
    stwu    r1, -400(r1)
    b       FN_CAM_CALC_CONT

str_sqVsMelee:
    .asciz  "sqVsMelee"
    .balign 4
