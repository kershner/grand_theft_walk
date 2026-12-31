/* Game-thread input for the checksum-pinned III 1.1 / VC 1.0 / SA 1.0 builds.
   CPad/CMouseControllerState layouts: DK22Pac/plugin-sdk (see SOURCES.md).
   Patch CALL sites, not function prologues, so existing input hooks still run. */
#include <windows.h>
#include <string.h>

/* Collision queries executed only on the game's existing input thread.
   ABI: plugin-sdk CWorld::ProcessLineOfSight and CColPoint. III uses 1.1.
   Requests are published last, completions last; at most 12 rays per update. */
#include <windows.h>
#include <math.h>
#include <stddef.h>

#define RAY_COUNT 64
typedef struct { float x, y, z; } Vector;
typedef struct {
    Vector from, to;
    DWORD flags; /* 1: vehicles, 2: check water at the ground hit */
    DWORD hit;
    Vector point, normal;
    DWORD wet;
} Ray;
typedef struct {
    DWORD protocol, game, ready;
    volatile LONG request, complete;
    DWORD count, heartbeat;
    Ray rays[RAY_COUNT];
} TerrainState;
typedef char RaySizeMustBe60[sizeof(Ray) == 60 ? 1 : -1];
typedef char HeaderMustBe28[offsetof(TerrainState, rays) == 28 ? 1 : -1];
__declspec(dllexport) TerrainState GTWTerrain = {1};

static DWORD line_address, water_address;
static LONG active_request;
static DWORD cursor, count;
static Ray batch[RAY_COUNT];

void terrain_init(DWORD game) {
    GTWTerrain.game = game;
    if (game == 1) { line_address = 0x56BA00; water_address = 0x6E8580; }
    if (game == 2) { line_address = 0x4D92D0; water_address = 0x5C2C80; }
    if (game == 3) line_address = 0x4AFA60; /* III 1.1, NOT 1.0's 0x4AF970 */
    GTWTerrain.ready = line_address != 0;
}

static int valid_vector(Vector v) {
    return isfinite(v.x) && isfinite(v.y) && isfinite(v.z)
        && fabs(v.x) < 20000 && fabs(v.y) < 20000 && fabs(v.z) < 20000;
}

static void trace(Ray *ray) {
    /* Both classic (0x28) and SA (0x2C) results fit; vectors at 0 and 0x10. */
    union { double align; BYTE bytes[48]; } collision;
    void *entity = NULL;
    unsigned char hit;
    int vehicles = !!(ray->flags & 1);
    ray->hit = 0; ray->wet = 0;
    if (!valid_vector(ray->from) || !valid_vector(ray->to)) return;
    if (fabs(ray->to.x - ray->from.x) > 16 || fabs(ray->to.y - ray->from.y) > 16
            || fabs(ray->to.z - ray->from.z) > 16) return;
    ZeroMemory(&collision, sizeof(collision));
    if (GTWTerrain.game == 3) {
        hit = ((unsigned char (__cdecl *)(Vector*,Vector*,void*,void**,int,int,int,int,int,int,int))line_address)
            (&ray->from,&ray->to,&collision,&entity,1,vehicles,0,1,1,0,0);
    } else {
        hit = ((unsigned char (__cdecl *)(Vector*,Vector*,void*,void**,int,int,int,int,int,int,int,int))line_address)
            (&ray->from,&ray->to,&collision,&entity,1,vehicles,0,1,1,0,0,0);
    }
    if (!hit) return;
    ray->point = *(Vector *)collision.bytes;
    ray->normal = *(Vector *)(collision.bytes + 16);
    if (!valid_vector(ray->point) || !valid_vector(ray->normal)) return;
    ray->hit = 1;
    if ((ray->flags & 2) && water_address) {
        float level = 0;
        unsigned char water;
        if (GTWTerrain.game == 1)
            water = ((unsigned char (__cdecl *)(float,float,float,float*,int,int))water_address)
                (ray->point.x,ray->point.y,ray->point.z,&level,0,0);
        else
            water = ((unsigned char (__cdecl *)(float,float,float,float*))water_address)
                (ray->point.x,ray->point.y,ray->point.z,&level);
        ray->wet = water && isfinite(level) && level > ray->point.z + 0.15f;
    }
}

