/* Steam Complete Edition 1.2.0.59. Sample natives on the game's script tick. */
#define _CRT_RAND_S
#include <windows.h>
#include <xinput.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "explode.h"
#include "radio.h"

#define EXPORT __declspec(dllexport)
#define SCRIPT_CALL 0x1C2A23
#define SCRIPT_TICK 0x5431F0
#define FIND_NATIVE 0x46FCE0
#define PLAYER_FOCUS 0xC36F14
#define PLAYERS 0xDA8808
#define EPISODE 0xDD6FD4
#define USER_PAUSE 0xD73590
#define SCRIPT_PAUSE 0xD73591
#define XINPUT_STATE_PROC 0x14B7DC0
#define XINPUT_CAPS_PROC 0x14B8028
#define CAMERA_FRAME_CALL 0x83E393
#define CAMERA_COPY_ROTATION 0x83E650
#define PROCESS_LINE_OF_SIGHT 0x653770
#define PLAYER_MAX_HEALTH 0x556
#define PLAYER_PED 0x598
#define PED_HEALTH 0x1F0
#define PED_FLAGS 0x118
#define PED_INVINCIBLE 0x400
#define PED_WANTED_OWNER 0x228
#define WANTED_IGNORE_FLAGS 0xCA
#define WANTED_LEVEL 0x3F4
#define IGNORE_POLICE 1
#define IGNORE_EVERYONE 4

enum {
    WORLD_LOADED = 1, WORLD_BLOCKED = 2, WORLD_VEHICLE = 4,
    WORLD_AIRBORNE = 8, WORLD_WATER = 16, WORLD_MISSION = 32,
    WORLD_SAVING = 64, WORLD_AUTOSAVE_OFF = 128, WORLD_CAMERA = 256, WORLD_INPUT = 512,
    WORLD_RESPAWNING = 1024, WORLD_PROTECTED = 2048, WORLD_FRIENDLY = 4096
};

enum {
    GET_PLAYER_ID = 0x62E319C6, GET_PLAYER_CHAR = 0x511454A9,
    IS_PLAYER_PLAYING = 0x08274BA4, IS_PLAYER_CONTROL_ON = 0x30CD2F1F,
    IS_CHAR_IN_ANY_CAR = 0x71184DA3, IS_CHAR_IN_AIR = 0x23C15141,
    IS_CHAR_IN_WATER = 0x7B1F0130, IS_SCREEN_FADED_IN = 0x5E0713B2,
    IS_CHAR_DEAD = 0x6A6B4F18, GET_INTERIOR_FROM_CHAR = 0x028227F7,
    GET_GAME_CAM = 0x0B2A2801, GET_CAM_ROT = 0x51A06698,
    GET_GAME_TIMER = 0x022B2DA9, GET_MISSION_FLAG = 0x2BC64736,
    GET_TIME_OF_DAY = 0x384B3876, GET_CURRENT_DAY_OF_WEEK = 0x39FD432B,
    GET_CURRENT_WEATHER = 0x27E421EA, GET_NAME_OF_ZONE = 0x25442DF7,
    FIND_STREET_NAME_AT_POSITION = 0x49763A4F,
    GET_STRING_FROM_TEXT_FILE = 0x332F0E9A, GET_STRING_FROM_HASH_KEY = 0x16E14EA4,
    GET_AUDIBLE_MUSIC_TRACK_TEXT_ID = 0x18246AC8, DOES_TEXT_LABEL_EXIST = 0x2A611607,
    IS_GAME_IN_CONTROL_OF_MUSIC = 0x4FF71989,
    IS_AUTO_SAVE_IN_PROGRESS = 0x601A5770, GET_IS_AUTOSAVE_OFF = 0x551C6295,
    DO_AUTO_SAVE = 0x09B85174, GET_INT_STAT = 0x48994D58, SET_INT_STAT = 0x1B64665B,
    GET_CHAR_COORDINATES = 0x2B5C06E6, GET_CAR_CHAR_IS_USING = 0x1B067237,
    SET_CAR_COORDINATES = 0x567B6C56, SET_CAR_FORWARD_SPEED = 0x65BB0060,
    REQUEST_COLLISION_AT_POSN = 0x12ED0BC9, LOAD_SCENE = 0x39F62BFB,
    SCRIPT_INSTANCE_COUNT = 0x5A1C52C7, SET_CHAR_COORDINATES = 0x689D0F5F,
    SET_CHAR_HEADING = 0x46B5523B, CLEAR_ROOM_FOR_CHAR = 0x405B16CF, SET_CAM_BEHIND_PED = 0x48740598,
    OVERRIDE_NEXT_RESTART = 0x27636B69,
    GET_CHAR_VELOCITY = 0x3B977FD4,
    SET_CHAR_VELOCITY = 0x07C76803, SET_CHAR_HEALTH = 0x575E2880,
    CLEAR_CHAR_TASKS_IMMEDIATELY = 0x3C116620,
    SET_CHAR_INVINCIBLE = 0x2A58578B, SET_EVERYONE_IGNORE_PLAYER = 0x059901B9,
    SET_POLICE_IGNORE_PLAYER = 0x619D51D3, CLEAR_WANTED_LEVEL = 0x205622AC
};

/* The base campaign's main script opens its bridge routes at tiers 2 and 3. */
enum { CITY_ACCESS_STAT = 363, CITY_ACCESS_ALL_ISLANDS = 3 };

typedef struct {
    uint32_t *result;
    uint32_t count;
    uint32_t *args;
    uint32_t vector_count;
    uintptr_t vector_outputs[4];
    float vectors[4][4];
} NativeContext;

typedef void (__cdecl *NativeHandler)(NativeContext *);
typedef NativeHandler (__stdcall *NativeLookup)(uint32_t);
typedef void (__cdecl *ScriptTick)(void);

typedef struct {
    int32_t weekday, clock_minutes, weather;
    char street[64], zone[64];
} Location;

typedef struct {
    uint32_t sequence, version, heartbeat, flags, episode, timer, ped, interior;
    float camera_heading, camera_pitch;
    int32_t city_access;
    float vertical_speed;
    Location location;
} World;

typedef struct {
    uint32_t request, heartbeat, completed, accepted;
} Save;

typedef struct {
    uint32_t request, heartbeat, completed, accepted;
    float x, y, z, heading;
} Checkpoint;

typedef struct {
    uint32_t version, status, game, enabled, heartbeat, buttons, mouse_x, mouse_y, frames, applied;
} Input;

typedef struct {
    uint32_t enabled, heartbeat, ready, active, frames;
    float eye[3];
} Camera;

typedef struct {
    uint32_t normal_jumps, high_jumps, boosts;
    float takeoff_speed, boosted_speed;
} Recovery;

typedef struct {
    uint32_t request, heartbeat, ped, player_pointer, completed, accepted;
} RespawnRequest;

typedef struct {
    uint32_t enabled, heartbeat;
} Modifier;

typedef DWORD (WINAPI *PadState)(DWORD, XINPUT_STATE *);
typedef DWORD (WINAPI *PadCaps)(DWORD, DWORD, XINPUT_CAPABILITIES *);
typedef void (__attribute__((thiscall)) *CopyRotation)(float *, const float *, uint32_t);

