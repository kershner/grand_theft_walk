/* Story Mode only. Script Hook V native hashes and ABI come from its SDK
   and the alloc8or GTA V native database. */
#include <windows.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include "explode.h"
#include "radio.h"
#ifdef __TINYC__
/* The bundled TCC's Win64 math.h uses unsupported x87 constraints. */
double __cdecl sin(double);
double __cdecl cos(double);
double __cdecl sqrt(double);
#else
#include <math.h>
#endif

#define GAME_ID 4
#define LOADED 1
#define PAUSED 2
#define BLOCKED 4
#define VEHICLE 8
#define AIRBORNE 16
#define WATER 32
#define DEAD 64
#define SWITCHING 128
#define ONLINE 256
#define CLIMBING 512
#define LANDING 1024
#define RESPAWNING 2048
#define MOVEMENT_FLAGS (AIRBORNE | WATER | CLIMBING | LANDING)
#define RECOVERY_JUMP 32
#define NORMAL_JUMP 64
#define RECOVERY_APPROACH 128

typedef struct { float x, y, z; } Vector;
typedef struct { float x; DWORD x_pad; float y; DWORD y_pad; float z; DWORD z_pad; } NativeVector;
typedef struct {
    DWORD protocol, status, game;
    volatile DWORD enabled, heartbeat, buttons, mouse_x, mouse_y, frames, applied;
} InputState;
typedef struct {
    volatile LONG sequence;
    DWORD heartbeat, flags, ped, model, interior, health, armor, wanted, timer, camera_mode;
    Vector position;
    float heading, camera_heading, camera_pitch, vertical_speed;
    char place[64];
    DWORD weekday, clock_minutes, weather;
} WorldState;
typedef struct {
    volatile LONG request, complete;
    DWORD mode;
} CameraState;
typedef struct {
    volatile LONG request, complete;
    DWORD heartbeat, model, status;
    Vector position;
    float heading;
} CheckpointState;
typedef struct {
    volatile LONG request, complete;
    DWORD heartbeat, ped, model;
} RespawnState;
typedef struct {
    volatile DWORD enabled, heartbeat;
} PlayerOption;

typedef char WorldSize[sizeof(WorldState) == 148 ? 1 : -1];
__declspec(dllexport) InputState GTWInput = {6, 0, GAME_ID};
__declspec(dllexport) WorldState GTWWorld;
__declspec(dllexport) CameraState GTWCamera;
__declspec(dllexport) CheckpointState GTWCheckpoint;
__declspec(dllexport) RespawnState GTWRespawn;
__declspec(dllexport) PlayerOption GTWProtection;
__declspec(dllexport) PlayerOption GTWPeaceful;
__declspec(dllexport) PlayerOption GTWCrowds;
__declspec(dllexport) PlayerOption GTWEnvironment[3]; /* weather, clock, traffic */
__declspec(dllexport) ExplodeRequest GTWExplode;
__declspec(dllexport) RadioState GTWRadio = {.protocol = 1, .game = GAME_ID};
__declspec(dllexport) RadioTrack GTWRadioTrack;
__declspec(dllexport) struct {
    volatile LONG sequence;
    DWORD text_id, sound_hash, retuning;
    char current_station[64], lookup[256];
} GTWRadioTrackProbe;

static void (*native_init)(uint64_t);
static void (*native_push)(uint64_t);
static uint64_t *(*native_call)(void);
static void (*script_wait)(DWORD);
static void (*script_unregister)(HMODULE);
static BOOL camera_control_blocked;
static DWORD recovery_ped;
static float recovery_heading;

static uint64_t *invoke(uint64_t hash, const uint64_t *args, size_t count) {
    native_init(hash);
    while (count--) native_push(*args++);
    return native_call();
}

#define CALL(hash, ...) invoke(hash, (uint64_t[]){0, __VA_ARGS__} + 1, \
    sizeof((uint64_t[]){0, __VA_ARGS__}) / sizeof(uint64_t) - 1)
#define INT(hash, ...) ((int)CALL(hash, __VA_ARGS__)[0])
#define FLOAT(hash, ...) decode_float(CALL(hash, __VA_ARGS__)[0])
#define VECTOR(hash, ...) decode_vector(CALL(hash, __VA_ARGS__))
#define PTR(address) ((uint64_t)(uintptr_t)(address))

static uint64_t float_arg(float value) {
    union { float f; uint32_t bits; } number;
    number.f = value;
    return number.bits;
}

static float decode_float(uint64_t bits) {
    union { float f; uint32_t bits; } number;
    number.bits = (uint32_t)bits;
    return number.f;
}

static Vector decode_vector(const uint64_t *result) {
    return (Vector){decode_float(result[0]), decode_float(result[1]), decode_float(result[2])};
}

