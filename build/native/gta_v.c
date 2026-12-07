/* Story Mode only. Script Hook V native hashes and ABI come from its SDK
   and the alloc8or GTA V native database. */
#include <windows.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>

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
#define MOVEMENT_FLAGS (AIRBORNE | WATER | CLIMBING)
#define RECOVERY_JUMP 32
#define NORMAL_JUMP 64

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

typedef char WorldSize[sizeof(WorldState) == 136 ? 1 : -1];
__declspec(dllexport) InputState GTWInput = {3, 0, GAME_ID};
__declspec(dllexport) WorldState GTWWorld;
__declspec(dllexport) CameraState GTWCamera;
__declspec(dllexport) CheckpointState GTWCheckpoint;

static void (*native_init)(uint64_t);
static void (*native_push)(uint64_t);
static uint64_t *(*native_call)(void);
static void (*script_wait)(DWORD);
static void (*script_unregister)(HMODULE);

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
    if (!INT(0x49C32D60007AFA47, player) || !INT(0x5A859503B0C08678)
            || INT(0x991251AFC3981F84) || INT(0x47E4E977581C5B55, ped))
        world->flags |= BLOCKED;
    if (INT(0x997ABD671D25CA0B, ped, 1)) world->flags |= VEHICLE;
    if (INT(0x886E37EC497200B6, ped) || INT(0xFB92A102F1C4DFA3, ped))
        world->flags |= AIRBORNE;
    if (INT(0x53E8CB4F48BFE623, ped))  /* IS_PED_CLIMBING */
        world->flags |= AIRBORNE | CLIMBING;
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
        world->position.z -= (!(world->flags & AIRBORNE) && height > 0.2f && height < 1.5f) ? height : 0.95f;
    }
    static DWORD place_at;
    if (!world->place[0] || now - place_at >= 950) {
        DWORD street = 0, crossing = 0;
        CALL(0x2EB41072B4C1E4C0, float_arg(world->position.x), float_arg(world->position.y),
             float_arg(world->position.z), PTR(&street), PTR(&crossing));
        const char *place = (const char *)(uintptr_t)CALL(0xD0EF8A959B8A4CB9, street)[0];
        if (!place || !*place) {
            const char *zone = (const char *)(uintptr_t)CALL(0xCD90657D4C30E1CA,
                float_arg(world->position.x), float_arg(world->position.y), float_arg(world->position.z))[0];
            if (zone && *zone) place = (const char *)(uintptr_t)CALL(0x7B5280EBA9840C72, PTR(zone))[0];
        }
        if (place && *place && strcmp(place, "NULL")) {
            strncpy(world->place, place, sizeof(world->place) - 1);
        } else {
            world->place[0] = 0;
        }
        place_at = now;
    }
}

