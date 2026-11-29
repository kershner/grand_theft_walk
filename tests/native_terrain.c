/* Standalone x86 ABI/mailbox test. Uses fake engine functions, never a game.
   tcc -o runtime/native-terrain-tests.exe tests/native_terrain.c */
#include <assert.h>
#include <stdio.h>
#include "../build/native/background_input.c"

static int calls;

static int decoder_length, decoder_fallbacks;
static void *decoder_vtable[3];
static void **decoder = decoder_vtable;

static int __fastcall fake_decoder_length(void *object, void *unused) {
    assert(object == &decoder);
    return decoder_length;
}

static int __fastcall fake_decoder_fallback(void *object, void *unused) {
    assert(object == &decoder);
    decoder_fallbacks++;
    return -1;
}

static void test_stream_guard(void) {
    BYTE *code = VirtualAlloc(NULL, 4096, MEM_RESERVE | MEM_COMMIT, PAGE_EXECUTE_READWRITE);
    int (__cdecl *run)(void *) = (void *)code;
    int i, lengths[] = {0, -1, -2147483647-1, 1, 100, 2147483647};
    BYTE caller[] = {0x53,0x57,0x8B,0x7C,0x24,0x0C,0x8B,0xCF,
                     0xE8,0,0,0,0,0x5F,0x5B,0xC3};
    BYTE divide[] = {0x8B,0xC8,0xB8,123,0,0,0,0x31,0xD2,0xF7,0xF1,0x8B,0xC2,0xC3};
    assert(code);
    decoder_vtable[2] = fake_decoder_length;
    memcpy(code, caller, sizeof(caller));
    *(DWORD *)(code + 9) = (DWORD)(code + 64) - (DWORD)(code + 13);
    memcpy(code + 128, divide, sizeof(divide));
    stream_guard_code(code + 64, (DWORD)(code + 128), (DWORD)fake_decoder_fallback);
    FlushInstructionCache(GetCurrentProcess(), code, 4096);
    GTWAudioGuard.skipped = 0;
    for (i = 0; i < 6000; i++) {
        decoder_length = lengths[i % 6];
        assert(run(&decoder) == (decoder_length <= 0 ? -1 : 123 % decoder_length));
    }
    assert(decoder_fallbacks == 3000 && GTWAudioGuard.skipped == 3000);
    VirtualFree(code, 0, MEM_RELEASE);
}

static BYTE fake_music[0x4000], fake_ped[0x800], fake_menu, fake_pause;
static WORD fake_disabled;
static DWORD fake_player;
static int audio_starts, audio_stops, audio_station, audio_on;
static int audio_pauses, audio_frequencies;

static void __fastcall fake_pause_check(void *object, void *unused) {
    assert(object == fake_music);
    audio_pauses++;
}
static void __fastcall fake_frequency(void *object, void *unused, int channel, int id, float factor) {
    assert((DWORD)object == sa_hardware && channel == 37 && id == 0 && factor == 1.0f);
    audio_frequencies++;
}

static void __fastcall fake_mode(void *object, void *unused, DWORD mode) {
    assert(object == fake_music);
    *(BYTE *)music_mode = mode;
    if (music_upcoming) *(BYTE *)music_upcoming = mode;
}
static void __fastcall fake_play(void *object, void *unused, DWORD station, DWORD loop) {
    assert(object == fake_music && loop == 1 && *(BYTE *)music_mode == 0);
    audio_station = station; audio_starts++; audio_on = 1;
}
static void __fastcall fake_stop(void *object, void *unused) {
    assert(object == fake_music);
    audio_stops++; audio_on = 0;
}
static void __fastcall fake_sa_start(void *object, void *unused,
        int station, int bass, float gain, int skip) {
    assert((DWORD)object == 0x8CB6F8 && bass == 0 && gain == 0 && skip == 0);
    audio_station = station; audio_starts++; audio_on = 1;
}
static void __fastcall fake_sa_stop(void *object, void *unused, DWORD settings, DWORD paused) {
    assert((DWORD)object == 0x8CB6F8 && !settings && !paused);
    audio_stops++; audio_on = 0;
}
static unsigned char __fastcall fake_sa_query(void *object, void *unused) {
    assert((DWORD)object == 0x8CB6F8);
    return audio_on;
}