static float clamp(float value, float low, float high) {
    return value < low ? low : value > high ? high : value;
}

static float wrap_heading(float angle) {
    if (angle > 180.0f) return angle - 360.0f;
    if (angle < -180.0f) return angle + 360.0f;
    return angle;
}

static int valid_point(Vector point) {
    return point.x > -20000 && point.x < 20000 && point.y > -20000 && point.y < 20000
        && point.z > -20000 && point.z < 20000;
}

static void update_world(WorldState *world, DWORD now) {
    world->heartbeat = now;
    world->flags = 0;
    if (INT(0xD83C2B94E7508980)) {  /* NETWORK_IS_SESSION_ACTIVE */
        world->flags = ONLINE;
        return;
    }
    if (INT(0x10D0A8F259E93EC9)) return;  /* GET_IS_LOADING_SCREEN_ACTIVE */
    if (INT(0xD9D2CFFF49FAB35F)) {  /* IS_PLAYER_SWITCH_IN_PROGRESS */
        world->flags = SWITCHING;
        return;
    }
    DWORD player = INT(0x4F8644AF03D0E0D6);
    DWORD ped = INT(0xD80958FC74E988A6);
    if (!ped) return;
    world->position = VECTOR(0x3FEF770D40960D5A, ped, 0);
    if (!valid_point(world->position)) return;
    world->flags = LOADED;
    if (INT(0xB0034A223497FFCB)) world->flags |= PAUSED;
    camera_control_blocked = !INT(0x49C32D60007AFA47, player) ||
        !INT(0x5A859503B0C08678) || INT(0x991251AFC3981F84);
    if (camera_control_blocked || INT(0x47E4E977581C5B55, ped))
        world->flags |= BLOCKED;
    if (INT(0x997ABD671D25CA0B, ped, 1)) world->flags |= VEHICLE;
    if (INT(0x886E37EC497200B6, ped) || INT(0xFB92A102F1C4DFA3, ped)
            || INT(0xCEDABC5900A0BF97, ped))  /* IS_PED_JUMPING */
        world->flags |= AIRBORNE;
    if (INT(0x53E8CB4F48BFE623, ped) || INT(0x117C70D1F5730B5E, ped))  /* climbing or vaulting */
        world->flags |= AIRBORNE | CLIMBING;
    if (INT(0x412F1364FA066CFB, ped) || INT(0x2A74E1D5F2F00EEC, ped))  /* landing or getting up */
        world->flags |= LANDING;
    if (INT(0xCFB0A0D8EDD145A3, ped)) world->flags |= WATER;
    if (INT(0x3317DEDB88C95038, ped, 1)) world->flags |= DEAD;
    world->timer = INT(0x9CD27B0045628463);
    world->ped = ped;
    world->model = INT(0x9F47B058362C84B5, ped);
    world->health = INT(0xEEF059FAD016D209, ped);
    world->armor = INT(0x9483AF821605B1D8, ped);
    world->wanted = INT(0xE28E54788CE8F12D, player);
    world->interior = INT(0x2107BA504071A6BB, ped);
    world->vertical_speed = VECTOR(0x4805D2B1D8CF94A9, ped).z;
    world->heading = FLOAT(0xE83D4F9BA2A38914, ped);
    Vector camera = VECTOR(0x837765A25378F0BB, 2);
    world->camera_heading = camera.z;
    world->camera_pitch = camera.x;
    world->camera_mode = INT(0x8D4D46230B2C353A);
    /* The native entity position is the capsule origin; the walker uses feet. */
    if (!(world->flags & (VEHICLE | WATER))) {
        float height = FLOAT(0x1DD55701034110E5, ped);
        world->position.z -= (!(world->flags & (AIRBORNE | LANDING)) && height > 0.2f && height < 1.5f)
            ? height : 0.95f;
    }
    static DWORD metadata_at;
    if (!metadata_at || now - metadata_at >= 950) {
        DWORD street = 0, crossing = 0;
        CALL(0x2EB41072B4C1E4C0, float_arg(world->position.x), float_arg(world->position.y),
             float_arg(world->position.z), PTR(&street), PTR(&crossing));
        const char *place = (const char *)(uintptr_t)CALL(0xD0EF8A959B8A4CB9, street)[0];
        if (!place || !*place || !strcmp(place, "NULL")) {
            const char *zone = (const char *)(uintptr_t)CALL(0xCD90657D4C30E1CA,
                float_arg(world->position.x), float_arg(world->position.y), float_arg(world->position.z))[0];
            if (zone && *zone) place = (const char *)(uintptr_t)CALL(0x7B5280EBA9840C72, PTR(zone))[0];
        }
        if (place && *place && strcmp(place, "NULL")) {
            strncpy(world->place, place, sizeof(world->place) - 1);
        } else {
            world->place[0] = 0;
        }
        world->weekday = INT(0xD972E4BD7AEB235F);  /* GET_CLOCK_DAY_OF_WEEK */
        world->clock_minutes = 60 * INT(0x25223CA6B4D20B7F) + INT(0x13D2B8ADD79640F2);
        DWORD previous_weather = 0, next_weather = 0;
        float blend = 0;
        CALL(0xF3BBE884A14BB413, PTR(&previous_weather), PTR(&next_weather), PTR(&blend));
        world->weather = next_weather && (blend >= 0.5f || !previous_weather)
            ? next_weather : previous_weather;
        metadata_at = now;
    }
}

