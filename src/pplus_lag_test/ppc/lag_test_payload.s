# Project+ 3.2.1 (RSBE01 rev 2) Lossless Adapter Lag Test Payload
#
# Assembled at fixed unused MEM1 scratch space 0x80003900 and installed via
# Dolphin [OnFrame] conditional patches (GameSettings/RSBE01.ini) or conditional
# Wii Gecko codes appended to an isolated EmissaryRecomp RSBE01.gct (zero SD
# card mutation).
#
# Runtime state block at 0x80003F80 (untouched by [OnFrame], zero-initialized):
#   +0x00: u32 boot_redirected (0 -> 1 after sqBoot redirects to sqVsMelee)
#   +0x04: u32 rumble_frames   (frames elapsed in started scMelee)
#   +0x08: u32 quad_color      (0 = init->white, 0xFFFFFFFF white, 0x000000FF black)
#   +0x0C: u32 quad_draws      (count of full-screen quads rendered)
#   +0x10: u32 last_buttons    (last ports 0..3 gfPadStatus button mask read)
#   +0x14: u32 rumble_pulses   (count of PADControlMotor on-bursts issued)
#   +0x18: u32 in_melee_active (1 while in started scMelee, 0 otherwise)
#   +0x1C: f32 cam_fov_scratch (scratch float slot for camera FOV override)
#
# Six conditional hook sites (RSBE01 rev 2):
#   1. 0x8002D644 (gfSceneManager::setNextSequence + 4, orig 0x7C0802A6 mflr r0):
#      b hook_set_next_seq       - boot straight into sqVsMelee (placed +4 past
#                                  prologue so Syringe hooks at 0x8002D640 stay intact)
#   2. 0x806DCE28 (sqVsMelee::setNext state 15, resident sora_scene, orig 0x93AF0008):
#      b hook_sqvsmelee_state15  - skip CSS/SSS -> 2P Human 99-stock infinite-time stage + ASL
#   3. 0x80110310..0x80110314 (scMelee pause input check, orig 0x3CA08046, 0x38A5D908):
#      li r3, 0; blr             - suppress pause against adapter setup macro
#   4. 0x80023FE0 (bl GXCopyDisp in fn_80023ECC, orig 0x481CDD45):
#      bl hook_gx_copy_disp      - boot-ready rumble + stage-visible white/black background
#   5. 0x80019438 (gfCamera::setG3DCamera, orig 0xEC200072 fmuls f1,f0,f1):
#      b hook_cam_g3d_fov        - zoom out 3D stage camera (80 deg) keeping all draw calls
#   6. 0x80018E80 (gfCamera::setGX, orig 0xEC210032 fmuls f1,f1,f0):
#      b hook_cam_gx_fov         - keep direct-GX 3D camera aligned with zoomed-out stage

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
.equ STAGE_DEFAULT,         0x01       # Battlefield (with ASL MR -> Battlefield Duel 64)
.equ STAGE_ASL_DEFAULT,     0x4000     # MR alt mask -> STGBATTLEFIELD_MR_BF_DUEL.pac
.equ CHAR_MARIO,            0x00
.equ CHAR_FOX,              0x07
.equ VERSUS_STOCKS,         99         # 99 stocks (matches LAM2 Melee ruleset)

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
# Hook 4: Called in place of `bl GXCopyDisp` at 0x80023FE0
# Args: r3 = dest XFB ptr, r4 = GXBool clear
# Stack layout (frame size 0x80):
#   +0x08..+0x47: gfPadStatus temp buffer (0x40 bytes)
#   +0x50: saved r3 (xfb_ptr)
#   +0x54: saved r4 (clear)
#   +0x58: saved r28 (STATE_BASE)
#   +0x5C: saved r29 (buttons OR)
#   +0x60: saved r30 (quad RGBA color)
#   +0x64: saved r31 (loop counter / scratch)
#   +0x84: saved LR
# ----------------------------------------------------------------------------
.globl hook_gx_copy_disp
hook_gx_copy_disp:
    stwu    r1, -0x80(r1)
    mflr    r0
    stw     r0, 0x84(r1)
    stw     r3, 0x50(r1)
    stw     r4, 0x54(r1)
    stw     r28, 0x58(r1)
    stw     r29, 0x5C(r1)
    stw     r30, 0x60(r1)
    stw     r31, 0x64(r1)

    # Default in_melee_active = 0 until verified inside started scMelee
    lis     r28, STATE_BASE@h
    ori     r28, r28, STATE_BASE@l
    li      r0, 0
    stw     r0, 0x18(r28)

    # Check if current scene is started scMelee
    lis     r11, G_GF_SCENE_MANAGER@ha
    lwz     r11, G_GF_SCENE_MANAGER@l(r11)
    cmpwi   r11, 0
    beq     .Ldo_copy_disp
    lwz     r12, 0x04(r11)              # curScene
    cmpwi   r12, 0
    beq     .Ldo_copy_disp
    lwz     r11, 0x00(r12)              # curScene->name
    cmpwi   r11, 0
    beq     .Ldo_copy_disp
    lwz     r0, 0x00(r11)
    lis     r12, 0x7363                 # "sc"
    ori     r12, r12, 0x4D65            # "Me"
    cmpw    r0, r12
    bne     .Ldo_copy_disp
    lwz     r0, 0x04(r11)
    lis     r12, 0x6C65                 # "le"
    ori     r12, r12, 0x6500            # "e\0" (excludes "scMemoryChange")
    cmpw    r0, r12
    bne     .Ldo_copy_disp

    # Verify match has started (stOperatorRuleMelee+0xDF != 0)
    lis     r12, G_GF_SCENE_MANAGER@ha
    lwz     r12, G_GF_SCENE_MANAGER@l(r12)
    lwz     r12, 0x04(r12)              # curScene
    lwz     r11, 0x54(r12)              # scMelee->m_operatorRule
    cmpwi   r11, 0
    beq     .Ldo_copy_disp
    lbz     r0, 0xDF(r11)
    cmpwi   r0, 0
    beq     .Ldo_copy_disp

    # Mark started scMelee active so camera zoom-out hooks engage cleanly
    li      r0, 1
    stw     r0, 0x18(r28)

    # --- Step A: Read all 4 GameCube ports via gfPadSystem::getGamePadStatus ---
    li      r29, 0                      # merged button bits (ports 0..3)
    li      r31, 0                      # port = 0..3