static void test_radio(void) {
    DWORD game, health, vehicle;
    for (game = 1; game <= 3; game++) {
        GTWInput.game = game;
        ZeroMemory(fake_music, sizeof(fake_music));
        ZeroMemory(fake_ped, sizeof(fake_ped));
        fake_menu = fake_pause = fake_disabled = 0;
        fake_player = (DWORD)fake_ped;
        player = (DWORD)&fake_player;
        menu = (DWORD)&fake_menu; menu_offset = 0;
        pause_a = pause_b = (DWORD)&fake_pause;
        disabled = (DWORD)&fake_disabled;
        music = (DWORD)fake_music;
        music_mode = music + 2;
        music_upcoming = game == 2 ? music + 3 : 0;
        fake_music[0] = 1;
        *(BYTE *)music_mode = 1;
        if (music_upcoming) *(BYTE *)music_upcoming = 1;
        change_music = (DWORD)fake_mode;
        play_music = (DWORD)fake_play;
        stop_music = (DWORD)fake_stop;
        sa_radio_start = (DWORD)fake_sa_start;
        sa_radio_stop = (DWORD)fake_sa_stop;
        sa_radio_query = (DWORD)fake_sa_query;
        sa_radio_pause = (DWORD)fake_pause_check;
        sa_frequency = (DWORD)fake_frequency;
        health = game == 1 ? 0x540 : game == 2 ? 0x354 : 0x2C0;
        vehicle = game == 1 ? 0x46D : game == 2 ? 0x3AC : 0x314;
        *(float *)(fake_ped + health) = 100;
        radio_owned = audio_starts = audio_stops = audio_on = 0;
        GTWRadio.ready = 1;
        GTWRadio.enabled = 0;
        GTWRadio.heartbeat = GetTickCount();
        GTWRadio.station = 0;
        radio_update();
        assert(!audio_starts);
        GTWRadio.enabled = 1;
        radio_update(); radio_update();
        assert(audio_starts == 1 && radio_owned && GTWRadio.playing);
        assert(audio_station == (game == 1 ? 1 : 0));
        if (game == 1) {
            audio_pauses = audio_frequencies = 0;
            *(WORD *)(fake_music + 0x64) = 37;
            fake_music[5] = 1;
            radio_check_pause(fake_music, 0);
            assert(audio_frequencies == 1 && !audio_pauses && !fake_music[5]);
            fake_pause = 1;
            radio_check_pause(fake_music, 0);
            assert(audio_frequencies == 1 && audio_pauses == 1);
            fake_pause = 0;
            radio_check_pause(fake_music, 0);
            assert(audio_frequencies == 2 && audio_pauses == 1);
            GTWRadio.heartbeat -= 2000;
            radio_check_pause(fake_music, 0);
            assert(audio_frequencies == 2 && audio_pauses == 2);
            GTWRadio.heartbeat = GetTickCount();
        }
        GTWRadio.station = 4;
        radio_update(); radio_update();
        assert(audio_starts == 2 && audio_station == (game == 1 ? 5 : 4));
        fake_pause = 1;
        radio_update();
        assert(audio_starts == 2 && !audio_stops);
        fake_pause = 0;
        GTWRadio.heartbeat -= 2000;
        radio_update(); radio_update();
        assert(audio_stops == 1 && !radio_owned && !GTWRadio.playing);
        GTWRadio.heartbeat = GetTickCount();
        radio_update();
        assert(audio_starts == 3);
        fake_ped[vehicle] = 1;
        radio_update();
        assert(audio_stops == 2 && !GTWRadio.playing);
        fake_ped[vehicle] = 0;
        radio_update();
        *(float *)(fake_ped + health) = 0;
        radio_update();
        assert(audio_stops == 3);
        *(float *)(fake_ped + health) = 100;
        radio_update();
        GTWRadio.enabled = 0;
        radio_update();
        assert(audio_stops == 4);
        if (game != 1) {
            *(BYTE *)music_mode = 2;
            GTWRadio.enabled = 1;
            radio_update();
            assert(!radio_owned && !GTWRadio.playing && *(BYTE *)music_mode == 2);
        }
    }
    puts("Native on-foot radio ABI, switching, lease and ownership checks passed.");
}

static void test_mouse_pulses_do_not_repeat_or_accumulate(void) {
    int rates[] = {30, 60, 144};
    int r, frame;
    for (r = 0; r < 3; r++) {
        float movement[2] = {900, -900}, total_x = 0, total_y = 0;
        for (frame = 0; frame < rates[r]; frame++) {
            /* Deliberately retain the prior game's mouse state each frame. */
            LONG dx = frame == 1 ? 10 : frame == 7 ? -4 : 0;
            LONG dy = frame == 2 ? -3 : frame == 8 ? 1 : 0;
            apply_mouse(movement, dx, dy);
            total_x += movement[0];
            total_y += movement[1];
        }
        assert(total_x == 6 && total_y == -2);
        assert(movement[0] == 0 && movement[1] == 0);
        apply_mouse(movement, 5, -5);
        apply_mouse(movement, 2001, -2001);
        assert(movement[0] == 0 && movement[1] == 0);
    }
}