static void update_protection(const WorldState *world) {
    static BOOL active, previously_invincible;
    if (!(world->flags & LOADED)) return;
    int player = INT(0x4F8644AF03D0E0D6);
    DWORD heartbeat = GTWProtection.heartbeat;
    BOOL enabled = GTWProtection.enabled && GetTickCount() - heartbeat < 1000;
    if (enabled) {
        BOOL invincible = INT(0xB721981B2B939E07, player);
        if (!active) previously_invincible = invincible;
        if (!invincible) CALL(0x239528EACDC3E7DE, player, 1);  /* SET_PLAYER_INVINCIBLE */
    } else if (active && !previously_invincible) {
        CALL(0x239528EACDC3E7DE, player, 0);
    }
    active = enabled;
}

static void update_peaceful(const WorldState *world, DWORD now) {
    static BOOL active;
    if (!(world->flags & LOADED)) return;
    DWORD heartbeat = GTWPeaceful.heartbeat;
    BOOL enabled = GTWPeaceful.enabled && now - heartbeat < 2000;
    if (enabled || active) {
        int player = INT(0x4F8644AF03D0E0D6);  /* PLAYER_ID */
        CALL(0x8EEDA153AD141BA4, player, enabled);  /* SET_EVERYONE_IGNORE_PLAYER */
        CALL(0x32C62AA929C2DA6A, player, enabled);  /* SET_POLICE_IGNORE_PLAYER */
        if (enabled && world->wanted) {
            CALL(0xB302540597885499, player);  /* CLEAR_PLAYER_WANTED_LEVEL */
        }
    }
    active = enabled;
}