static void update_input(const WorldState *world, DWORD now) {
    static DWORD seen_x, seen_y, last_ped;
    static BOOL walking, jump_held, recovery_attempted;
    DWORD x = GTWInput.mouse_x, y = GTWInput.mouse_y;
    LONG dx = (LONG)(x - seen_x), dy = (LONG)(y - seen_y);
    seen_x = x;
    seen_y = y;
    ++GTWInput.frames;
    int playable = (world->flags & ~MOVEMENT_FLAGS) == LOADED;
    DWORD buttons = GTWInput.buttons;
    DWORD direction = buttons & 3;
    int active = playable && GTWInput.enabled && now - GTWInput.heartbeat < 500;
    int move = active && (direction == 1 || direction == 2);
    BOOL jump_pressed = active && (buttons & 4);
    BOOL jump = jump_pressed && !jump_held && !(world->flags & (AIRBORNE | WATER));
    jump_held = jump_pressed;
    BOOL recovery = active && (buttons & RECOVERY_JUMP);
    if (!recovery) recovery_attempted = FALSE;
    if (walking && (!move || last_ped != world->ped || (world->flags & WATER))) {
        if ((world->flags & LOADED) && last_ped == world->ped)
            CALL(0x433083750C5E064A, last_ped, float_arg(3.0f));
        walking = FALSE;
    }
    if (!playable) return;

    LONG request = GTWCamera.request;
    if (request != GTWCamera.complete && GTWCamera.mode <= 4) {
        CALL(0x5A4F9EDF1673F704, GTWCamera.mode);
        InterlockedExchange(&GTWCamera.complete, request);
    }
    if (!active) return;
    if (dx) {
        float heading = FLOAT(0x743607648ADD4587);
        CALL(0xB4EC2312F4E5B1F1, float_arg(heading - clamp(dx, -64, 64) * 0.22f));
    }
    if (dy) {
        CALL(0xE8A25867FBA3B05E, 0, 2, float_arg(clamp(dy * 0.35f, -1, 1)));
    }
    BOOL recovery_jump = recovery && !recovery_attempted && !(world->flags & MOVEMENT_FLAGS);
    if (recovery_jump) {
        float heading = world->camera_heading;
        if (heading < 0) heading += 360.0f;
        CALL(0x8E2530AA8ADA980E, world->ped, float_arg(heading));  /* SET_ENTITY_HEADING */
        recovery_attempted = TRUE;
    }
    if ((buttons & NORMAL_JUMP) && !(world->flags & WATER)) {
        /* Use ordinary jump input so the game can choose to vault or climb. */
        CALL(0xE8A25867FBA3B05E, 0, 22, float_arg(1.0f));  /* INPUT_JUMP */
    } else if (recovery_jump || jump) {
        CALL(0x0AE4086104E067B1, world->ped, 1, 1, 0);  /* TASK_JUMP with super jump */
    }
    if (move) {
        int on_land = !(world->flags & WATER);
        int slow_walk = on_land && world->camera_mode == 4;
        if (on_land) {
            CALL(0x433083750C5E064A, world->ped, float_arg(slow_walk ? 0.60f : 1.0f));
            if (slow_walk)
                CALL(0x085BF80FA50A39D1, world->ped, float_arg(0.55f));  /* per-frame gait speed */
            last_ped = world->ped;
            walking = TRUE;
        }
        float stride = slow_walk ? 0.50f : 1.0f;
        CALL(0xE8A25867FBA3B05E, 0, 31, float_arg(direction == 1 ? -stride : stride));
    }
    ++GTWInput.applied;
}

static void restore_checkpoint(const WorldState *world, DWORD now) {
    LONG request = GTWCheckpoint.request;
    if (!request || request == GTWCheckpoint.complete || world->flags != LOADED) return;
    GTWCheckpoint.status = 0;
    if (now - GTWCheckpoint.heartbeat <= 1000 && GTWCheckpoint.model == world->model
            && valid_point(GTWCheckpoint.position) && GTWCheckpoint.heading >= 0 && GTWCheckpoint.heading <= 360) {
        int player = INT(0x4F8644AF03D0E0D6);
        Vector target = GTWCheckpoint.position;
        CALL(0xAD15F075A4DA0FDE, player, float_arg(target.x), float_arg(target.y), float_arg(target.z),
             float_arg(GTWCheckpoint.heading), 0, 1, 0);
        GTWCheckpoint.status = 1;
    }
    InterlockedExchange(&GTWCheckpoint.complete, request);
}

static void script_main(void) {
    WorldState world = {0};
    GTWInput.status = 1;
    for (;;) {
        DWORD now = GetTickCount();
        update_world(&world, now);
        InterlockedIncrement(&GTWWorld.sequence);
        memcpy((char *)&GTWWorld + sizeof(LONG), (char *)&world + sizeof(LONG), sizeof(world) - sizeof(LONG));
        InterlockedIncrement(&GTWWorld.sequence);
        if (world.flags & ONLINE) return;
        restore_checkpoint(&world, now);
        update_input(&world, now);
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