EXPORT volatile World GTWIVWorld = { .version = 4, .city_access = -1 };
EXPORT volatile Save GTWIVSave;
EXPORT volatile Checkpoint GTWIVCheckpoint;
EXPORT volatile Save GTWIVBootstrap;
EXPORT volatile Save GTWIVSpawn;
EXPORT volatile Input GTWInput = { .version = 1, .game = 5 };
EXPORT volatile Camera GTWIVCamera;
EXPORT volatile Recovery GTWIVRecovery;
EXPORT volatile uint32_t GTWIVLedgeReleases;
EXPORT volatile RespawnRequest GTWIVRespawn;
EXPORT volatile Modifier GTWIVProtection;
EXPORT volatile Modifier GTWIVPeaceful;
EXPORT volatile Modifier GTWCrowds;
EXPORT volatile Modifier GTWEnvironment[3]; /* weather, clock, traffic */
EXPORT ExplodeRequest GTWExplode;
EXPORT RadioState GTWRadio = {.protocol = 1, .game = 5};
EXPORT RadioTrack GTWRadioTrack;
static uintptr_t game;
static NativeLookup lookup;
static ScriptTick scripts;
static PadState original_pad_state;
static PadCaps original_pad_caps;
static BOOL input_playable;
static SHORT walk_axis, look_x, look_y;
static WORD pad_buttons;
static CopyRotation copy_rotation;
static volatile LONG eye_sequence;
static volatile BOOL eye_valid;
static volatile float camera_eye[3];
static uintptr_t protected_ped, peaceful_flags;
static uint8_t original_ignore;
static BOOL original_invincibility;
static BOOL respawning, respawn_unavailable;
static uint32_t respawn_started;
static float respawn_origin[3];

static BOOL input_leased(void)
{
    uint32_t heartbeat = GTWInput.heartbeat;
    return input_playable && GTWInput.enabled && heartbeat &&
           GetTickCount() - heartbeat < 500 &&
           !*(uint8_t *)(game + USER_PAUSE) && !*(uint8_t *)(game + SCRIPT_PAUSE);
}

static DWORD WINAPI read_pad(DWORD index, XINPUT_STATE *state)
{
    DWORD result = original_pad_state(index, state);
    if (index || !state || !input_leased())
        return result;
    if (result != ERROR_SUCCESS)
        memset(state, 0, sizeof(*state));
    if (walk_axis)
        state->Gamepad.sThumbLY = walk_axis;
    if (look_x)
        state->Gamepad.sThumbRX = look_x;
    if (look_y)
        state->Gamepad.sThumbRY = look_y;
    state->Gamepad.wButtons |= pad_buttons;
    state->dwPacketNumber += GTWInput.frames;
    GTWInput.applied++;
    return ERROR_SUCCESS;
}

static DWORD WINAPI read_pad_caps(DWORD index, DWORD flags, XINPUT_CAPABILITIES *caps)
{
    DWORD result = original_pad_caps(index, flags, caps);
    if (result == ERROR_SUCCESS || index || !caps || !input_leased())
        return result;
    memset(caps, 0, sizeof(*caps));
    caps->Type = XINPUT_DEVTYPE_GAMEPAD;
    caps->SubType = XINPUT_DEVSUBTYPE_GAMEPAD;
    return ERROR_SUCCESS;
}

static SHORT look_axis(int32_t delta)
{
    if (!delta)
        return 0;
    if (delta > 6) delta = 6;
    if (delta < -6) delta = -6;
    /* Even a one-count smoothed mouse step must clear the right-stick dead zone. */
    return (SHORT)(delta * 3250 + (delta > 0 ? 10500 : -10500));
}

static void update_pad(const World *world)
{
    static uint32_t last_x, last_y;
    PadState *state = (PadState *)(game + XINPUT_STATE_PROC);
    PadCaps *caps = (PadCaps *)(game + XINPUT_CAPS_PROC);
    if (GTWInput.status != 1 && *state && *caps) {
        HMODULE xinput = GetModuleHandleW(L"xinput9_1_0.dll");
        if (xinput && *state == (PadState)GetProcAddress(xinput, "XInputGetState") &&
            *caps == (PadCaps)GetProcAddress(xinput, "XInputGetCapabilities")) {
            original_pad_state = *state;
            original_pad_caps = *caps;
            *state = read_pad;
            *caps = read_pad_caps;
            GTWInput.status = 1;
        }
    }
    uint32_t unsafe = WORLD_BLOCKED | WORLD_VEHICLE | WORLD_MISSION | WORLD_SAVING;
    input_playable = (world->flags & WORLD_LOADED) && !(world->flags & unsafe);
    uint32_t x = GTWInput.mouse_x, y = GTWInput.mouse_y;
    int32_t dx = (int32_t)(x - last_x), dy = (int32_t)(last_y - y);
    last_x = x;
    last_y = y;
    walk_axis = look_x = look_y = 0;
    pad_buttons = 0;
    GTWInput.frames++;
    if (!input_leased())
        return;
    uint32_t direction = GTWInput.buttons & 3;
    if (direction == 1) walk_axis = 16500;
    if (GTWInput.buttons & (4 | 32 | 64))
        pad_buttons = XINPUT_GAMEPAD_X;
    if ((GTWInput.buttons & 8) && (world->flags & WORLD_AIRBORNE) && !(world->flags & WORLD_WATER)) {
        walk_axis = -16500;
        pad_buttons = XINPUT_GAMEPAD_B;
    }
    look_x = look_axis(dx);
    look_y = look_axis(dy);
}

static BOOL redirect_call(uint32_t rva, uint32_t expected, uintptr_t target)
{
    uint8_t *site = (uint8_t *)(game + rva);
    uint32_t displacement;
    memcpy(&displacement, site + 1, sizeof(displacement));
    if (site[0] != 0xE8 || rva + 5 + displacement != expected)
        return FALSE;
    DWORD previous;
    if (!VirtualProtect(site, 5, PAGE_EXECUTE_READWRITE, &previous))
        return FALSE;
    displacement = target - (uintptr_t)(site + 5);
    memcpy(site + 1, &displacement, sizeof(displacement));
    FlushInstructionCache(GetCurrentProcess(), site, 5);
    DWORD ignored;
    VirtualProtect(site, 5, previous, &ignored);
    return TRUE;
}

static uint32_t invoke_native(uint32_t hash, uint32_t count, const uintptr_t *args)
{
    NativeHandler handler = lookup(hash);
    uint32_t slots[16] = {0};
    NativeContext context = { .result = slots, .count = count, .args = slots };
    if (!handler || count > 16)
        return 0;
    memcpy(slots, args, count * sizeof(slots[0]));
    handler(&context);
    for (uint32_t i = 0; i < context.vector_count && i < 4; i++)
        if (context.vector_outputs[i])
            memcpy((void *)context.vector_outputs[i], context.vectors[i], 3 * sizeof(float));
    return slots[0];
}