static void update_input(const WorldState *world, DWORD now) {
    static DWORD seen_x, seen_y, gait_ped, normal_started;
    static DWORD high_jump_ped, high_jump_started;
    static BOOL jump_held, recovery_attempted, normal_pending, normal_attempted;
    DWORD x = GTWInput.mouse_x, y = GTWInput.mouse_y;
    LONG dx = (LONG)(x - seen_x), dy = (LONG)(y - seen_y);
    seen_x = x;
    seen_y = y;
    ++GTWInput.frames;
    int playable = (world->flags & ~MOVEMENT_FLAGS) == LOADED;
    DWORD buttons = GTWInput.buttons;
    DWORD direction = buttons & 3;
    DWORD heartbeat = GTWInput.heartbeat;
    int active = playable && GTWInput.enabled && GetTickCount() - heartbeat < 500;
    int move = active && (direction == 1 || direction == 2);
    BOOL grounded = !(world->flags & MOVEMENT_FLAGS);
    BOOL jump_pressed = active && (buttons & 4);
    BOOL jump = jump_pressed && !jump_held && grounded;
    jump_held = jump_pressed;
    BOOL recovery = active && (buttons & RECOVERY_JUMP);
    BOOL normal = active && (buttons & NORMAL_JUMP);
    if (!recovery) recovery_attempted = FALSE;
    if (!normal) normal_pending = normal_attempted = FALSE;
    BOOL recovery_jump = recovery && !recovery_attempted && grounded;
    if (!active || !(buttons & RECOVERY_APPROACH) || recovery_ped != world->ped)
        recovery_ped = 0;
    if (active && grounded && (buttons & RECOVERY_APPROACH) && direction == 2 && !recovery_ped) {
        recovery_ped = world->ped;
        recovery_heading = wrap_heading(world->heading);
    }
    BOOL ground_walk = move && grounded && !jump && !recovery_jump && !normal;
    if (gait_ped && (world->flags & LOADED) && (!ground_walk || gait_ped != world->ped)) {
        if (INT(0x7239B21A38F536BA, gait_ped)) {  /* DOES_ENTITY_EXIST */
            CALL(0x433083750C5E064A, gait_ped, float_arg(3.0f));
            CALL(0x085BF80FA50A39D1, gait_ped, float_arg(1.0f));
        }
        gait_ped = 0;
    }
    if (!playable) return;

    if (high_jump_ped != world->ped || now - high_jump_started > 700 ||
            (world->flags & (WATER | CLIMBING | LANDING)))
        high_jump_ped = 0;
    if (high_jump_ped && (world->flags & AIRBORNE) && world->vertical_speed > 0.35f) {
        Vector velocity = VECTOR(0x4805D2B1D8CF94A9, world->ped);
        /* Keep horizontal momentum and scale takeoff for about 35% less height. */
        CALL(0x1C99BB7B6E96D16F, world->ped, float_arg(velocity.x),
             float_arg(velocity.y), float_arg(velocity.z * .806226f));  /* SET_ENTITY_VELOCITY */
        high_jump_ped = 0;
    }

    LONG request = GTWCamera.request;
    if (request != GTWCamera.complete && GTWCamera.mode <= 4) {
        CALL(0x5A4F9EDF1673F704, GTWCamera.mode);
        InterlockedExchange(&GTWCamera.complete, request);
    }
    if (!active) return;
    if (recovery_ped && world->camera_mode == 4) {
        /* Keep reverse input relative to the original forward bearing. */
        float correction = wrap_heading(recovery_heading - world->camera_heading);
        if (correction < -.5f || correction > .5f) {
            float relative = FLOAT(0x743607648ADD4587);
            CALL(0xB4EC2312F4E5B1F1, float_arg(wrap_heading(relative + correction)));
        }
    } else if (dx) {
        float heading = FLOAT(0x743607648ADD4587);
        CALL(0xB4EC2312F4E5B1F1, float_arg(heading - clamp(dx, -64, 64) * 0.22f));
    }
    if (dy) {
        CALL(0xE8A25867FBA3B05E, 0, 2, float_arg(clamp(dy * 0.35f, -1, 1)));
    }
    if (normal_pending && (world->flags & AIRBORNE)) normal_attempted = TRUE;
    BOOL normal_fallback = FALSE;
    if (normal && grounded && !normal_attempted) {
        if (!normal_pending) normal_started = now;
        normal_pending = TRUE;
        normal_fallback = now - normal_started >= 80;
        if (!normal_fallback) {
            /* Give ordinary input a chance to select a vault before assigning a jump task. */
            CALL(0xE8A25867FBA3B05E, 0, 22, float_arg(1.0f));  /* INPUT_JUMP */
        }
    }
    if (recovery_jump || normal_fallback) {
        float heading = recovery_jump && recovery_ped ? recovery_heading : world->camera_heading;
        if (heading < 0) heading += 360.0f;
        CALL(0x8E2530AA8ADA980E, world->ped, float_arg(heading));  /* SET_ENTITY_HEADING */
        recovery_attempted |= recovery_jump;
        normal_attempted |= normal_fallback;
    }
    if (normal_fallback || recovery_jump || jump) {
        CALL(0x0AE4086104E067B1, world->ped, 1, !normal_fallback, 0);  /* TASK_JUMP */
        if (recovery_jump) {
            high_jump_ped = world->ped;
            high_jump_started = now;
        }
    }
    if (move) {
        if (ground_walk) {
            CALL(0x433083750C5E064A, world->ped, float_arg(1.0f));
            CALL(0x085BF80FA50A39D1, world->ped, float_arg(1.0f));
            gait_ped = world->ped;
        }
        CALL(0xE8A25867FBA3B05E, 0, 31, float_arg(direction == 1 ? -1.0f : 1.0f));
    }
    ++GTWInput.applied;
}

static void teleport_player(Vector target, float heading) {
    int player = INT(0x4F8644AF03D0E0D6);
    CALL(0xAD15F075A4DA0FDE, player, float_arg(target.x), float_arg(target.y), float_arg(target.z),
         float_arg(heading), 0, 1, 0);
}

static void restore_checkpoint(const WorldState *world, DWORD now) {
    LONG request = GTWCheckpoint.request;
    if (!request || request == GTWCheckpoint.complete || world->flags != LOADED) return;
    GTWCheckpoint.status = 0;
    if (now - GTWCheckpoint.heartbeat <= 1000 && GTWCheckpoint.model == world->model
            && valid_point(GTWCheckpoint.position) && GTWCheckpoint.heading >= 0 && GTWCheckpoint.heading <= 360) {
        teleport_player(GTWCheckpoint.position, GTWCheckpoint.heading);
        GTWCheckpoint.status = 1;
    }
    InterlockedExchange(&GTWCheckpoint.complete, request);
}

