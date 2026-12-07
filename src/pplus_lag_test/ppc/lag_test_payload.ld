/* Linker script for Project+ 3.2.1 (RSBE01 rev 2) lag-test payload. */
ENTRY(_start)

/* Verified RSBE01 rev 2 fixed DOL / resident sora_scene addresses */
FN_SET_NEXT_SEQ_CONT   = 0x8002D648;
FN_INIT_SEL_CHAR_DATA  = 0x8004D010;
FN_GET_ITEM_SWITCH     = 0x8004E5CC;
FN_SQVSMELEE_SETUP     = 0x806DCE94;
FN_SQVSMELEE_LOOP      = 0x806DCE70;
FN_PAD_CONTROL_MOTOR   = 0x802162A4;
FN_GET_GAME_PAD        = 0x8002AC54;
FN_IP_PAD_UPDATE       = 0x8004A9EC;
FN_HOME_MENU_RENDER    = 0x800374DC;

FN_DRAW_PRIM_ENV       = 0x8001A5C0;
FN_CAM_SET_GX          = 0x80018DE4;
FN_CAM_CALC_CONT       = 0x8001877C;
FN_GX_SET_Z_MODE       = 0x801F4774;
FN_GX_SET_BLEND_MODE   = 0x801F46CC;
FN_GX_SET_COLOR_UPD    = 0x801F471C;
FN_GX_SET_ALPHA_UPD    = 0x801F4748;
FN_GX_SET_CULL_MODE    = 0x801F136C;
FN_GX_SET_SCISSOR      = 0x801F5500;
FN_GX_CLEAR_VTX_DESC   = 0x801EFB10;
FN_GX_SET_VTX_DESC     = 0x801EF280;
FN_GX_SET_VTX_ATTR     = 0x801EFB44;
FN_GX_BEGIN            = 0x801F1088;

SECTIONS {
    . = 0x80003900;
    .text : {
        *(.text*)
        *(.rodata*)
    }
    /DISCARD/ : { *(.comment) *(.eh_frame) *(.gnu.attributes) }
}