void terrain_update(int playable) {
    DWORD budget = 12;
    LONG request = GTWTerrain.request;
    if (!GTWTerrain.ready || !playable || !request || request == GTWTerrain.complete
            || GetTickCount() - GTWTerrain.heartbeat > 1000) return;
    if (request != active_request) {
        count = GTWTerrain.count;
        if (!count || count > RAY_COUNT) return;
        CopyMemory(batch, GTWTerrain.rays, count * sizeof(Ray));
        if (request != GTWTerrain.request) return;
        active_request = request;
        cursor = 0;
    }
    while (budget-- && cursor < count) trace(&batch[cursor++]);
    if (cursor == count && GTWTerrain.request == active_request) {
        CopyMemory(GTWTerrain.rays, batch, count * sizeof(Ray));
        InterlockedExchange(&GTWTerrain.complete, active_request);
    }
}


typedef struct {
    DWORD protocol, status, game;
    volatile DWORD enabled, heartbeat, buttons, mouse_x, mouse_y;
    volatile DWORD frames, applied;
} InputState;
__declspec(dllexport) InputState GTWInput = {1};

static DWORD update_pads, pad, mouse, menu, menu_offset, pause_a, pause_b;
static DWORD disabled, player, state_size, mouse_size, mouse_offset;
static DWORD last_x, last_y;
static int owned;

typedef struct {
    DWORD protocol;
    volatile LONG ped;
    DWORD identity, issued;
} SwimRespawnState;
typedef char SwimRespawnSizeMustBe16[sizeof(SwimRespawnState) == 16 ? 1 : -1];
__declspec(dllexport) SwimRespawnState GTWSwimRespawn = {1};

static void swim_respawn_update(void) {
    LONG requested;
    DWORD info;
    BYTE focus, *ped;
    float health;
    if (GTWInput.game != 1 || GTWInput.status != 1 || !GTWSwimRespawn.ped) return;
    requested = InterlockedExchange(&GTWSwimRespawn.ped, 0);
    if (!requested || GetTickCount() - GTWSwimRespawn.issued >= 1000) return;
    focus = *(BYTE *)0xB7CD74;
    if (focus > 1 || *(BYTE *)(menu + menu_offset) || *(BYTE *)pause_a
            || *(BYTE *)pause_b || *(BYTE *)0xB5F851) return;
    info = player + focus * 0x190;
    if (*(LONG *)info != requested || *(BYTE *)(info + 0xDC)) return;
    if (requested < 0x10000) return;
    ped = (BYTE *)requested;
    health = *(float *)(ped + 0x540);
    if (*(DWORD *)(ped + 0x20) != GTWSwimRespawn.identity || !isfinite(health) || health <= 0.0f) return;

    /* The game caps player damage at 12.5 here. Keep the player alive
       until the drowning event itself takes the last health and aborts swimming. */
    if (health > 5.0f) *(float *)(ped + 0x540) = 5.0f;
    ((unsigned char (__cdecl *)(void *, void *, int, int, int, BYTE))0x73A530)
        (ped, ped, 53 /* drowning */, 10000, 3 /* torso */, 0);
    if (*(float *)(ped + 0x540) > 0.0f) *(float *)(ped + 0x540) = health;
}

static void apply_mouse(float *movement, LONG dx, LONG dy) {
    /* These are per-frame deltas, not velocities. Some game/input paths retain
       the previous mouse state. Replace it even for zero input so a consumed
       pulse cannot accumulate or keep turning after the command has ended. */
    movement[0] = dx >= -2000 && dx <= 2000 ? (float)dx : 0;
    movement[1] = dy >= -2000 && dy <= 2000 ? (float)dy : 0;
}

static int playable(void) {
    DWORD ped = *(DWORD *)player;
    if (*(BYTE *)(menu + menu_offset) || *(BYTE *)pause_a || *(BYTE *)pause_b)
        return 0;
    if (GTWInput.game == 3 ? *(BYTE *)disabled : *(WORD *)disabled) return 0;
    return ped >= 0x10000 && ped < 0x80000000;
}

/* On-foot audio runs on this same game thread. The classic games use their
   looping frontend audio path; only the MUSIC mode changes, never gameplay.
   Layouts/ABIs: plugin-sdk III cMusicManager (1.1), VC cDMAudio and reVC
   cMusicManager; gta-reversed SA CAERadioTrackManager. TinyCC fastcall puts
   the object in ECX and an unused dummy in EDX, matching the thiscall ABI. */