static void update_respawn(WorldState *world, DWORD now) {
    /* Stock Story Mode restart points registered in standard_global_init. */
    static const float hospitals[][4] = {
        {-449.7836f, -341.3995f, 33.5024f, 83.1352f},
        {341.4144f, -1396.291f, 31.5098f, 47.53f},
        {360.7675f, -583.4315f, 27.8269f, 276.9074f},
        {1838.495f, 3672.222f, 33.2783f, 206.5448f},
        {-242.2981f, 6325.233f, 31.4271f, 335.2387f},
    };
    static const float *hospital;
    static BOOL was_dead, seen_dead, teleporting;
    static DWORD started;
    BOOL playable = (world->flags & (LOADED | PAUSED | BLOCKED | DEAD)) == LOADED;
    if (hospital) {
        seen_dead |= (world->flags & DEAD) != 0;
        if (now - started >= 30000) {
            hospital = NULL;
        } else if (playable && seen_dead && !INT(0x02B15662D7F8886F)) {  /* IS_PLAYER_TELEPORT_ACTIVE */
            float dx = world->position.x - hospital[0];
            float dy = world->position.y - hospital[1];
            float dz = world->position.z - hospital[2];
            if (!teleporting && dx * dx + dy * dy + dz * dz > 100.0f) {
                /* Story Mode can replace the override during its death sequence. */
                teleport_player((Vector){hospital[0], hospital[1], hospital[2]}, hospital[3]);
                teleporting = TRUE;
            } else {
                hospital = NULL;
            }
        }
        if (!hospital)
            CALL(0xA2716D40842EAF79);  /* CLEAR_RESTART_COORD_OVERRIDE */
    }

    LONG request = GTWRespawn.request;
    BOOL pending = request && request != GTWRespawn.complete;
    BOOL requested = pending && playable && world->health && now - GTWRespawn.heartbeat <= 1000
        && GTWRespawn.ped == world->ped && GTWRespawn.model == world->model;
    BOOL dead = (world->flags & DEAD) != 0;
    if (!hospital && (requested || (dead && !was_dead))) {
        int index = INT(0xD53343AA4FB7DD28, 0, sizeof(hospitals) / sizeof(hospitals[0]));
        hospital = hospitals[index];
        CALL(0x706B5EDCAA7FA663, float_arg(hospital[0]), float_arg(hospital[1]),
             float_arg(hospital[2]), float_arg(hospital[3]));  /* SET_RESTART_COORD_OVERRIDE */
        if (requested)
            CALL(0x6B76DC1F3AE6E6A3, world->ped, 0, 0, 0);  /* SET_ENTITY_HEALTH */
        seen_dead = dead;
        teleporting = FALSE;
        started = now;
    }
    if (world->flags & LOADED)
        was_dead = dead;
    if (pending)
        InterlockedExchange(&GTWRespawn.complete, request);
    if (hospital)
        world->flags |= BLOCKED | RESPAWNING;
}