static uint32_t native(uint32_t hash, uint32_t count, uintptr_t a, uintptr_t b,
                       uintptr_t c, uintptr_t d)
{
    const uintptr_t args[] = {a, b, c, d};
    return invoke_native(hash, count, args);
}

#define N0(hash) native(hash, 0, 0, 0, 0, 0)
#define N1(hash, a) native(hash, 1, (uintptr_t)(a), 0, 0, 0)
#define N2(hash, a, b) native(hash, 2, (uintptr_t)(a), (uintptr_t)(b), 0, 0)

static uint32_t float_arg(float value)
{
    uint32_t bits;
    memcpy(&bits, &value, sizeof(bits));
    return bits;
}

static void update_backstep(const World *world)
{
    uint32_t unsafe = WORLD_AIRBORNE | WORLD_WATER;
    if (!input_leased() || (GTWInput.buttons & 3) != 2 || (world->flags & unsafe) ||
        !(world->flags & WORLD_CAMERA) || !isfinite(world->camera_heading) ||
        !lookup(SET_CHAR_VELOCITY))
        return;

    /* Reverse along the same bearing used for obstacle checks. A negative
       left-stick input makes GTA IV turn the ped to face the retreat. */
    float heading = world->camera_heading * .01745329252f;
    float vx = 0, vy = 0, vz = 0;
    native(GET_CHAR_VELOCITY, 4, world->ped, (uintptr_t)&vx, (uintptr_t)&vy, (uintptr_t)&vz);
    if (isfinite(vz))
        native(SET_CHAR_VELOCITY, 4, world->ped, float_arg(1.2f * sinf(heading)),
               float_arg(-1.2f * cosf(heading)), float_arg(vz));
}

static void update_walking_pace(const World *world, uintptr_t ped)
{
    uint32_t unsafe = WORLD_AIRBORNE | WORLD_WATER;
    if (!input_leased() || walk_axis <= 0 || !ped || (world->flags & unsafe) ||
        (GTWInput.buttons & (4 | 32 | 64)) || !lookup(SET_CHAR_VELOCITY))
        return;

    float heading = *(float *)(ped + 0xAA0);
    float vx = 0, vy = 0, vz = 0;
    native(GET_CHAR_VELOCITY, 4, world->ped, (uintptr_t)&vx, (uintptr_t)&vy, (uintptr_t)&vz);
    if (!isfinite(heading) || !isfinite(vx) || !isfinite(vy) || !isfinite(vz))
        return;

    float forward_x = -sinf(heading), forward_y = cosf(heading);
    float forward_speed = vx * forward_x + vy * forward_y;
    /* GTA IV's walk animation uses a fixed pace in the low stick range.
       Offset its forward motion gently with the on-foot physics velocity. */
    float adjusted = forward_speed > .3f ? fminf(forward_speed, 1.60f) : -.12f;
    float difference = adjusted - forward_speed;
    native(SET_CHAR_VELOCITY, 4, world->ped, float_arg(vx + difference * forward_x),
           float_arg(vy + difference * forward_y), float_arg(vz));
}

static void update_recovery_jump(const World *world)
{
    static BOOL normal_held, high_held;
    static uint32_t boost_ped, boost_started;
    BOOL leased = input_leased();
    BOOL normal = leased && (GTWInput.buttons & 64);
    BOOL high = leased && (GTWInput.buttons & 32);
    uint32_t unsafe = WORLD_AIRBORNE | WORLD_WATER;
    if (normal && !normal_held && !(world->flags & unsafe))
        GTWIVRecovery.normal_jumps++;
    if (high && !high_held && !(world->flags & unsafe)) {
        boost_ped = world->ped;
        boost_started = world->heartbeat;
        GTWIVRecovery.high_jumps++;
    }
    normal_held = normal;
    high_held = high;
    if (!leased || boost_ped != world->ped || world->heartbeat - boost_started > 700 ||
        world->flags & WORLD_WATER)
        boost_ped = 0;
    if (!boost_ped || !(world->flags & WORLD_AIRBORNE) || world->vertical_speed < .35f)
        return;

    float vx = 0, vy = 0, vz = 0;
    native(GET_CHAR_VELOCITY, 4, world->ped, (uintptr_t)&vx, (uintptr_t)&vy, (uintptr_t)&vz);
    boost_ped = 0;
    const float boosted = 27.412f;
    if (!lookup(SET_CHAR_VELOCITY) || !isfinite(vx) || !isfinite(vy) || !isfinite(vz) || vz >= boosted)
        return;
    /* Preserve horizontal momentum and apply one lift on actual takeoff. */
    native(SET_CHAR_VELOCITY, 4, world->ped, float_arg(vx), float_arg(vy), float_arg(boosted));
    GTWIVRecovery.takeoff_speed = vz;
    GTWIVRecovery.boosted_speed = boosted;
    GTWIVRecovery.boosts++;
}

static uintptr_t player_info_pointer(void)
{
    int32_t focus = *(int32_t *)(game + PLAYER_FOCUS);
    if (focus < 0 || focus >= 32)
        return 0;
    uintptr_t player = *(uintptr_t *)(game + PLAYERS + (uint32_t)focus * 4);
    return player;
}

static BOOL read_ped_position(uintptr_t ped, float position[3])
{
    uintptr_t matrix = ped ? *(uintptr_t *)(ped + 0x20) : 0;
    if (!matrix)
        return FALSE;
    memcpy(position, (const void *)(matrix + 0x30), 3 * sizeof(float));
    return TRUE;
}

static void update_ledge_release(const World *world, uintptr_t ped)
{
    static uint32_t last_ped, last_drop_at, released_at;
    static unsigned drops;
    static BOOL drop_held, released;
    static float anchor[3];
    const uint32_t unsafe = WORLD_WATER | WORLD_RESPAWNING;
    BOOL active = input_leased() && (world->flags & WORLD_AIRBORNE) &&
                  !(world->flags & unsafe) && ped && world->ped;
    if (!active || world->ped != last_ped) {
        drops = 0;
        drop_held = released = FALSE;
        last_ped = active ? world->ped : 0;
    }
    if (!active)
        return;

    /* Give the fall time to move the player away from the ledge before
       allowing the walking input to grab it again. */
    if (released) {
        if (world->heartbeat - released_at < 700) {
            walk_axis = 0;
            pad_buttons = 0;
            return;
        }
        released = FALSE;
    }
    BOOL drop = (GTWInput.buttons & 8) != 0;
    BOOL pressed = drop && !drop_held;
    drop_held = drop;
    if (!pressed)
        return;

    float pos[3], vx = 0, vy = 0, vz = 0;
    if (!lookup(GET_CHAR_VELOCITY) || !read_ped_position(ped, pos)) {
        drops = 0;
        return;
    }
    native(GET_CHAR_VELOCITY, 4, world->ped, (uintptr_t)&vx, (uintptr_t)&vy, (uintptr_t)&vz);
    if (!(fabsf(vx) < .15f && fabsf(vy) < .15f && fabsf(vz) < .03f) ||
        !isfinite(pos[0]) || !isfinite(pos[1]) || !isfinite(pos[2])) {
        drops = 0;
        return;
    }
    float dx = pos[0] - anchor[0], dy = pos[1] - anchor[1], dz = pos[2] - anchor[2];
    if (!drops || world->heartbeat - last_drop_at > 2500 || dx*dx + dy*dy + dz*dz > .16f) {
        memcpy(anchor, pos, sizeof(anchor));
        drops = 0;
    }
    last_drop_at = world->heartbeat;
    if (++drops < 3)
        return;
    drops = 0;

    /* The stock pad action left the same stationary airborne player in
       place. Release the task on the script tick and drop under gravity. */
    float heading = *(float *)(ped + 0xAA0);
    if (!isfinite(heading) || !lookup(CLEAR_CHAR_TASKS_IMMEDIATELY) || !lookup(SET_CHAR_VELOCITY))
        return;
    N1(CLEAR_CHAR_TASKS_IMMEDIATELY, world->ped);
    native(SET_CHAR_VELOCITY, 4, world->ped, float_arg(.8f * sinf(heading)),
           float_arg(-.8f * cosf(heading)), float_arg(-.75f));
    GTWIVLedgeReleases++;
    released = TRUE;
    released_at = world->heartbeat;
    walk_axis = 0;
    pad_buttons = 0;
}