static int display_calls;
static unsigned char display_mode;
static unsigned char __cdecl fake_display_query(void) {
    display_calls++;
    return display_mode;
}

static void test_early_display_query(void) {
    DWORD engine = 0;
    rw_instance = (DWORD)&engine;
    display_query = (DWORD)fake_display_query;
    assert(display_exclusive() == 0 && display_calls == 0);
    engine = 1;
    display_mode = 1;
    assert(display_exclusive() == 1 && display_calls == 1);
    display_mode = 0;
    assert(display_exclusive() == 0 && display_calls == 2);
    engine = 0;
    assert(display_exclusive() == 0 && display_calls == 2);
}
static unsigned char __cdecl fake_line(Vector *a, Vector *b, void *out, void **entity,
        int buildings, int vehicles, int peds, int objects, int dummies,
        int see_through, int camera_ignore, int shoot_through) {
    Vector point = {a->x, a->y, 0}, normal = {0, 0, 1};
    assert(buildings == 1 && peds == 0 && objects == 1 && dummies == 1);
    assert(see_through == 0 && camera_ignore == 0 && shoot_through == 0);
    *(Vector *)out = point;
    *(Vector *)((BYTE *)out + 16) = normal;
    *entity = NULL;
    calls++;
    return 1;
}

static unsigned char __cdecl fake_iii_line(Vector *a, Vector *b, void *out, void **entity,
        int buildings, int vehicles, int peds, int objects, int dummies,
        int see_through, int camera_ignore) {
    return fake_line(a,b,out,entity,buildings,vehicles,peds,objects,dummies,
                     see_through,camera_ignore,0);
}

static unsigned char __cdecl fake_water(float x, float y, float z, float *level, int a, int b) {
    assert(a == 0 && b == 0);
    *level = 1;
    return 1;
}

static unsigned char __cdecl fake_vc_water(float x, float y, float z, float *level) {
    *level = 1;
    return 1;
}

static void setup(DWORD game) {
    DWORD i;
    ZeroMemory(&GTWTerrain, sizeof(GTWTerrain));
    GTWTerrain.protocol = 1;
    terrain_init(game);
    line_address = (DWORD)(game == 3 ? fake_iii_line : fake_line);
    water_address = game == 1 ? (DWORD)fake_water : game == 2 ? (DWORD)fake_vc_water : 0;
    active_request = 0;
    calls = 0;
    GTWTerrain.count = 17;
    GTWTerrain.heartbeat = GetTickCount();
    for (i = 0; i < GTWTerrain.count; i++) {
        GTWTerrain.rays[i].from.z = 1;
        GTWTerrain.rays[i].to.z = -1;
        GTWTerrain.rays[i].flags = 2;
    }
    InterlockedExchange(&GTWTerrain.request, 1);
}

int main(void) {
    test_stream_guard();
    test_radio();
    test_mouse_pulses_do_not_repeat_or_accumulate();
    test_early_display_query();
    DWORD game;
    for (game = 1; game <= 3; game++) {
        setup(game);
        terrain_update(0);
        assert(calls == 0);
        terrain_update(1);
        assert(calls == 12 && GTWTerrain.complete == 0);
        assert(GTWTerrain.rays[0].hit == 0); /* No partial results published. */
        terrain_update(1);
        assert(calls == 17 && GTWTerrain.complete == 1);
        assert(GTWTerrain.rays[0].hit == 1);
        assert(GTWTerrain.rays[0].normal.z == 1);
        assert(GTWTerrain.rays[0].wet == (game != 3));
        terrain_update(1);
        assert(calls == 17);
    }
    setup(1);
    GTWTerrain.count = 65;
    terrain_update(1);
    assert(calls == 0);
    setup(1);
    GTWTerrain.heartbeat -= 2000;
    terrain_update(1);
    assert(calls == 0);
    setup(1);
    GTWTerrain.count = 1;
    GTWTerrain.rays[0].to.x = 10000;
    terrain_update(1);
    assert(calls == 0 && GTWTerrain.complete == 1);
    puts("Native terrain ABI, water signatures, batch budget and mailbox checks passed.");
    return 0;
}