static void update_first_person(const WorldState *world, DWORD now) {
    static DWORD camera, previous_ped, previous_at, impact_until, previous_health;
    static Vector eye, view, previous_root;
    static float eye_offset;
    DWORD unsafe = PAUSED | VEHICLE | WATER | DEAD | SWITCHING | ONLINE | RESPAWNING;
    BOOL same_ped = camera && previous_ped == world->ped;
    BOOL on_foot = (world->flags & LOADED) && !(world->flags & unsafe) && world->camera_mode == 4;
    if (on_foot && ((world->flags & (AIRBORNE | LANDING)) ||
                    INT(0x47E4E977581C5B55, world->ped) ||  /* IS_PED_RAGDOLL */
                    (same_ped && world->health < previous_health))) {
        impact_until = now + 300;
    } else if (!same_ped) {
        impact_until = now;
    }
    BOOL impact = (LONG)(impact_until - now) > 0;
    BOOL enabled = on_foot && (!camera_control_blocked || (same_ped && impact)) &&
                   !INT(0xB15162CB5826E9E8) &&  /* IS_CUTSCENE_ACTIVE */
                   (impact || (!INT(0x68EDDA28A5976D07) &&  /* IS_AIM_CAM_ACTIVE */
                               !INT(0xF3A21BCD95725A4A, 0, 25)));  /* INPUT_AIM */
    if (!enabled) {
        if (camera) {
            CALL(0x07E5B515DB0636FC, 0, 0, 0, 1, 0);  /* RENDER_SCRIPT_CAMS */
            CALL(0x865908C81A2C22E9, camera, 0);       /* DESTROY_CAM */
            camera = 0;
        }
        return;
    }

    CALL(0x0EF93E9F3D08C178, 1);  /* STOP_GAMEPLAY_CAM_SHAKING */
    Vector root = VECTOR(0x3FEF770D40960D5A, world->ped, 0);
    Vector rotation = VECTOR(0x837765A25378F0BB, 2);
    rotation.x = FLOAT(0x3A6867B4845BEDA2);  /* GET_GAMEPLAY_CAM_RELATIVE_PITCH */
    BOOL recovery_view = recovery_ped == world->ped && recovery_ped != 0;
    if (recovery_view) rotation.z = recovery_heading;
    root.z += .67f;
    float frame_x = root.x - previous_root.x, frame_y = root.y - previous_root.y;
    float frame_z = root.z - previous_root.z;
    BOOL reset = !same_ped || frame_x * frame_x + frame_y * frame_y + frame_z * frame_z > 64.0f;
    float elapsed = clamp((float)(now - previous_at), 0, 50);
    if (reset) {
        eye = root;
        view = rotation;
    } else if (!impact) {
        /* Keep the horizon fixed through impacts, then ease back to the look direction. */
        float look_blend = elapsed / (elapsed + 105.0f);
        float yaw_step = wrap_heading(rotation.z - view.z) * look_blend;
        float pitch_step = (rotation.x - view.x) * look_blend;
        view.z = wrap_heading(view.z + clamp(yaw_step, -.18f * elapsed, .18f * elapsed));
        view.x += clamp(pitch_step, -.12f * elapsed, .12f * elapsed);
    }
    previous_at = now;
    previous_ped = world->ped;
    previous_health = world->health;
    previous_root = root;

    float yaw = view.z * .01745329252f;
    float x = -(float)sin(yaw), y = (float)cos(yaw);
    if (!reset) {
        if (impact) {
            float blend = elapsed / (elapsed + 360.0f);
            eye.x += (root.x - eye.x) * blend;
            eye.y += (root.y - eye.y) * blend;
            eye.z += (root.z - eye.z) * blend;
        } else {
            /* Follow walking speed promptly while filtering lateral and vertical gait. */
            float dx = root.x - eye.x, dy = root.y - eye.y;
            float forward = (dx * x + dy * y) * elapsed / (elapsed + 55.0f);
            float lateral = (dx * y - dy * x) * elapsed / (elapsed + 275.0f);
            /* Avoid a catch-up lurch when a long fall returns to walking. */
            forward = clamp(forward, -.005f * elapsed, .005f * elapsed);
            lateral = clamp(lateral, -.005f * elapsed, .005f * elapsed);
            eye.x += forward * x + lateral * y;
            eye.y += forward * y - lateral * x;
            float vertical = (root.z - eye.z) * elapsed / (elapsed + 280.0f);
            eye.z += clamp(vertical, -.004f * elapsed, .004f * elapsed);
        }
    }

    /* Trace from the player's eye to the filtered camera, including its near plane. */
    Vector target = {eye.x + x * .40f, eye.y + y * .40f, eye.z};
    float dx = target.x - root.x, dy = target.y - root.y, dz = target.z - root.z;
    float length = (float)sqrt(dx * dx + dy * dy + dz * dz);
    if (length < .001f) length = .001f;
    float margin = .20f / length;
    float offset = 1.0f;
    DWORD ray = INT(0x377906D8A31E5586,  /* START_EXPENSIVE_SYNCHRONOUS_SHAPE_TEST_LOS_PROBE */
        float_arg(root.x), float_arg(root.y), float_arg(root.z),
        float_arg(target.x + dx * margin), float_arg(target.y + dy * margin),
        float_arg(target.z + dz * margin),
        1 | 16, world->ped, 7);
    DWORD hit = 0, entity = 0;
    NativeVector point = {0}, normal = {0};
    if (INT(0x3D87450E15D98694, ray, PTR(&hit), PTR(&point), PTR(&normal), PTR(&entity)) == 2 && hit) {
        float fraction = ((point.x - root.x) * dx + (point.y - root.y) * dy +
                          (point.z - root.z) * dz) / (length * length);
        offset = clamp(fraction - margin, 0, 1);
    }
    /* Pull in immediately at a wall and ease back out when it clears. */
    if (reset || offset <= eye_offset) eye_offset = offset;
    else eye_offset += (offset - eye_offset) * elapsed / (elapsed + 110.0f);
    root.x += dx * eye_offset;
    root.y += dy * eye_offset;
    root.z += dz * eye_offset;

    BOOL starting = !camera;
    if (starting) {
        camera = INT(0xC3981DCE61D9E13F, PTR("DEFAULT_SCRIPTED_CAMERA"), 1);  /* CREATE_CAM */
        if (!camera) return;
        CALL(0xC7848EFCCC545182, camera, float_arg(.17f));  /* SET_CAM_NEAR_CLIP */
    }
    CALL(0x4D41783FB745E42E, camera, float_arg(root.x), float_arg(root.y), float_arg(root.z));
    CALL(0x85973643155D0B07, camera, float_arg(view.x), float_arg(0),
         float_arg(view.z), 2);
    CALL(0xB13C14F66A00D047, camera, float_arg(FLOAT(0x65019750A0324133)));  /* SET_CAM_FOV */
    if (starting)
        CALL(0x07E5B515DB0636FC, 1, 0, 0, 1, 0);
}