static BOOL choose_hospital(int32_t city_access)
{
    /* Stock Story Mode startup registers these in island unlock order. */
    static const struct {
        float x, y, z, heading;
        int32_t access;
    } hospitals[] = {
        {1190.9650f, 201.0901f, 31.5956f, 148.3725f, 0},
        {1242.9390f, 497.1355f, 27.4146f, 28.4553f, 0},
        {975.7433f, 1822.2600f, 19.0953f, 87.8435f, 1},
        {-391.2282f, 1280.0080f, 22.0536f, 225.1535f, 2},
        {94.8677f, 147.3310f, 13.7720f, 185.8728f, 2},
        {-1306.3460f, 1286.1880f, 20.7793f, 312.2485f, 3},
        {-1512.1690f, 400.1219f, 18.6796f, 315.5775f, 3},
    };
    if (city_access < 0)
        city_access = 0;
    unsigned count = 0, roll;
    while (count < sizeof(hospitals) / sizeof(hospitals[0]) && hospitals[count].access <= city_access)
        ++count;
    if (!lookup(OVERRIDE_NEXT_RESTART) || rand_s(&roll))
        return FALSE;
    unsigned index = roll % count;
    native(OVERRIDE_NEXT_RESTART, 4, float_arg(hospitals[index].x), float_arg(hospitals[index].y),
           float_arg(hospitals[index].z), float_arg(hospitals[index].heading));
    return TRUE;
}

static void process_respawn(World *world, uintptr_t ped)
{
    static BOOL natural_restart_selected;
    if (world->flags & WORLD_LOADED)
        natural_restart_selected = FALSE;
    if (!respawning && !natural_restart_selected && !world->episode && ped &&
        *(const float *)(ped + PED_HEALTH) <= 0.0f) {
        int32_t access = lookup(GET_INT_STAT) ? (int32_t)N1(GET_INT_STAT, CITY_ACCESS_STAT) : -1;
        natural_restart_selected = choose_hospital(access);
    }
    if (respawning) {
        BOOL available = (world->flags & WORLD_LOADED) && !(world->flags & (WORLD_BLOCKED | WORLD_MISSION));
        respawn_unavailable |= !available;
        float point[3] = {0};
        read_ped_position(ped, point);
        float dx = point[0] - respawn_origin[0], dy = point[1] - respawn_origin[1];
        uint32_t elapsed = world->heartbeat - respawn_started;
        if (elapsed >= 25000 || (available && elapsed >= 1500 &&
                                  (respawn_unavailable || dx * dx + dy * dy >= 400.0f)))
            respawning = FALSE;
    }
    uint32_t request = GTWIVRespawn.request;
    if (request && request != GTWIVRespawn.completed) {
        GTWIVRespawn.accepted = 0;
        uint32_t heartbeat = GTWIVRespawn.heartbeat;
        uint32_t unsafe = WORLD_BLOCKED | WORLD_VEHICLE | WORLD_MISSION | WORLD_SAVING;
        if (!respawning && heartbeat && world->heartbeat - heartbeat < 1000 &&
            (world->flags & WORLD_LOADED) && !(world->flags & unsafe) &&
            world->ped == GTWIVRespawn.ped && ped && ped == GTWIVRespawn.player_pointer &&
            lookup(SET_CHAR_HEALTH) && lookup(SET_CHAR_INVINCIBLE) && choose_hospital(world->city_access)) {
            read_ped_position(ped, respawn_origin);
            if (protected_ped == ped)
                N2(SET_CHAR_INVINCIBLE, world->ped, original_invincibility);
            protected_ped = 0;
            N2(SET_CHAR_HEALTH, world->ped, 0);
            respawning = TRUE;
            respawn_unavailable = FALSE;
            respawn_started = world->heartbeat;
            GTWIVRespawn.accepted = 1;
        }
        GTWIVRespawn.completed = request;
    }
    if (respawning)
        world->flags |= WORLD_RESPAWNING | WORLD_BLOCKED;
}

static BOOL modifier_enabled(const volatile Modifier *modifier, uint32_t now)
{
    uint32_t heartbeat = modifier->heartbeat;
    return modifier->enabled && heartbeat && now - heartbeat < 2000;
}

static void update_modifiers(World *world, uintptr_t player_info, uintptr_t ped)
{
    BOOL eligible = ped && (world->flags & WORLD_LOADED) && !(world->flags & (WORLD_MISSION | WORLD_RESPAWNING));
    if (protected_ped != ped)
        protected_ped = 0;
    if (eligible && modifier_enabled(&GTWIVProtection, world->heartbeat)) {
        BOOL invincible = (*(uint32_t *)(ped + PED_FLAGS) & PED_INVINCIBLE) != 0;
        if (!protected_ped) {
            protected_ped = ped;
            original_invincibility = invincible;
        }
        if (!invincible)
            N2(SET_CHAR_INVINCIBLE, world->ped, 1);
        float *health = (float *)(ped + PED_HEALTH);
        uint16_t maximum = *(uint16_t *)(player_info + PLAYER_MAX_HEALTH);
        if (maximum >= 100 && maximum <= 1000 && *health > 0 && *health < maximum)
            *health = maximum;
        if (*(uint32_t *)(ped + PED_FLAGS) & PED_INVINCIBLE)
            world->flags |= WORLD_PROTECTED;
    } else if (protected_ped && world->ped) {
        N2(SET_CHAR_INVINCIBLE, world->ped, original_invincibility);
        protected_ped = 0;
    }

    uintptr_t owner = ped ? *(uintptr_t *)(ped + PED_WANTED_OWNER) : 0;
    uint8_t *ignore = owner ? (uint8_t *)(owner + WANTED_IGNORE_FLAGS) : NULL;
    uint8_t mask = IGNORE_POLICE | IGNORE_EVERYONE;
    if (peaceful_flags != (uintptr_t)ignore)
        peaceful_flags = 0;
    if (eligible && ignore && modifier_enabled(&GTWIVPeaceful, world->heartbeat)) {
        if (!peaceful_flags) {
            peaceful_flags = (uintptr_t)ignore;
            original_ignore = *ignore & mask;
        }
        uint32_t player = N0(GET_PLAYER_ID);
        if (!(*ignore & IGNORE_POLICE))
            N2(SET_POLICE_IGNORE_PLAYER, player, 1);
        if (!(*ignore & IGNORE_EVERYONE))
            N2(SET_EVERYONE_IGNORE_PLAYER, player, 1);
        if (*(uint32_t *)(owner + WANTED_LEVEL))
            N1(CLEAR_WANTED_LEVEL, player);
        if ((*ignore & mask) == mask)
            world->flags |= WORLD_FRIENDLY;
    } else if (peaceful_flags) {
        *ignore = (*ignore & ~mask) | original_ignore;
        peaceful_flags = 0;
    }
}

