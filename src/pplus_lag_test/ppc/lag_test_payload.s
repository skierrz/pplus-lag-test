# Project+ 3.2.1 (RSBE01 rev 2) Lossless Adapter Lag Test Payload
#
# Assembled at fixed unused MEM1 scratch space 0x80003900 and installed via
# Dolphin [OnFrame] conditional patches in GameSettings/RSBE01.ini (zero SD
# card mutation).
#
# Runtime state block at 0x80003F80 (untouched by [OnFrame], zero-initialized):
#   +0x00: u32 boot_redirected (0 -> 1 after sqBoot redirects to sqTraining)
#   +0x04: u32 rumble_frames   (frames elapsed in started scMelee)
#   +0x08: u32 quad_color      (0 = init->white, 0xFFFFFFFF white, 0x000000FF black)
#   +0x0C: u32 quad_draws      (count of full-screen quads rendered)
#   +0x10: u32 last_buttons    (last P1|P2 gfPadStatus button mask read)
#   +0x14: u32 rumble_pulses   (count of PADControlMotor on-bursts issued)
#
# Four conditional hook sites (RSBE01 rev 2):
#   1. 0x8002D640 (gfSceneManager::setNextSequence, orig 0x9421FFE0):
#      b hook_set_next_seq       - boot straight into sqTraining
#   2. 0x806F15A4 (sqTraining::setNext state 0, resident sora_scene, orig 0x93CF0008):
#      b hook_sqtraining_state0  - skip CSS/SSS -> Mario vs Fox on Final Destination
#   3. 0x80110310..0x80110314 (Training pause check, orig 0x3CA08046, 0x38A5D908):
#      li r3, 0; blr             - suppress pause against adapter setup macro
#   4. 0x80023FE0 (bl GXCopyDisp in fn_80023ECC, orig 0x481CDD45):
#      bl hook_gx_copy_disp      - boot-ready rumble + frame-accurate white/black quad

.equ PAYLOAD_BASE,          0x80003900
.equ STATE_BASE,            0x80003F80

# Verified RSBE01 rev 2 global data pointers (function targets in lag_test_payload.ld)
.equ G_GF_PAD_SYSTEM,       0x805A0040
.equ G_GF_SCENE_MANAGER,    0x805A0060
.equ G_GAME_GLOBAL,         0x805A00E0

.equ GX_FIFO_HI,            0xCC00
.equ GX_FIFO_LO,            0x8000

.equ RUMBLE_HOLD_FRAMES,    120        # ~2.0 s boot-ready rumble pulse
.equ STAGE_FD,              0x02       # Final Destination
.equ CHAR_MARIO,            0x00
.equ CHAR_FOX,              0x07

.equ BTN_A,                 0x0100
.equ BTN_X,                 0x0400

.section .text
.globl _start
_start:

# ----------------------------------------------------------------------------
# Hook 1: gfSceneManager::setNextSequence (0x8002D640)
# Args: r3 = gfSceneManager*, r4 = const char* seqName, r5 = int arg
# Redirects sqBoot's first sequence transition to "sqTraining", arg = 0.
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

    # Mark redirected and switch target to "sqTraining", arg = 0
    li      r0, 1
    stw     r0, 0x00(r11)
    lis     r4, str_sqTraining@h
    ori     r4, r4, str_sqTraining@l
    li      r5, 0

.Lseq_orig:
    stwu    r1, -32(r1)                 # displaced original instruction at 0x8002D640
    b       FN_SET_NEXT_SEQ_CONT