static void explode_nearby(const WorldState *world, DWORD now) {
    static const float probes[][2] = EXPLODE_PROBES;
    ExplodeTargets targets = {0};
    size_t i;
    if (!(world->flags & LOADED) || world->flags & (PAUSED | BLOCKED | VEHICLE | DEAD | SWITCHING) ||
        !explode_requested(&GTWExplode, now)) return;
    for (i = 0; i < sizeof(probes) / sizeof(*probes); i++) {
        DWORD car = INT(0xF73EB622C4F1689B, /* GET_CLOSEST_VEHICLE */
                        float_arg(world->position.x + probes[i][0]),
                        float_arg(world->position.y + probes[i][1]),
                        float_arg(world->position.z), float_arg(EXPLODE_RADIUS), 0, 70);
        if (!car || INT(0x5F9532F3B5CC2551, car, 0) || INT(0x0A7B270912999B3C, car) ||
            !INT(0x7F6DB52EEFC96DF8, INT(0x9F47B058362C84B5, car))) continue;
        Vector point = VECTOR(0x3FEF770D40960D5A, car, 1);
        explode_consider(&targets, car, point.x - world->position.x,
                        point.y - world->position.y, point.z - world->position.z);
    }
    for (i = 0; i < EXPLODE_CAP && targets.car[i]; i++)
        CALL(0xBA71116ADF5B514C, targets.car[i], 1, 0); /* EXPLODE_VEHICLE */
}

static void update_radio_track(DWORD station, DWORD now, const char *station_name) {
    const char *label = NULL;
    if (station_name) {
        DWORD retuning = INT(0xA151A7394A214E65); /* IS_RADIO_RETUNING */
        InterlockedIncrement(&GTWRadioTrackProbe.sequence);
        const char *current = (const char *)(uintptr_t)CALL(0xF6D733C32076AD03)[0];
        strncpy(GTWRadioTrackProbe.current_station, current ? current : "<null>",
                sizeof(GTWRadioTrackProbe.current_station) - 1);
        DWORD text_id = INT(0x50B196FC9ED6545B); /* GET_AUDIBLE_MUSIC_TRACK_TEXT_ID */
        GTWRadioTrackProbe.text_id = text_id;
        GTWRadioTrackProbe.sound_hash = INT(0x34D66BC058019CE0, PTR(station_name));
        GTWRadioTrackProbe.retuning = retuning;
        if (text_id && text_id != UINT32_MAX) {
            label = (const char *)(uintptr_t)CALL(0xD0EF8A959B8A4CB9, text_id)[0];
        }
        strncpy(GTWRadioTrackProbe.lookup, label ? label : "<null>",
                sizeof(GTWRadioTrackProbe.lookup) - 1);
        if (retuning || strcmp(GTWRadioTrackProbe.current_station, station_name)) label = NULL;
        InterlockedIncrement(&GTWRadioTrackProbe.sequence);
    }
    radio_publish_track(&GTWRadioTrack, station, now, label);
}

static void update_radio(const WorldState *world, DWORD now) {
    /* Keep this order aligned with the GTA V station labels in core/radio.py. */
    static const char *const stations[] = {
        "RADIO_01_CLASS_ROCK", "RADIO_02_POP", "RADIO_03_HIPHOP_NEW", "RADIO_04_PUNK",
        "RADIO_05_TALK_01", "RADIO_06_COUNTRY", "RADIO_07_DANCE_01", "RADIO_08_MEXICAN",
        "RADIO_09_HIPHOP_OLD", "RADIO_11_TALK_02", "RADIO_12_REGGAE", "RADIO_13_JAZZ",
        "RADIO_14_DANCE_02", "RADIO_15_MOTOWN", "RADIO_16_SILVERLAKE", "RADIO_17_FUNK",
        "RADIO_18_90S_ROCK", "RADIO_20_THELAB"
    };
    static BOOL owned;
    static DWORD tuned;
    static DWORD track_at;
    DWORD station = GTWRadio.station;
    DWORD unsafe = PAUSED | BLOCKED | VEHICLE | DEAD | SWITCHING | RESPAWNING | ONLINE;
    BOOL active = (world->flags & LOADED) && !(world->flags & unsafe) &&
                  station < sizeof(stations) / sizeof(stations[0]) && radio_lease_active(&GTWRadio, now);
    if (active != owned) {
        CALL(0x1098355A16064BB3, active); /* SET_MOBILE_RADIO_ENABLED_DURING_GAMEPLAY */
        CALL(0xBF286C554784F3DF, active); /* SET_MOBILE_PHONE_RADIO_STATE */
    }
    BOOL retuned = active && (!owned || station != tuned);
    if (retuned) {
        CALL(0xC69EDA28699D5107, PTR(stations[station])); /* SET_RADIO_TO_STATION_NAME */
        tuned = station;
    }
    owned = active;
    GTWRadio.playing = active && INT(0xB35CE999E8EF317E); /* IS_MOBILE_PHONE_RADIO_ACTIVE */
    if (GTWRadio.playing) GTWRadio.frames++;
    if (retuned || now - track_at >= 500) {
        update_radio_track(station, now, GTWRadio.playing && !retuned ? stations[station] : NULL);
        track_at = now;
    }
}