.Lpad_loop:
    lis     r3, G_GF_PAD_SYSTEM@ha
    lwz     r3, G_GF_PAD_SYSTEM@l(r3)
    cmpwi   r3, 0
    beq     .Lpad_done
    mr      r4, r31
    addi    r5, r1, 0x08                # &pad_buf
    bl      FN_GET_GAME_PAD
    lbz     r0, 0x40(r1)                # pad_buf[0x38] == gfPadError
    cmpwi   r0, 0
    bne     .Lpad_next
    lwz     r0, 0x08(r1)                # pad_buf.buttons
    or      r29, r29, r0
.Lpad_next:
    addi    r31, r31, 1
    cmpwi   r31, 4
    blt     .Lpad_loop

.Lpad_done:
    stw     r29, 0x10(r28)              # telemetry: last_buttons

    # --- Step B: Boot-ready rumble pulse (up to 600 frames / 10s, stops early on input) ---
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
    # Turn motor ON for ports 0..3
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
    # Update latched background color: default white, X -> white, else A -> black
    lwz     r30, 0x08(r28)              # quad_color
    cmpwi   r30, 0
    bne     .Lcheck_btns
    li      r30, -1                     # 0xFFFFFFFF (pure white)

.Lcheck_btns:
    andi.   r0, r29, BTN_X
    beq     .Lcheck_a
    li      r30, -1                     # 0xFFFFFFFF (pure white)
    b       .Lstore_color
.Lcheck_a:
    andi.   r0, r29, BTN_A
    beq     .Lstore_color
    li      r30, 0x00FF                 # 0x000000FF (pure black, opaque alpha)