static BOOL camera_requested(void)
{
    uint32_t heartbeat = GTWIVCamera.heartbeat;
    return GTWIVCamera.enabled && heartbeat && GetTickCount() - heartbeat < 1600 &&
           !*(uint8_t *)(game + USER_PAUSE) && !*(uint8_t *)(game + SCRIPT_PAUSE);
}

/* Preserve the stock look and movement basis. Replace only the viewport's
   position, at the verified rotation-copy call within CopyCameraFrame. */
static void __attribute__((thiscall)) copy_first_person(float *destination, const float *source, uint32_t mode)
{
    copy_rotation(destination, source, mode);
    LONG sequence = eye_sequence;
    GTWIVCamera.active = 0;
    if ((sequence & 1) || !eye_valid || !camera_requested())
        return;
    float eye[] = {camera_eye[0], camera_eye[1], camera_eye[2]};
    if (sequence != eye_sequence)
        return;
    for (int i = 0; i < 3; i++) {
        destination[12 + i] = eye[i];
        GTWIVCamera.eye[i] = eye[i];
    }
    GTWIVCamera.frames++;
    GTWIVCamera.active = 1;
}

static float eye_clearance(const float eye[3], const float direction[3],
                           float distance, float margin)
{
    /* CWorld::ProcessLineOfSight in the pinned Complete Edition build.
       Run on the script tick because the engine uses shared collision scratch space. */
    typedef uint32_t (__cdecl *Trace)(float *, float *, void *, void *,
                                     uint32_t, uint32_t, uint32_t, uint32_t, uint32_t);
    Trace trace = (Trace)(game + PROCESS_LINE_OF_SIGHT);
    float reach = distance + margin;
    _Alignas(16) float start[4] = {eye[0], eye[1], eye[2], 0};
    _Alignas(16) float end[4] = {eye[0] + direction[0] * reach, eye[1] + direction[1] * reach,
                                 eye[2] + direction[2] * reach, 0};
    _Alignas(16) struct {
        uint32_t header[4];
        float point[3];
        uint32_t trailing[14];
    } hit = {0};
    /* Static collision, buildings and objects. Exclude player collision. */
    if (trace(start, end, NULL, &hit, 2 | 4 | 128, 1, 0, 2, 4)) {
        float contact = 0;
        for (int i = 0; i < 3; i++)
            contact += (hit.point[i] - eye[i]) * direction[i];
        return isfinite(contact) ? fmaxf(0, fminf(distance, contact - margin)) : 0;
    }
    return distance;
}

static void position_eye(float eye[3], float heading)
{
    const float head_clearance = .38f;
    float yaw = heading * .01745329252f;
    float forward[3] = {-sinf(yaw), cosf(yaw), 0};
    float offset = eye_clearance(eye, forward, .43f, .25f);
    eye[0] += forward[0] * offset;
    eye[1] += forward[1] * offset;
    if (offset >= head_clearance)
        return;

    /* A wall can push the eye back inside the head. Recover the missing
       clearance above the head, or to its side under a low ceiling. */
    float extra = sqrtf(head_clearance * head_clearance - offset * offset);
    const float up[3] = {0, 0, 1};
    float rise = eye_clearance(eye, up, extra, .18f);
    eye[2] += rise;
    if (rise < extra) {
        float sideways = sqrtf(fmaxf(0, extra * extra - rise * rise));
        float right[3] = {forward[1], -forward[0], 0};
        float left[3] = {-right[0], -right[1], 0};
        float shift = eye_clearance(eye, right, sideways, .25f);
        if (shift < sideways) {
            float other = eye_clearance(eye, left, sideways, .25f);
            if (other > shift)
                shift = -other;
        }
        eye[0] += right[0] * shift;
        eye[1] += right[1] * shift;
    }
}

static void update_camera(const World *world, uintptr_t ped)
{
    static uintptr_t last_ped;
    static float previous[3], stride;
    float eye[3] = {0};
    uint32_t unsafe = WORLD_BLOCKED | WORLD_VEHICLE | WORLD_MISSION;
    BOOL valid = GTWIVCamera.ready && camera_requested() &&
                 (world->flags & WORLD_CAMERA) && !(world->flags & unsafe) &&
                 isfinite(world->camera_heading) &&
                 read_ped_position(ped, eye) &&
                 isfinite(eye[0]) && isfinite(eye[1]) && isfinite(eye[2]);

    /* Keep the eye on the player transform. Like San Andreas, layer a small
       vertical bob over steady walking without following animated head motion. */
    float bob = 0;
    if (valid && last_ped == ped && walk_axis > 0 &&
        !(world->flags & (WORLD_AIRBORNE | WORLD_WATER))) {
        float distance = hypotf(eye[0] - previous[0], eye[1] - previous[1]);
        if (distance > .002f && distance < .22f && fabsf(eye[2] - previous[2]) < .09f) {
            stride = fmodf(stride + distance, 1.25f);
            bob = .018f * sinf(stride * 5.02654825f);
        } else {
            stride = 0;
        }
    } else {
        stride = 0;
    }
    memcpy(previous, eye, sizeof(previous));
    last_ped = valid ? ped : 0;
    eye[2] += .60f + bob;
    if (valid)
        position_eye(eye, world->camera_heading);

    InterlockedIncrement(&eye_sequence);
    eye_valid = valid;
    for (int i = 0; i < 3; i++)
        camera_eye[i] = eye[i];
    InterlockedIncrement(&eye_sequence);
    if (!valid)
        GTWIVCamera.active = 0;
}

static BOOL unlock_city(World *world)
{
    if (world->city_access < 0 || !lookup(SET_INT_STAT))
        return FALSE;
    if (world->city_access < CITY_ACCESS_ALL_ISLANDS) {
        N2(SET_INT_STAT, CITY_ACCESS_STAT, CITY_ACCESS_ALL_ISLANDS);
        world->city_access = (int32_t)N1(GET_INT_STAT, CITY_ACCESS_STAT);
    }
    return world->city_access >= CITY_ACCESS_ALL_ISLANDS;
}