typedef struct {
    DWORD protocol, game, ready;
    volatile DWORD enabled, heartbeat, station, playing, frames;
} RadioState;
typedef char RadioSizeMustBe32[sizeof(RadioState) == 32 ? 1 : -1];
__declspec(dllexport) RadioState GTWRadio = {1};
__declspec(dllexport) volatile DWORD GTWRadioStream = 0xFFFFFFFF;
__declspec(dllexport) struct {
    volatile LONG sequence;
    DWORD station, updated, milliseconds;
} GTWRadioPosition;
typedef void (__fastcall *Audio0)(void *, void *);
typedef void (__fastcall *Audio1)(void *, void *, DWORD);
typedef void (__fastcall *Audio2)(void *, void *, DWORD, DWORD);
typedef void (__fastcall *AudioSA)(void *, void *, int, int, float, int);
typedef unsigned char (__fastcall *AudioQuery)(void *, void *);
typedef int (__fastcall *AudioTrackQuery)(void *, void *);
typedef DWORD (__fastcall *AudioStreamPosition)(void *, void *, DWORD);
typedef unsigned char (__fastcall *AudioStreamPlaying)(void *, void *, DWORD);
typedef void (__fastcall *AudioFrequency)(void *, void *, int, int, float);
static DWORD radio_owned, radio_station;
static DWORD music, music_mode, music_upcoming, change_music, play_music, stop_music;
static DWORD sample_manager, stream_playing, stream_position;
static DWORD sa_radio_start = 0x4EB3C0, sa_radio_stop = 0x4E9820, sa_radio_query = 0x4E8350;
static DWORD sa_radio_pause = 0x4EA590, sa_frequency = 0x4D8960, sa_hardware = 0xB5F8B8;
static DWORD sa_playing_track = 0x4D8F90, sa_track_time = 0x4D8F60;

/* SA 1.0 CAEStreamThread::Service assumes every initialised decoder has a
   positive duration, then divides by it at 0x4F1464. Reject invalid lengths
   via its existing decoder-delete/next-stream path, before that division.
   This also covers ordinary vehicle radio and other streamed game audio. */
__declspec(dllexport) struct {
    DWORD protocol, installed;
    volatile LONG skipped;
} GTWAudioGuard = {1};

static void stream_guard_code(BYTE *code, DWORD success, DWORD failure) {
    static const BYTE body[] = {
        0x8B,0x1F,0xFF,0x53,0x08, /* original: vtable; GetStreamLengthMs */
        0x85,0xC0,0x7F,0x0E,      /* positive -> original cursor calculation */
        0xF0,0xFF,0x05,0,0,0,0,   /* lock inc skipped (audio worker thread) */
        0x8B,0xCF,                /* ECX decoder for original destructor */
        0xE9,0,0,0,0,             /* invalid -> existing failed-decoder path */
        0xE9,0,0,0,0              /* valid -> original code, EAX unchanged */
    };
    memcpy(code, body, sizeof(body));
    *(DWORD *)(code + 12) = (DWORD)&GTWAudioGuard.skipped;
    *(DWORD *)(code + 19) = failure - (DWORD)(code + 23);
    *(DWORD *)(code + 24) = success - (DWORD)(code + 28);
}