.Lstore_color:
    stw     r30, 0x08(r28)

    # Increment draw counter
    lwz     r11, 0x0C(r28)
    addi    r11, r11, 1
    stw     r11, 0x0C(r28)

    # --- Step C: Zoomed-out stage-visible pure white/black background (zero colored bars) ---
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

    bl      FN_DRAW_COORD_2D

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

    # Pass 1: Z-tested full-screen sky replacement (GX_TRUE, GX_LESS=1, update=false)
    # In gfDrawCoord2D (ortho 0..640 x 0..480, near=1, far=60000), z=-59800.0f maps to
    # z_ndc ~= 0.99667, painting the skybox pure white/black while keeping the 3D stage,
    # platforms, fighters, and HUD completely drawn on top.
    li      r3, 1                       # compare_enable = true
    li      r4, 1                       # GX_LESS
    li      r5, 0                       # update_enable = false
    bl      FN_GX_SET_Z_MODE

    li      r3, 0x98                    # GX_TRIANGLESTRIP
    li      r4, 1                       # GX_VTXFMT1
    li      r5, 4                       # 4 vertices
    bl      FN_GX_BEGIN

    lis     r12, GX_FIFO_HI
    ori     r12, r12, GX_FIFO_LO
    li      r5, 0                       #    0.0f
    lis     r6, 0x4420                  #  640.0f
    lis     r7, 0x43F0                  #  480.0f
    lis     r8, 0xC769                  # -59800.0f (0xC7699800)
    ori     r8, r8, 0x9800

    stw     r5, 0(r12)
    stw     r5, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    stw     r5, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    stw     r6, 0(r12)
    stw     r5, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    stw     r6, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # Pass 2: Pure white/black outer perimeter cleanup (Left 0..150, Right 490..640,
    # Top 0..136, Bottom 424..480) to erase wide-FOV skybox dome rims with ZERO colored
    # overlays or contamination while keeping the zoomed-out 3D stage & fighters intact.
    li      r3, 0                       # compare_enable = false
    li      r4, 7                       # GX_ALWAYS
    li      r5, 1                       # update_enable = true (keeps copy-clear Z working)
    bl      FN_GX_SET_Z_MODE

    li      r3, 0x80                    # GX_QUADS
    li      r4, 1                       # GX_VTXFMT1
    li      r5, 16                      # 4 quads * 4 vertices
    bl      FN_GX_BEGIN

    lis     r12, GX_FIFO_HI
    ori     r12, r12, GX_FIFO_LO
    lis     r8, 0xC000                  # -2.0f
    li      r9, 0                       #  0.0f

    # Quad 1: Left border (0..150, 0..480)
    lis     r6, 0x4316                  # 150.0f
    lis     r7, 0x43F0                  # 480.0f
    stw     r9, 0(r12)
    stw     r9, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r6, 0(r12)
    stw     r9, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r6, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r9, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # Quad 2: Right border (490..640, 0..480)
    lis     r5, 0x43F5                  # 490.0f
    lis     r6, 0x4420                  # 640.0f
    stw     r5, 0(r12)
    stw     r9, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r6, 0(r12)
    stw     r9, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r6, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r5, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # Quad 3: Top border (150..490, 0..136)
    lis     r5, 0x4316                  # 150.0f
    lis     r6, 0x43F5                  # 490.0f
    lis     r7, 0x4308                  # 136.0f
    stw     r5, 0(r12)
    stw     r9, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r6, 0(r12)
    stw     r9, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r6, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r5, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # Quad 4: Bottom border (150..490, 424..480)
    lis     r9, 0x43D4                  # 424.0f
    lis     r7, 0x43F0                  # 480.0f
    stw     r5, 0(r12)
    stw     r9, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r6, 0(r12)
    stw     r9, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r6, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)
    stw     r5, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

.Ldo_copy_disp:
    lwz     r3, 0x50(r1)
    lwz     r4, 0x54(r1)
    bl      FN_GX_COPY_DISP

    lwz     r31, 0x64(r1)
    lwz     r30, 0x60(r1)
    lwz     r29, 0x5C(r1)
    lwz     r28, 0x58(r1)
    lwz     r0, 0x84(r1)
    mtlr    r0
    addi    r1, r1, 0x80
    blr

# ----------------------------------------------------------------------------
# Hook 5: gfCamera::setG3DCamera perspective FOV multiply (0x80019438, orig 0xEC200072)
# r30 = stack copy of gfCamera; Camera 0 uses far >= 100000.0f (300000.0f on stages,
# vs 60000.0f on secondary cameras). Widens vertical FOV to 80 deg while keeping all
# 3D stage & fighter draw calls running normally.
# ----------------------------------------------------------------------------
.globl hook_cam_g3d_fov
hook_cam_g3d_fov:
    fmuls   f1, f0, f1                  # displaced original instruction
    lis     r11, STATE_BASE@h
    ori     r11, r11, STATE_BASE@l
    lwz     r0, 0x18(r11)               # in_melee_active
    cmpwi   r0, 0
    beq     .Lg3d_fov_done
    lwz     r0, 0xE0(r30)               # cam->far float bits
    lis     r12, 0x47C3                 # ~100000.0f
    cmplw   r0, r12
    blt     .Lg3d_fov_done
    lis     r0, 0x42A0                  # 80.0f vertical FOV
    stw     r0, 0x1C(r11)
    lfs     f1, 0x1C(r11)
.Lg3d_fov_done:
    b       FN_CAM_G3D_CONT

# ----------------------------------------------------------------------------
# Hook 6: gfCamera::setGX perspective FOV multiply (0x80018E80, orig 0xEC210032)
# Keeps direct-GX 3D elements aligned with zoomed-out Camera 0.
# ----------------------------------------------------------------------------
.globl hook_cam_gx_fov
hook_cam_gx_fov:
    fmuls   f1, f1, f0                  # displaced original instruction
    lis     r11, STATE_BASE@h
    ori     r11, r11, STATE_BASE@l
    lwz     r0, 0x18(r11)               # in_melee_active
    cmpwi   r0, 0
    beq     .Lgx_fov_done
    lis     r12, G_GF_CAMERA_MANAGER@ha
    lwz     r12, G_GF_CAMERA_MANAGER@l(r12)
    cmpw    r31, r12                    # Camera 0 only
    bne     .Lgx_fov_done
    lis     r0, 0x42A0                  # 80.0f vertical FOV
    stw     r0, 0x1C(r11)
    lfs     f1, 0x1C(r11)
.Lgx_fov_done:
    b       FN_CAM_GX_CONT

str_sqVsMelee:
    .asciz  "sqVsMelee"
    .balign 4