static void advance_opening(World *world)
{
    uint32_t request = GTWIVBootstrap.request;
    uint32_t heartbeat = GTWIVBootstrap.heartbeat;
    uint32_t required = WORLD_LOADED | WORLD_MISSION | WORLD_VEHICLE;
    if (!request || request == GTWIVBootstrap.completed || !heartbeat ||
        world->heartbeat - heartbeat >= 1000 ||
        (world->flags & required) != required || (world->flags & WORLD_BLOCKED) ||
        !N1(SCRIPT_INSTANCE_COUNT, "roman1"))
        return;

    float x = 0, y = 0, z = 0;
    native(GET_CHAR_COORDINATES, 4, world->ped, (uintptr_t)&x, (uintptr_t)&y, (uintptr_t)&z);
    if (x < 710 || x > 810 || y < -270 || y > -160 || z < 0 || z > 30)
        return;
    uint32_t car = 0;
    N2(GET_CAR_CHAR_IS_USING, world->ped, &car);
    if (!car || !lookup(REQUEST_COLLISION_AT_POSN) || !lookup(LOAD_SCENE) ||
        !lookup(SET_CAR_COORDINATES) || !lookup(SET_CAR_FORWARD_SPEED) || !unlock_city(world))
        return;

    /* Roman1's existing destination marker. The mission handles its own
       arrival, cutscene, completion, and automatic save. */
    uint32_t dx = float_arg(903.045f), dy = float_arg(-504.248f), dz = float_arg(16.358f);
    native(REQUEST_COLLISION_AT_POSN, 3, dx, dy, dz, 0);
    native(LOAD_SCENE, 3, dx, dy, dz, 0);
    native(SET_CAR_COORDINATES, 4, car, dx, dy, dz);
    N2(SET_CAR_FORWARD_SPEED, car, float_arg(0.0f));
    GTWIVBootstrap.accepted = 1;
    GTWIVBootstrap.completed = request;
}

static void exit_saved_apartment(const World *world)
{
    uint32_t request = GTWIVSpawn.request;
    uint32_t heartbeat = GTWIVSpawn.heartbeat;
    if (!request || request == GTWIVSpawn.completed)
        return;
    GTWIVSpawn.accepted = 0;
    uint32_t unsafe = WORLD_BLOCKED | WORLD_VEHICLE | WORLD_AIRBORNE | WORLD_WATER | WORLD_MISSION | WORLD_SAVING;
    if (heartbeat && world->heartbeat - heartbeat < 1000 && (world->flags & WORLD_LOADED) &&
        !(world->flags & unsafe) && world->interior && world->city_access >= CITY_ACCESS_ALL_ISLANDS &&
        lookup(CLEAR_ROOM_FOR_CHAR) && lookup(SET_CHAR_COORDINATES)) {
        float x = 0, y = 0, z = 0;
        native(GET_CHAR_COORDINATES, 4, world->ped, (uintptr_t)&x, (uintptr_t)&y, (uintptr_t)&z);
        if (x > 886 && x < 898 && y > -506 && y < -493 && z > 16 && z < 24) {
            uint32_t dx = float_arg(903.045f), dy = float_arg(-504.248f), dz = float_arg(16.358f);
            native(REQUEST_COLLISION_AT_POSN, 3, dx, dy, dz, 0);
            N1(CLEAR_ROOM_FOR_CHAR, world->ped);
            native(SET_CHAR_COORDINATES, 4, world->ped, dx, dy, dz);
            N1(SET_CAM_BEHIND_PED, world->ped);
            GTWIVSpawn.accepted = 1;
        }
    }
    GTWIVSpawn.completed = request;
}

static void restore_checkpoint(const World *world)
{
    uint32_t request = GTWIVCheckpoint.request;
    if (!request || request == GTWIVCheckpoint.completed)
        return;

    uint32_t heartbeat = GTWIVCheckpoint.heartbeat;
    float x = GTWIVCheckpoint.x, y = GTWIVCheckpoint.y;
    float z = GTWIVCheckpoint.z, heading = GTWIVCheckpoint.heading;
    uint32_t unsafe = WORLD_BLOCKED | WORLD_VEHICLE | WORLD_AIRBORNE | WORLD_WATER |
                      WORLD_MISSION | WORLD_SAVING | WORLD_RESPAWNING;
    GTWIVCheckpoint.accepted = 0;
    if (heartbeat && world->heartbeat - heartbeat < 1000 && (world->flags & WORLD_LOADED) &&
        !(world->flags & unsafe) && !world->interior && world->city_access == CITY_ACCESS_ALL_ISLANDS &&
        fabsf(x) < 4000 && fabsf(y) < 4000 && z > -100 && z < 1000 && heading >= 0 && heading < 360 &&
        lookup(REQUEST_COLLISION_AT_POSN) && lookup(LOAD_SCENE) &&
        lookup(SET_CHAR_COORDINATES) && lookup(SET_CHAR_HEADING) && lookup(SET_CAM_BEHIND_PED)) {
        uint32_t dx = float_arg(x), dy = float_arg(y), dz = float_arg(z);
        native(REQUEST_COLLISION_AT_POSN, 3, dx, dy, dz, 0);
        native(LOAD_SCENE, 3, dx, dy, dz, 0);
        native(SET_CHAR_COORDINATES, 4, world->ped, dx, dy, dz);
        N2(SET_CHAR_HEADING, world->ped, float_arg(heading));
        N1(SET_CAM_BEHIND_PED, world->ped);
        GTWIVCheckpoint.accepted = 1;
    }
    GTWIVCheckpoint.completed = request;
}

static void copy_place(char destination[64], const char *text)
{
    if (text && strcmp(text, "NULL") && strcmp(text, "STRING NOT FOUND")) {
        size_t i = 0;
        for (; i < 63 && text[i]; i++)
            destination[i] = text[i];
        destination[i] = '\0';
    }
}

static void read_location(World *world)
{
    static Location cached;
    static uint32_t sampled_at, sampled_ped;
    if (!(world->flags & WORLD_LOADED)) {
        sampled_ped = 0;
        return;
    }
    if (sampled_ped != world->ped || world->heartbeat - sampled_at >= 500) {
        cached = (Location){ .weekday = -1, .clock_minutes = -1, .weather = -1 };
        sampled_ped = world->ped;
        sampled_at = world->heartbeat;
        int32_t hour = -1, minute = -1;
        N2(GET_TIME_OF_DAY, &hour, &minute);
        if (hour >= 0 && hour < 24 && minute >= 0 && minute < 60)
            cached.clock_minutes = hour * 60 + minute;
        if (lookup(GET_CURRENT_DAY_OF_WEEK))
            cached.weekday = (int32_t)N0(GET_CURRENT_DAY_OF_WEEK);
        N1(GET_CURRENT_WEATHER, &cached.weather);

        float x = 0, y = 0, z = 0;
        native(GET_CHAR_COORDINATES, 4, world->ped, (uintptr_t)&x, (uintptr_t)&y, (uintptr_t)&z);
        const uintptr_t position[] = {float_arg(x), float_arg(y), float_arg(z)};
        uintptr_t zone = invoke_native(GET_NAME_OF_ZONE, 3, position);
        if (zone)
            copy_place(cached.zone, (const char *)(uintptr_t)N1(GET_STRING_FROM_TEXT_FILE, zone));
        uint32_t street = 0, crossing = 0;
        const uintptr_t street_args[] = {position[0], position[1], position[2],
                                        (uintptr_t)&street, (uintptr_t)&crossing};
        invoke_native(FIND_STREET_NAME_AT_POSITION, 5, street_args);
        if (street || crossing)
            copy_place(cached.street, (const char *)(uintptr_t)N1(GET_STRING_FROM_HASH_KEY, street ? street : crossing));
    }
    world->location = cached;
}