static int install_stream_guard(void) {
    BYTE *code;
    DWORD previous, ignored;
    const DWORD site = 0x4F1457;
    if (memcmp((void *)site, "\x8B\x1F\xFF\x53\x08", 5)
            || memcmp((void *)0x4F1497, "\x8B\x07\x6A\x01\xFF\x50\x18", 7)) return 0;
    code = VirtualAlloc(NULL, 4096, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    if (!code) return 0;
    stream_guard_code(code, site + 5, 0x4F1497);
    if (!VirtualProtect(code, 4096, PAGE_EXECUTE_READ, &previous)
            || !VirtualProtect((void *)site, 5, PAGE_EXECUTE_READWRITE, &previous)) {
        VirtualFree(code, 0, MEM_RELEASE);
        return 0;
    }
    FlushInstructionCache(GetCurrentProcess(), code, 28);
    *(BYTE *)site = 0xE9;
    *(DWORD *)(site + 1) = (DWORD)code - site - 5;
    FlushInstructionCache(GetCurrentProcess(), (void *)site, 5);
    VirtualProtect((void *)site, 5, previous, &ignored);
    GTWAudioGuard.installed = 1;
    return 1;
}

static int radio_allowed(void) {
    DWORD ped = *(DWORD *)player;
    if (!GTWRadio.enabled || GetTickCount() - GTWRadio.heartbeat >= 1500 || !playable()) return 0;
    if (GTWInput.game == 1)
        return *(float *)(ped + 0x540) > 0 && !(*(BYTE *)(ped + 0x46D) & 1);
    if (GTWInput.game == 2)
        return *(float *)(ped + 0x354) > 0 && !*(BYTE *)(ped + 0x3AC);
    return *(float *)(ped + 0x2C0) > 0 && !*(BYTE *)(ped + 0x314);
}

static void __fastcall radio_check_pause(void *object, void *unused) {
    /* SA's normal CheckForPause also STOPS radio whenever no vehicle exists.
       While we own an on-foot lease, preserve its normal unpaused frequency
       instead. Menus, expired leases and ordinary vehicle radio use the game. */
    if (radio_owned && radio_allowed()) {
        BYTE *manager = (BYTE *)object;
        manager[5] = 0;
        ((AudioFrequency)sa_frequency)((void *)sa_hardware, 0, *(WORD *)(manager + 0x64), 0, 1.0f);
    } else {
        ((Audio0)sa_radio_pause)(object, 0);
    }
}

static void radio_stop(void) {
    GTWRadioStream = 0xFFFFFFFF;
    if (!radio_owned) return;
    if (GTWInput.game == 1) {
        ((Audio2)sa_radio_stop)((void *)0x8CB6F8, 0, 0, 0);
    } else if (*(BYTE *)music_mode == 0) {
        /* A cutscene or the game may have taken audio ownership meanwhile. */
        ((Audio0)stop_music)((void *)music, 0);
        ((Audio1)change_music)((void *)music, 0, 1);
    } else if (GTWInput.game == 2 && *(BYTE *)music_upcoming == 0) {
        ((Audio1)change_music)((void *)music, 0, 1);
    }
    radio_owned = GTWRadio.playing = 0;
}

static void radio_position(DWORD station, BOOL switching) {
    DWORD milliseconds = 0xFFFFFFFF;
    BOOL tuned = GTWInput.game == 3
        ? *(BYTE *)(music + 3) == station && *(BYTE *)0x650B7C
        : *(DWORD *)(music + 0x3988) == station;
    if (!switching && tuned && *(BYTE *)music_mode == 0 &&
            ((AudioStreamPlaying)stream_playing)((void *)sample_manager, 0, 0)) {
        milliseconds = ((AudioStreamPosition)stream_position)((void *)sample_manager, 0, 0);
    }
    InterlockedIncrement(&GTWRadioPosition.sequence);
    GTWRadioPosition.station = station;
    GTWRadioPosition.updated = GetTickCount();
    GTWRadioPosition.milliseconds = milliseconds;
    InterlockedIncrement(&GTWRadioPosition.sequence);
}

static void radio_update(void) {
    DWORD station, limit = GTWInput.game == 1 ? 11 : 9;
    if (!GTWRadio.ready || !playable()) return;
    station = GTWRadio.station;
    if (!radio_allowed() || station >= limit) { radio_stop(); return; }
    if (GTWInput.game == 1) {
        if (!radio_owned || station != radio_station
                || !((AudioQuery)sa_radio_query)((void *)0x8CB6F8, 0)) {
            GTWRadioStream = 0xFFFFFFFF;
            ((AudioSA)sa_radio_start)((void *)0x8CB6F8, 0, station + 1, 0, 0.0f, 0);
        } else {
            /* The playing ID follows the stream, including adverts and DJ breaks. */
            GTWRadioStream = ((AudioTrackQuery)sa_track_time)((void *)sa_hardware, 0) >= 0
                ? (DWORD)((AudioTrackQuery)sa_playing_track)((void *)sa_hardware, 0)
                : 0xFFFFFFFF;
        }
    } else {
        /* Do not take over cutscenes or an uninitialised audio manager. */
        if (!*(BYTE *)music || *(BYTE *)(music + 1)
                || *(BYTE *)music_mode > 1
                || (music_upcoming && *(BYTE *)music_upcoming > 1)) {
            radio_owned = GTWRadio.playing = 0;
            return;
        }
        BOOL switching = !radio_owned || station != radio_station
                || (*(BYTE *)music_mode == 1
                    && (!music_upcoming || *(BYTE *)music_upcoming == 1));
        if (switching) {
            ((Audio1)change_music)((void *)music, 0, 0);
            ((Audio2)play_music)((void *)music, 0, station, 1);
        }
        radio_position(station, switching);
    }
    radio_owned = GTWRadio.playing = 1;
    radio_station = station;
    GTWRadio.frames++;
}

/* Classic cheat functions must run on the game thread. */
__declspec(dllexport) struct {
    volatile LONG action;
    volatile DWORD issued;
} GTWCrowdAction;

/* Advertise the undo action only to controllers using this bridge version. */
__declspec(dllexport) DWORD GTWCrowdPanicOff = 1;

#define PANIC_TYPES 19
#define PANIC_PED_LIMIT 2000
typedef struct {
    DWORD before[5], changed[5];
} PanicRelationship;
typedef struct {
    PanicRelationship relationship;
    BYTE generation;
} PanicPed;
typedef struct {
    BYTE *objects, *flags;
    int count;
} PanicPedPool;
typedef enum { PANIC_CAPTURE, PANIC_COMPARE, PANIC_RESTORE } PanicPhase;

static PanicRelationship panic_types[PANIC_TYPES];
static PanicPed panic_peds[PANIC_PED_LIMIT];
static PanicPedPool *panic_pool;
static BYTE *panic_objects, *panic_flags;
static DWORD *panic_table;
static BYTE panic_active, panic_riot_before;
static DWORD panic_chaos_before;
static int panic_ped_count;

static DWORD *panic_type(int index) {
    if (GTWInput.game == 1) return *(DWORD **)0xC0BBE8 + (index + 4) * 5;
    return (*(DWORD **)(GTWInput.game == 2 ? 0xA0DA64 + (index + 4) * 4
                                           : 0x94174C + (index + 4) * 4)) + 6;
}

static PanicPedPool *panic_sa_pool(void) {
    PanicPedPool *pool = *(PanicPedPool **)0xB74490;
    if (!pool || !pool->objects || !pool->flags
            || pool->count < 0 || pool->count > PANIC_PED_LIMIT) return NULL;
    return pool;
}

static DWORD *panic_sa_ped(PanicPedPool *pool, int index) {
    BYTE *ped = pool->objects + index * 0x7C4;
    if ((pool->flags[index] & 0x80) || *(DWORD *)(ped + 0x598) < 4) return NULL;
    return (DWORD *)(ped + 0x4E0);
}

static void panic_relationship(PanicRelationship *saved, DWORD *current, int words, PanicPhase phase) {
    int i;
    for (i = 0; i < words; i++) {
        if (phase == PANIC_CAPTURE) saved->before[i] = current[i];
        else if (phase == PANIC_COMPARE) saved->changed[i] = saved->before[i] ^ current[i];
        else current[i] = (current[i] & ~saved->changed[i]) | (saved->before[i] & saved->changed[i]);
    }
}

/* A ped spawned during panic may have copied its type's entire relationship
   record. Only undo that copy when the record still matches it exactly. */
static void panic_restore_spawn(DWORD *relationship) {
    DWORD kind = *(DWORD *)((BYTE *)relationship + (0x598 - 0x4E0));
    int i;
    PanicRelationship *saved;
    if (kind < 4 || kind >= 4 + PANIC_TYPES) return;
    saved = &panic_types[kind - 4];
    for (i = 0; i < 5; i++)
        if (relationship[i] != (saved->before[i] ^ saved->changed[i])) return;
    memcpy(relationship, saved->before, sizeof(saved->before));
}

static void panic_relationships(PanicPhase phase) {
    int i, limit = GTWInput.game == 1 ? PANIC_TYPES : 17;
    int words = GTWInput.game == 1 ? 5 : 1;
    PanicPedPool *pool;
    if (GTWInput.game != 1 || panic_table == *(DWORD **)0xC0BBE8)
        for (i = 0; i < limit; i++)
            panic_relationship(&panic_types[i], panic_type(i), words, phase);
    if (GTWInput.game != 1) return;
    pool = panic_sa_pool();
    if (!pool || pool != panic_pool || pool->objects != panic_objects || pool->flags != panic_flags)
        return;
    for (i = 0; i < pool->count; i++) {
        DWORD *relationship = panic_sa_ped(pool, i);
        if (!relationship) {
            if (phase == PANIC_CAPTURE) panic_peds[i].generation = 0x80;
            continue;
        }
        if (phase == PANIC_CAPTURE) panic_peds[i].generation = pool->flags[i];
        if (i < panic_ped_count && panic_peds[i].generation == pool->flags[i])
            panic_relationship(&panic_peds[i].relationship, relationship, words, phase);
        else if (phase == PANIC_RESTORE && panic_table == *(DWORD **)0xC0BBE8)
            panic_restore_spawn(relationship);
    }
}

static void panic_stop(void) {
    if (!panic_active) return;
    panic_relationships(PANIC_RESTORE);
    if (GTWInput.game == 1) *(BYTE *)0x96913E = 0;
    if (GTWInput.game == 2) {
        DWORD *chaos = (DWORD *)0x9B5F8C;
        if (*chaos >= panic_chaos_before && *chaos - panic_chaos_before >= 1000)
            *chaos -= 1000;
        *(BYTE *)0xA10B2E = panic_riot_before;
    }
    panic_active = 0;
}

static void crowd_theme_update(void) {
    LONG action;
    if (!GTWCrowdAction.action || !playable()) return;
    action = InterlockedExchange(&GTWCrowdAction.action, 0);
    if (GetTickCount() - GTWCrowdAction.issued >= 1000) return;
    if (action == 4) {
        panic_stop();
        return;
    }
    if (action == 3) {
        if (panic_active) return;
        if (GTWInput.game == 1) {
            panic_table = *(DWORD **)0xC0BBE8;
            panic_pool = panic_sa_pool();
            if (!panic_table || !panic_pool || *(BYTE *)0x96913E) return;
            panic_objects = panic_pool->objects;
            panic_flags = panic_pool->flags;
            panic_ped_count = panic_pool->count;
        }
        if (GTWInput.game == 2) {
            panic_riot_before = *(BYTE *)0xA10B2E;
            panic_chaos_before = *(DWORD *)0x9B5F8C;
        }
        panic_relationships(PANIC_CAPTURE);
    }
    if (action == 3 && GTWInput.game == 3)
        ((void (__cdecl *)(void))0x491280)(); /* GTA III 1.1 MayhemCheat */
    else if (action == 3 && GTWInput.game == 2) {
        const char *key;
        for (key = "FIGHTFIGHTFIGHT"; *key; key++) {
            /* The stock x86 function takes the pad in ECX and pops the key. */
            __asm__ volatile ("pushl %0; call *%1"
                : : "r"((int)*key), "r"(0x4ABD20), "c"(0x7DBCB0)
                : "eax", "edx", "memory", "cc");
        }
    } else if (action == 3 && GTWInput.game == 1)
        ((void (__cdecl *)(void))0x439B20)(); /* San Andreas MayhemCheat */
    else if (action == 1 && GTWInput.game == 1)
        ((void (__cdecl *)(void))0x4391D0)(); /* ElvisLivesCheat */
    else if (action == 2 && GTWInput.game == 1)
        ((void (__cdecl *)(void))0x439230)(); /* BeachPartyCheat */
    if (action == 3) {
        panic_relationships(PANIC_COMPARE);
        panic_active = 1;
    }
}

#include "explode.h"

__declspec(dllexport) ExplodeRequest GTWExplode;

static void explode_update(void) {
    static const struct {
        DWORD pool, stride, type, health, created, slot;
    } layouts[] = {
        {0xB74494, 0xA18, 0x590, 0x4C0, 0x4A4, 0xA4}, /* San Andreas */
        {0xA0FDE4, 0x5DC, 0x29C, 0x204, 0x1F8, 0x80}, /* Vice City */
        {0x943294, 0x5A8, 0x284, 0x200, 0x1F4, 0x74}, /* GTA III */
    };
    const DWORD game = GTWInput.game;
    uintptr_t *pool;
    ExplodeTargets targets = {0};
    DWORD i;
    if (!playable() || game < 1 || game > 3 || !explode_requested(&GTWExplode, GetTickCount())) return;
    pool = *(uintptr_t **)layouts[game - 1].pool;
    if (!pool || !pool[0] || !pool[1] || pool[2] > 4096) return;
    for (i = 0; i < pool[2]; i++) {
        uintptr_t car = pool[0] + layouts[game - 1].stride * i;
        const float *position;
        if (((const BYTE *)pool[1])[i] & 0x80) continue;
        if (*(DWORD *)(car + layouts[game - 1].type) != 0 ||
            !(*(float *)(car + layouts[game - 1].health) > 0) ||
            *(BYTE *)(car + layouts[game - 1].created) == 2) continue;
        if (game == 1) {
            uintptr_t matrix = *(uintptr_t *)(car + 0x14);
            position = (const float *)(matrix ? matrix + 0x30 : car + 4);
        } else {
            position = (const float *)(car + 0x34);
        }
        explode_consider(&targets, car, position[0] - GTWExplode.x,
                         position[1] - GTWExplode.y, position[2] - GTWExplode.z);
    }
    for (i = 0; i < EXPLODE_CAP && targets.car[i]; i++) {
        uintptr_t car = targets.car[i];
        uintptr_t blow_up = *(uintptr_t *)(*(uintptr_t *)car + layouts[game - 1].slot);
        /* Native thiscall, with a second stack argument in San Andreas. */
        if (game == 1) {
            __asm__ volatile ("pushl $0; pushl $0; call *%0" : : "r"(blow_up), "c"(car)
                              : "eax", "edx", "memory", "cc");
        } else {
            __asm__ volatile ("pushl $0; call *%0" : : "r"(blow_up), "c"(car)
                              : "eax", "edx", "memory", "cc");
        }
    }
}

static void __cdecl update(void) {
    DWORD bits, x, y, foreground_pid = 0;
    LONG dx, dy;
    short *state;
    float *movement;
    int active, background;
    ((void (__cdecl *)(void))update_pads)();
    GTWInput.frames++;
    swim_respawn_update();
    terrain_update(playable());
    radio_update();
    crowd_theme_update();
    explode_update();
    x = GTWInput.mouse_x;
    y = GTWInput.mouse_y;
    dx = (LONG)(x - last_x);
    dy = (LONG)(y - last_y);
    last_x = x;
    last_y = y;
    active = GTWInput.enabled && GetTickCount() - GTWInput.heartbeat < 500;
    if (!active || !playable()) {
        /* Keep a timed-out lease neutral on every frame: the native updater can
           retain its temporary controller state while the window is inactive.
           Normal input returns when the lease is explicitly closed. Never
           clear native controls while a frontend menu is open. */
        if ((GTWInput.enabled || owned) && playable()) {
            memset((void *)pad, 0, state_size);
            memset((void *)mouse, 0, mouse_size);
        }
        owned = 0;
        return;
    }
    GetWindowThreadProcessId(GetForegroundWindow(), &foreground_pid);
    background = foreground_pid != GetCurrentProcessId();
    if (background) {
        memset((void *)pad, 0, state_size);
        memset((void *)mouse, 0, mouse_size);
    }
    state = (short *)pad;
    bits = GTWInput.buttons;
    if (bits & 1) state[1] = -128; /* forward */
    if (bits & 2) state[1] = 128;  /* back */
    if (bits & 4) state[14] = 128; /* jump */
    if (bits & 8) state[15] = 128; /* release a ledge */
    if ((bits & 16) && GTWInput.game == 1) state[21] = 128; /* SA walk */
    movement = (float *)(mouse + mouse_offset);
    apply_mouse(movement, dx, dy);
    GTWInput.applied++;
    owned = 1;
}

/* DirectInput can re-enter GetMouseSetUp during its first CreateDevice call,
   before RenderWare exists. Only query the display mode after RW is ready. */
static DWORD rw_instance = 0xC97B24, display_query = 0x745CA0;
static unsigned char __cdecl display_exclusive(void) {
    if (!*(DWORD *)rw_instance) return 0; /* RwEngineInstance, SA 1.0 */
    return ((unsigned char (__cdecl *)(void))display_query)();
}

static int redirect_call(DWORD site, DWORD target) {
    DWORD old_protection;
    if (!VirtualProtect((void *)site, 5, PAGE_EXECUTE_READWRITE, &old_protection))
        return 0;
    *(DWORD *)(site + 1) = target - (site + 5);
    VirtualProtect((void *)site, 5, old_protection, &old_protection);
    FlushInstructionCache(GetCurrentProcess(), (void *)site, 5);
    return 1;
}

static int install(void) {
    static const DWORD sa[] = {0x53BEE6,0x53E78B,0x57C607,0x57D7C5,0x731540,0x748B17};
    static const DWORD vc[] = {0x490476,0x4A4412,0x4A5C7E,0x4A669F,0x4AB0A0,0x54460C,
                              0x5FFFD9,0x60018F,0x61D9F4,0x61DBB6,0x61DD47};
    static const DWORD iii[] = {0x48AEFB,0x48C950,0x48DEEF,0x48E7D7,0x582DE9,0x582F7C,0x592EBC};
    const DWORD *calls;
    DWORD count, i;
    char path[MAX_PATH], *name;
    if (sizeof(void *) != 4 || GetModuleHandleA(NULL) != (HMODULE)0x400000) return 0;
    if (!GetModuleFileNameA(NULL, path, sizeof(path))) return 0;
    name = strrchr(path, '\\');
    name = name ? name + 1 : path;
    if (!lstrcmpiA(name, "gta_sa.exe")) {
        GTWInput.game = 1; calls = sa; count = sizeof(sa)/sizeof(*sa);
        update_pads = 0x541DD0; pad = 0xB73458; mouse = 0xB73418;
        menu = 0xBA6748; menu_offset = 0x5C;
        pause_a = 0xB7CB48; pause_b = 0xB7CB49; disabled = pad + 0x10E;
        player = 0xB7CD98; state_size = 48; mouse_size = 20; mouse_offset = 12;
    } else if (!lstrcmpiA(name, "gta-vc.exe")) {
        GTWInput.game = 2; calls = vc; count = sizeof(vc)/sizeof(*vc);
        update_pads = 0x4AB6C0; pad = 0x7DBCB0; mouse = 0x94D788;
        menu = 0x869630; menu_offset = 0x38;
        pause_a = 0xA10B36; pause_b = 0xA10B76; disabled = pad + 0xF0;
        player = 0x94AD28; state_size = 42; mouse_size = 16; mouse_offset = 8;
    } else if (!lstrcmpiA(name, "gta3.exe")) {
        GTWInput.game = 3; calls = iii; count = sizeof(iii)/sizeof(*iii);
        update_pads = 0x4927E0; pad = 0x6F0360; mouse = 0x8809A0;
        menu = 0x8F5A8C; menu_offset = 0x111;
        pause_a = 0x95CF34; pause_b = 0x95CF69; disabled = pad + 0xDF;
        player = 0x9414A8; state_size = 42; mouse_size = 16; mouse_offset = 8;
    } else return 0;
    /* Validate every call before modifying any of them. Python also verifies
       the complete executable hash before allowing a managed launch. */
    for (i = 0; i < count; i++) {
        if (*(BYTE *)calls[i] != 0xE8 || calls[i] + 5 + *(DWORD *)(calls[i]+1) != update_pads)
            return 0;
    }
    if (GTWInput.game == 1 && (*(BYTE *)0x53F316 != 0xE8
            || 0x53F31B + *(DWORD *)0x53F317 != 0x745CA0)) return 0;
    if (GTWInput.game == 1 && (*(BYTE *)0x4EBE90 != 0xE8
            || 0x4EBE95 + *(DWORD *)0x4EBE91 != sa_radio_pause)) return 0;
    terrain_init(GTWInput.game);
    if (GTWInput.game == 3) {
        music = 0x8F3A18; music_mode = music + 2;
        change_music = 0x57D660; play_music = 0x57E630; stop_music = 0x57E720;
        sample_manager = 0x7341E0; stream_playing = 0x5685E0; stream_position = 0x568480;
    } else if (GTWInput.game == 2) {
        /* VC 1.0 addresses also verified against the checksum-pinned executable. */
        music = 0x980038; music_mode = music + 0x398D; music_upcoming = music + 0x398C;
        change_music = 0x5FC540; play_music = 0x5FA5B0; stop_music = 0x5FA590;
        sample_manager = 0x983B90; stream_playing = 0x5D5CC0; stream_position = 0x5D5E70;
    }
    GTWRadio.game = GTWInput.game;
    GTWRadio.ready = 1;
    if (GTWInput.game == 1 && !install_stream_guard()) return 0;
    for (i = 0; i < count; i++) {
        if (!redirect_call(calls[i], (DWORD)update)) return 0;
    }
    if (GTWInput.game == 1 && !redirect_call(0x53F316, (DWORD)display_exclusive)) return 0;
    if (GTWInput.game == 1 && !redirect_call(0x4EBE90, (DWORD)radio_check_pause)) return 0;
    return 1;
}

BOOL WINAPI DllMain(HINSTANCE module, DWORD reason, LPVOID reserved) {
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(module);
        GTWInput.status = install() ? 1 : 2;
    }
    return TRUE;
}