static void script_main(void) {
    WorldState world = {0};
    GTWInput.status = 1;
    GTWRadio.ready = 1;
    for (;;) {
        DWORD now = GetTickCount();
        update_world(&world, now);
        if (!(world.flags & ONLINE)) {
            update_protection(&world);
            update_respawn(&world, now);
        }
        InterlockedIncrement(&GTWWorld.sequence);
        memcpy((char *)&GTWWorld + sizeof(LONG), (char *)&world + sizeof(LONG), sizeof(world) - sizeof(LONG));
        InterlockedIncrement(&GTWWorld.sequence);
        if (world.flags & ONLINE) {
            update_radio(&world, now);
            GTWRadio.ready = 0;
            update_first_person(&world, now);
            return;
        }
        update_radio(&world, now);
        update_peaceful(&world, now);
        explode_nearby(&world, now);
        if ((world.flags & LOADED) && !(world.flags & (PAUSED | BLOCKED | SWITCHING))) {
            static const char *weather_types[] = {"CLEAR", "CLOUDS", "RAIN", "FOGGY"};
            DWORD weather = InterlockedExchange((volatile LONG *)&GTWEnvironment[0].enabled, 0);
            DWORD hour = InterlockedExchange((volatile LONG *)&GTWEnvironment[1].enabled, 0);
            DWORD traffic = GTWEnvironment[2].enabled;
            if (weather && weather <= 4 && now - GTWEnvironment[0].heartbeat < 1000)
                CALL(0x29B487C359E19889, PTR(weather_types[weather - 1])); /* SET_WEATHER_TYPE_NOW */
            if (hour && hour <= 24 && now - GTWEnvironment[1].heartbeat < 1000)
                CALL(0x47C3B5848C3E45D8, hour - 1, 0, 0); /* SET_CLOCK_TIME */
            if (traffic && now - GTWEnvironment[2].heartbeat < 1000) {
                uint64_t density = float_arg(traffic == 1 ? .35f : 1.5f);
                CALL(0x245A6883D966D537, density); /* SET_VEHICLE_DENSITY_MULTIPLIER_THIS_FRAME */
                CALL(0xB3B3359379FE77D3, density); /* SET_RANDOM_VEHICLE_DENSITY_MULTIPLIER_THIS_FRAME */
            }
        }
        DWORD crowds = GTWCrowds.enabled;
        if ((world.flags & LOADED) && !(world.flags & (PAUSED | BLOCKED | SWITCHING)) &&
            crowds && now - GTWCrowds.heartbeat < 1000) {
            uint64_t density = float_arg(crowds == 1 ? .35f : 1.5f);
            CALL(0x95E3D6257B166CF2, density);  /* SET_PED_DENSITY_MULTIPLIER_THIS_FRAME */
            CALL(0x7A556143A1C03898, density, density);  /* SET_SCENARIO_PED_DENSITY_MULTIPLIER_THIS_FRAME */
        }
        restore_checkpoint(&world, now);
        update_input(&world, now);
        update_first_person(&world, now);
        script_wait(0);
    }
}

BOOL WINAPI DllMain(HMODULE instance, DWORD reason, LPVOID reserved) {
    if (reason == DLL_PROCESS_ATTACH) {
        HMODULE hook = GetModuleHandleA("ScriptHookV.dll");
        if (!hook) hook = LoadLibraryA("ScriptHookV.dll");
        if (!hook) return FALSE;
        void (*script_register)(HMODULE, void (*)(void)) = (void *)GetProcAddress(
            hook, "?scriptRegister@@YAXPEAUHINSTANCE__@@P6AXXZ@Z");
        script_unregister = (void *)GetProcAddress(hook, "?scriptUnregister@@YAXPEAUHINSTANCE__@@@Z");
        script_wait = (void *)GetProcAddress(hook, "?scriptWait@@YAXK@Z");
        native_init = (void *)GetProcAddress(hook, "?nativeInit@@YAX_K@Z");
        native_push = (void *)GetProcAddress(hook, "?nativePush64@@YAX_K@Z");
        native_call = (void *)GetProcAddress(hook, "?nativeCall@@YAPEA_KXZ");
        if (!script_register || !script_unregister || !script_wait || !native_init || !native_push || !native_call)
            return FALSE;
        script_register(instance, script_main);
    } else if (reason == DLL_PROCESS_DETACH && !reserved && script_unregister) {
        script_unregister(instance);
    }
    return TRUE;
}