static void read_world(World *world)
{
    int32_t focus = *(int32_t *)(game + PLAYER_FOCUS);
    world->episode = *(uint32_t *)(game + EPISODE);
    if (world->episode || focus < 0 || focus >= 32 ||
        !*(uintptr_t *)(game + PLAYERS + (uint32_t)focus * 4))
        return;

    uint32_t player = N0(GET_PLAYER_ID);
    if (!N1(IS_PLAYER_PLAYING, player))
        return;
    N2(GET_PLAYER_CHAR, player, &world->ped);
    if (!world->ped || N1(IS_CHAR_DEAD, world->ped))
        return;

    world->flags = WORLD_LOADED;
    if (lookup(GET_INT_STAT))
        world->city_access = (int32_t)N1(GET_INT_STAT, CITY_ACCESS_STAT);
    N1(GET_GAME_TIMER, &world->timer);
    N2(GET_INTERIOR_FROM_CHAR, world->ped, &world->interior);
    if (!N1(IS_PLAYER_CONTROL_ON, player) || !N0(IS_SCREEN_FADED_IN) ||
        *(uint8_t *)(game + USER_PAUSE) || *(uint8_t *)(game + SCRIPT_PAUSE))
        world->flags |= WORLD_BLOCKED;
    if (N1(IS_CHAR_IN_ANY_CAR, world->ped)) world->flags |= WORLD_VEHICLE;
    if (N1(IS_CHAR_IN_AIR, world->ped)) world->flags |= WORLD_AIRBORNE;
    if (world->flags & WORLD_AIRBORNE) {
        float vx, vy;
        native(GET_CHAR_VELOCITY, 4, world->ped, (uintptr_t)&vx, (uintptr_t)&vy,
               (uintptr_t)&world->vertical_speed);
    }
    if (N1(IS_CHAR_IN_WATER, world->ped)) world->flags |= WORLD_WATER;
    if (N0(GET_MISSION_FLAG)) world->flags |= WORLD_MISSION;
    if (N0(IS_AUTO_SAVE_IN_PROGRESS)) world->flags |= WORLD_SAVING;
    if (N0(GET_IS_AUTOSAVE_OFF)) world->flags |= WORLD_AUTOSAVE_OFF;

    uint32_t camera = 0;
    N1(GET_GAME_CAM, &camera);
    if (camera) {
        float roll;
        native(GET_CAM_ROT, 4, camera, (uintptr_t)&world->camera_pitch,
               (uintptr_t)&roll, (uintptr_t)&world->camera_heading);
        world->flags |= WORLD_CAMERA;
    }
}

static void explode_nearby(const World *world)
{
    static const float probes[][2] = EXPLODE_PROBES;
    ExplodeTargets targets = {0};
    float x, y, z;
    size_t i;
    if (!(world->flags & WORLD_LOADED) ||
        world->flags & (WORLD_BLOCKED | WORLD_VEHICLE | WORLD_MISSION | WORLD_SAVING) ||
        !explode_requested(&GTWExplode, world->heartbeat)) return;
    native(GET_CHAR_COORDINATES, 4, world->ped, (uintptr_t)&x, (uintptr_t)&y, (uintptr_t)&z);
    for (i = 0; i < sizeof(probes) / sizeof(*probes); i++) {
        const uintptr_t args[] = {
            float_arg(x + probes[i][0]), float_arg(y + probes[i][1]), float_arg(z),
            float_arg(EXPLODE_RADIUS), 0, 70
        };
        uint32_t car = invoke_native(0x2CB303F8, 6, args); /* GET_CLOSEST_CAR */
        uint32_t model = 0;
        float car_x, car_y, car_z;
        if (!car || N1(0x2AAB340A, car) || N1(0x7A422E14, car)) continue;
        N2(0x5FF84497, car, &model); /* GET_CAR_MODEL */
        if (!N1(0x6EA92FD5, model)) continue; /* IS_THIS_MODEL_A_CAR */
        native(0x2D432EAB, 4, car, (uintptr_t)&car_x, (uintptr_t)&car_y, (uintptr_t)&car_z);
        explode_consider(&targets, car, car_x - x, car_y - y, car_z - z);
    }
    for (i = 0; i < EXPLODE_CAP && targets.car[i]; i++)
        native(0x505518A2, 3, targets.car[i], 1, 0, 0); /* EXPLODE_CAR */
}

#define SET_MOBILE_RADIO_ENABLED_DURING_GAMEPLAY 0x688557E4
#define SET_MOBILE_PHONE_RADIO_STATE 0x52C83902
#define IS_MOBILE_PHONE_RADIO_ACTIVE 0x4AF14146
#define RETUNE_RADIO_TO_STATION_NAME 0x58BA4401

static const char *radio_track_label(void)
{
    if (!lookup(GET_AUDIBLE_MUSIC_TRACK_TEXT_ID) || !lookup(IS_GAME_IN_CONTROL_OF_MUSIC) ||
        !lookup(DOES_TEXT_LABEL_EXIST) || !lookup(GET_STRING_FROM_TEXT_FILE) ||
        !N0(IS_GAME_IN_CONTROL_OF_MUSIC))
        return NULL;
    int id = (int)N0(GET_AUDIBLE_MUSIC_TRACK_TEXT_ID);
    if (id <= 1) return NULL;

    /* ZiT uses this local label for the artist and title in its text reply. */
    char key[20];
    snprintf(key, sizeof(key), "TM_82_%d", id);
    if (!N1(DOES_TEXT_LABEL_EXIST, key)) return NULL;
    return (const char *)(uintptr_t)N1(GET_STRING_FROM_TEXT_FILE, key);
}