# ----------------------------------------------------------------------------
# Hook 2: sqTraining::setNext state 0 (0x806F15A4)
# Invariants from sqTraining::setNext prologue:
#   r14 = 7 (scMelee state), r15 = this, r22 = 0, r23 = 0x805A0000, r30 = 1
# Populates gmSelCharData (P1 Mario human, P2 Fox CPU), runs
# sqTraining::setupMelee (0x806F1948) with Final Destination (0x02), assigns
# GC Port 1 to P1 in gmGlobalModeMelee (+0x9F), and loops to 0x806F1924.
# ----------------------------------------------------------------------------
.globl hook_sqtraining_state0
hook_sqtraining_state0:
    lwz     r3, 0x00E0(r23)             # g_GameGlobal
    lwz     r3, 0x0010(r3)              # gmSelCharData

    # P1 (+0xB8): Mario (0x00), Human (0), Costume 0, Controller 1 (GC Port 1)
    li      r5, CHAR_MARIO
    stb     r5, 0x00B8(r3)
    li      r5, 0
    stb     r5, 0x00B9(r3)
    stb     r5, 0x00BD(r3)
    li      r5, 1
    stb     r5, 0x00BF(r3)

    # P2 (+0x114): Fox (0x07), CPU (1), Costume 0
    li      r5, CHAR_FOX
    stb     r5, 0x0114(r3)
    li      r5, 1
    stb     r5, 0x0115(r3)
    li      r5, 0
    stb     r5, 0x0119(r3)

    # Set sqTraining state=1 (scMemoryChange), nextState=7 (scMelee), arg=0 (melee heap)
    stw     r30, 0x0008(r15)
    stw     r14, 0x000C(r15)
    stb     r22, 0x0010(r15)

    # Call sqTraining::setupMelee(this, STAGE_FD)
    mr      r3, r15
    li      r4, STAGE_FD
    bl      FN_SQTRAINING_SETUP

    # Assign GC Port 1 (controllerNo = 1) to P1 in gmGlobalModeMelee (+0x98 + 0x07)
    lwz     r3, 0x00E0(r23)             # g_GameGlobal
    lwz     r3, 0x0008(r3)              # gmGlobalModeMelee
    li      r5, 1
    stb     r5, 0x009F(r3)

    li      r16, 1
    b       FN_SQTRAINING_LOOP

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

    # State pointer in r28
    lis     r28, STATE_BASE@h
    ori     r28, r28, STATE_BASE@l

    # --- Step A: Boot-ready rumble pulse (frames 0..119 ON, frame 120 OFF) ---
    lwz     r31, 0x04(r28)              # rumble_frames
    cmplwi  r31, RUMBLE_HOLD_FRAMES
    bgt     .Lrumble_done
    beq     .Lrumble_stop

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
    addi    r0, r31, 1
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
    # --- Step B: Read P1 & P2 game pads via gfPadSystem::getGamePadStatus ---
    li      r29, 0                      # merged button bits
    li      r31, 0                      # port = 0..1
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
    cmpwi   r31, 2
    blt     .Lpad_loop

.Lpad_done:
    stw     r29, 0x10(r28)              # telemetry: last_buttons

    # Update latched quad color: default white, X -> white, A -> black
    lwz     r30, 0x08(r28)              # quad_color
    cmpwi   r30, 0
    bne     .Lcheck_btns
    li      r30, -1                     # 0xFFFFFFFF (pure white)

.Lcheck_btns:
    andi.   r0, r29, BTN_X
    beq     .Lcheck_a
    li      r30, -1                     # 0xFFFFFFFF (pure white)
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

    # --- Step C: Render full-screen solid quad into EFB before GXCopyDisp ---
    bl      FN_DRAW_PRIM_ENV

    li      r3, 0                       # compare_enable = false
    li      r4, 7                       # GX_ALWAYS
    li      r5, 1                       # update_enable = true (keeps copy-clear Z working)
    bl      FN_GX_SET_Z_MODE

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

    li      r3, 0x98                    # GX_TRIANGLESTRIP
    li      r4, 1                       # GX_VTXFMT1
    li      r5, 4                       # 4 vertices
    bl      FN_GX_BEGIN

    # Write 4 vertices to GX FIFO 0xCC008000 using raw IEEE-754 bits (no FPRs touched)
    # Bounds (-200..840, -200..680) cover both 4:3 and 16:9 ortho cameras completely.
    lis     r12, GX_FIFO_HI
    ori     r12, r12, GX_FIFO_LO
    lis     r5, 0xC348                  # -200.0f
    lis     r6, 0x4452                  #  840.0f
    lis     r7, 0x442A                  #  680.0f
    li      r8, 0                       #    0.0f

    # v0: (-200, -200, 0, color)
    stw     r5, 0(r12)
    stw     r5, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # v1: (-200, 680, 0, color)
    stw     r5, 0(r12)
    stw     r7, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # v2: (840, -200, 0, color)
    stw     r6, 0(r12)
    stw     r5, 0(r12)
    stw     r8, 0(r12)
    stw     r30, 0(r12)

    # v3: (840, 680, 0, color)
    stw     r6, 0(r12)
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

str_sqTraining:
    .asciz  "sqTraining"
    .balign 4