static void update_radio(const World *world)
{
    /* Keep this order aligned with the GTA IV station labels in core/radio.py. */
    static const char *const stations[] = {
        "BEAT_95", "VLADIVOSTOK", "WKTT", "FUSION_FM", "K109_THE_STUDIO",
        "BABYLON", "NY_CLASSICS", "THE_VIBE", "PLR", "DANCE_MIX", "AFRO_BEAT",
        "JAZZ_NATION", "HARDCORE", "LIBERTY_ROCK", "BOBBY_KONDERS", "DANCE_ROCK",
        "CLASSICAL_AMBIENT", "SAN_JUAN_SOUNDS", "INTEGRITY"
    };
    static BOOL owned;
    static uint32_t tuned;
    static uint32_t track_at;
    uint32_t station = GTWRadio.station;
    uint32_t unsafe = WORLD_BLOCKED | WORLD_VEHICLE | WORLD_RESPAWNING;
    BOOL active = (world->flags & WORLD_LOADED) && !(world->flags & unsafe) &&
                  station < sizeof(stations) / sizeof(stations[0]) &&
                  radio_lease_active(&GTWRadio, world->heartbeat);
    if (active != owned) {
        N1(SET_MOBILE_RADIO_ENABLED_DURING_GAMEPLAY, active);
        N1(SET_MOBILE_PHONE_RADIO_STATE, active);
    }
    BOOL retuned = active && (!owned || station != tuned);
    if (retuned) {
        N1(RETUNE_RADIO_TO_STATION_NAME, stations[station]);
        tuned = station;
    }
    owned = active;
    GTWRadio.playing = active && N0(IS_MOBILE_PHONE_RADIO_ACTIVE);
    if (GTWRadio.playing) GTWRadio.frames++;
    if (retuned || world->heartbeat - track_at >= 500) {
        const char *label = GTWRadio.playing && !retuned ? radio_track_label() : NULL;
        radio_publish_track(&GTWRadioTrack, station, world->heartbeat, label);
        track_at = world->heartbeat;
    }
}

static void __cdecl sample_tick(void)
{
    scripts();
    World world = {0};
    world.version = 4;
    world.heartbeat = GetTickCount();
    world.city_access = -1;
    world.location = (Location){ .weekday = -1, .clock_minutes = -1, .weather = -1 };
    read_world(&world);
    explode_nearby(&world);
    static BOOL crowds_override;
    uint32_t crowds = GTWCrowds.enabled;
    BOOL adjust_crowds = (world.flags & WORLD_LOADED) && !(world.flags & WORLD_BLOCKED) &&
                         crowds && world.heartbeat - GTWCrowds.heartbeat < 1000;
    if (adjust_crowds || crowds_override) {
        float density = adjust_crowds ? (crowds == 1 ? .35f : 1.5f) : 1.0f;
        N1(0x540F2DF7, float_arg(density));  /* SET_PED_DENSITY_MULTIPLIER */
        N1(0x3F0022F7, float_arg(density));  /* SET_SCENARIO_PED_DENSITY_MULTIPLIER */
    }
    crowds_override = adjust_crowds;
    static BOOL traffic_override;
    BOOL environment_ready = (world.flags & WORLD_LOADED) && !(world.flags & WORLD_BLOCKED);
    if (environment_ready) {
        static const uint32_t weather_types[] = {0, 3, 4, 6};
        uint32_t weather = InterlockedExchange((volatile LONG *)&GTWEnvironment[0].enabled, 0);
        uint32_t hour = InterlockedExchange((volatile LONG *)&GTWEnvironment[1].enabled, 0);
        if (weather && weather <= 4 && world.heartbeat - GTWEnvironment[0].heartbeat < 1000)
            N1(0x63737D31, weather_types[weather - 1]); /* FORCE_WEATHER_NOW */
        if (hour && hour <= 24 && world.heartbeat - GTWEnvironment[1].heartbeat < 1000)
            N2(0x52100540, hour - 1, 0); /* SET_TIME_OF_DAY */
    }
    uint32_t traffic = GTWEnvironment[2].enabled;
    BOOL adjust_traffic = environment_ready && traffic && world.heartbeat - GTWEnvironment[2].heartbeat < 1000;
    if (adjust_traffic || traffic_override) {
        float density = adjust_traffic ? (traffic == 1 ? .35f : 1.5f) : 1.0f;
        N1(0x0AA73A12, float_arg(density)); /* SET_CAR_DENSITY_MULTIPLIER */
    }
    traffic_override = adjust_traffic;
    read_location(&world);
    uintptr_t player_info = player_info_pointer();
    uintptr_t ped = player_info ? *(uintptr_t *)(player_info + PLAYER_PED) : 0;
    process_respawn(&world, ped);
    if (!GTWRadio.ready)
        GTWRadio.ready = lookup(SET_MOBILE_RADIO_ENABLED_DURING_GAMEPLAY) &&
                         lookup(SET_MOBILE_PHONE_RADIO_STATE) &&
                         lookup(IS_MOBILE_PHONE_RADIO_ACTIVE) &&
                         lookup(RETUNE_RADIO_TO_STATION_NAME);
    if (GTWRadio.ready) update_radio(&world);
    update_modifiers(&world, player_info, ped);
    update_pad(&world);
    update_ledge_release(&world, ped);
    update_walking_pace(&world, ped);
    update_backstep(&world);
    update_recovery_jump(&world);
    update_camera(&world, ped);
    if (GTWInput.status == 1)
        world.flags |= WORLD_INPUT;
    advance_opening(&world);
    exit_saved_apartment(&world);
    restore_checkpoint(&world);

    uint32_t request = GTWIVSave.request;
    if (request && request != GTWIVSave.completed) {
        uint32_t unsafe = WORLD_BLOCKED | WORLD_VEHICLE | WORLD_AIRBORNE | WORLD_WATER |
                          WORLD_MISSION | WORLD_SAVING | WORLD_AUTOSAVE_OFF;
        uint32_t heartbeat = GTWIVSave.heartbeat;
        GTWIVSave.accepted = 0;
        if (heartbeat && world.heartbeat - heartbeat < 1000 &&
            (world.flags & WORLD_LOADED) && !(world.flags & unsafe) && !world.interior &&
            lookup(DO_AUTO_SAVE) && unlock_city(&world)) {
            N0(DO_AUTO_SAVE);
            GTWIVSave.accepted = 1;
        }
        GTWIVSave.completed = request;
    }

    GTWIVWorld.sequence++;
    memcpy((void *)&GTWIVWorld.version, &world.version, sizeof(world) - sizeof(world.sequence));
    GTWIVWorld.sequence++;
}

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID reserved)
{
    (void)reserved;
    if (reason != DLL_PROCESS_ATTACH)
        return TRUE;
    DisableThreadLibraryCalls(instance);
    game = (uintptr_t)GetModuleHandleW(NULL);
    const IMAGE_DOS_HEADER *dos = (const IMAGE_DOS_HEADER *)game;
    if (dos->e_magic != IMAGE_DOS_SIGNATURE)
        return FALSE;
    const IMAGE_NT_HEADERS32 *pe = (const IMAGE_NT_HEADERS32 *)(game + dos->e_lfanew);
    if (pe->Signature != IMAGE_NT_SIGNATURE || pe->FileHeader.TimeDateStamp != 0x63D3E735 ||
        pe->OptionalHeader.SizeOfImage != 0x1BE6400)
        return FALSE;
    lookup = (NativeLookup)(game + FIND_NATIVE);
    scripts = (ScriptTick)(game + SCRIPT_TICK);
    if (!redirect_call(SCRIPT_CALL, SCRIPT_TICK, (uintptr_t)sample_tick))
        return FALSE;
    copy_rotation = (CopyRotation)(game + CAMERA_COPY_ROTATION);
    GTWIVCamera.ready = redirect_call(CAMERA_FRAME_CALL, CAMERA_COPY_ROTATION, (uintptr_t)copy_first_person);
    return TRUE;
}
