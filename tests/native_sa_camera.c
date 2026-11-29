/* Execute the exact camera thunk in an isolated x86 process, never a game.
   The test supplies fake player/vector functions at the pinned module RVAs. */
#include <windows.h>
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <math.h>

typedef struct { float x, y, z; } Vector;
static BYTE ped[0x800];
static BYTE clump[0x80], walk[0x40], recovery[0x40];
static DWORD links[2];
static float matrix[16], basis[12];
static BYTE *module;

static void relative_call(BYTE *site, DWORD target) {
    site[0] = 0xE8;
    *(DWORD *)(site + 1) = target - (DWORD)(site + 5);
}

int main(int argc, char **argv) {
    FILE *file;
    Vector head, eye, *result;
    Vector *(__cdecl *camera)(Vector *, Vector *, float *);
    int i;
    /* Frame layout matches the pinned ZMenu camera caller: local basis at
       EBP-0x50, ECX destination, one stack argument, constructor returns EAX. */
    BYTE caller[] = {
        0x55,0x8B,0xEC,0x83,0xEC,0x50,0x56,0x57,
        0x8D,0x7D,0xB0,0xB9,0x0C,0,0,0,0xB8,0x3F,0x3F,0x3F,0x3F,0xF3,0xAB,
        0x8B,0x4D,0x08,0x8B,0x45,0x0C,0x50,
        0xE8,0,0,0,0,
        0x8D,0x75,0xB0,0x8B,0x7D,0x10,0xB9,0x0C,0,0,0,0xF3,0xA5,
        0x5F,0x5E,0x8B,0xE5,0x5D,0xC3
    };
    BYTE copy[] = {
        0x8B,0x44,0x24,0x04,0x8B,0x10,0x89,0x11,
        0x8B,0x50,0x04,0x89,0x51,0x04,0x8B,0x50,0x08,0x89,0x51,0x08,
        0x8B,0xC1,0xC2,0x04,0
    };
    assert(argc == 2 && sizeof(void *) == 4);
    module = VirtualAlloc((void *)0x10000000, 0x400000,
                         MEM_RESERVE | MEM_COMMIT, PAGE_EXECUTE_READWRITE);
    assert(module == (void *)0x10000000);
    file = fopen(argv[1], "rb");
    assert(file);
    assert(fread(module + 0x3B6600, 1, 1024, file) > 0);
    fclose(file);
    module[0x6B430] = 0xB8; /* mov eax, fake player; ret */
    *(DWORD *)(module + 0x6B431) = (DWORD)ped;
    module[0x6B435] = 0xC3;
    memcpy(module + 0x1F010, copy, sizeof(copy));
    memcpy(module + 0x1000, caller, sizeof(caller));
    relative_call(module + 0x101E, (DWORD)(module + 0x3B6600));
    camera = (void *)(module + 0x1000);
    *(DWORD *)(ped + 0x14) = (DWORD)matrix;
    matrix[1] = 1; matrix[4] = -1; matrix[10] = 1; /* rotated upright basis */
    matrix[12] = 123; matrix[13] = -456; matrix[14] = 50;
    assert(VirtualAlloc((void *)0xB50000, 0x10000,
                        MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE) == (void *)0xB50000);
    *(DWORD *)0xB5F878 = 0x40;
    *(DWORD *)(ped + 0x18) = (DWORD)clump;
    *(DWORD *)(clump + 0x40) = (DWORD)links;
    links[0] = (DWORD)(walk + 4);
    *(DWORD *)(walk + 4) = (DWORD)links;
    *(float *)(walk + 0x18) = 1;
    *(WORD *)(walk + 0x2E) = 0x23;
    FlushInstructionCache(GetCurrentProcess(), module, 0x400000);
    for (i = 0; i < 10000; i++) {
        /* Extreme animated head motion, as in get-up and mantle sequences,
           must not move the eye or replace the stable body orientation. */
        head.x = sin(i) * 10; head.y = cos(i) * 10; head.z = i % 4;
        result = camera(&eye, &head, basis);
        assert(result == &eye);
        assert(eye.x == 123 && eye.y == -456 && fabs(eye.z - 50.8f) < .0001);
        assert(memcmp(basis, matrix + 4, 16) == 0);
        assert(memcmp(basis + 4, matrix + 8, 16) == 0);
        assert(memcmp(basis + 8, matrix, 16) == 0);
    }
    /* Walk-phase bob never gives the animated head ownership of the camera. */
    ped[0x46C] = 1;
    for (i = 0; i < 10000; i++) {
        float phase = (i % 100) * .01f;
        *(float *)(walk + 0x20) = phase;
        head.x = sin(i) * 10;
        head.y = cos(i) * 10;
        head.z = i % 4;
        memset(basis, 0x3F, sizeof(basis));
        assert(camera(&eye, &head, basis) == &eye);
        assert(eye.x == 123 && eye.y == -456);
        assert(fabs(eye.z - (50.8f + sin(phase * 4 * 3.141592653589793) * .025)) < .0001);
        assert(memcmp(basis, matrix + 4, 16) == 0);
        assert(memcmp(basis + 4, matrix + 8, 16) == 0);
        assert(memcmp(basis + 8, matrix, 16) == 0);
    }
    /* Even a residual recovery blend must keep the previous stable eye. */
    *(DWORD *)(walk + 4) = (DWORD)(recovery + 4);
    *(DWORD *)(recovery + 4) = (DWORD)links;
    *(WORD *)(recovery + 0x2C) = 215;
    *(float *)(recovery + 0x18) = .001f;
    camera(&eye, &head, basis);
    assert(eye.x == 123 && eye.y == -456 && fabs(eye.z - 50.8f) < .0001);
    /* Partial get-up overlays also suppress bob; list order is irrelevant. */
    *(WORD *)(recovery + 0x2E) = 0x10;
    camera(&eye, &head, basis);
    assert(eye.x == 123 && eye.y == -456 && fabs(eye.z - 50.8f) < .0001);
    links[0] = (DWORD)(recovery + 4);
    *(DWORD *)(recovery + 4) = (DWORD)(walk + 4);
    *(DWORD *)(walk + 4) = (DWORD)links;
    *(WORD *)(recovery + 0x2E) = 0;
    camera(&eye, &head, basis);
    assert(eye.x == 123 && eye.y == -456 && fabs(eye.z - 50.8f) < .0001);
    *(float *)(recovery + 0x18) = 0;
    *(float *)(walk + 0x20) = .125f;
    camera(&eye, &head, basis);
    assert(eye.x == 123 && eye.y == -456 && fabs(eye.z - 50.825f) < .0001);
    /* Get-up motion stays isolated through repeated blend/flag transitions. */
    for (i = 0; i < 10000; i++) {
        *(float *)(recovery + 0x18) = (i % 100 + 1) * .01f;
        *(WORD *)(recovery + 0x2E) = i % 2 ? 0x10 : 0;
        head.x = sin(i) * 10; head.y = cos(i) * 10; head.z = i % 4;
        camera(&eye, &head, basis);
        assert(eye.x == 123 && eye.y == -456 && fabs(eye.z - 50.8f) < .0001);
        assert(memcmp(basis, matrix + 4, 16) == 0);
        assert(memcmp(basis + 4, matrix + 8, 16) == 0);
        assert(memcmp(basis + 8, matrix, 16) == 0);
    }
    *(float *)(recovery + 0x18) = 0;
    /* Airborne, fading walks, other locomotion, and malformed lists anchor. */
    for (i = 0; i < 9; i++) {
        ped[0x46D] = i == 0 ? 2 : 0;
        *(float *)(walk + 0x18) = i == 1 ? .9f : 1;
        *(WORD *)(walk + 0x2C) = i == 2 ? 1 : 0;
        *(DWORD *)(walk + 4) = i == 3 ? (DWORD)(walk + 4) : (DWORD)links;
        *(WORD *)(walk + 0x2E) = i == 4 ? 0x03 : 0x23;
        *(DWORD *)0xB5F878 = i == 5 ? 0 : 0x40;
        *(DWORD *)(walk + 0x20) = i == 6 ? 0x7FC00000 :
                                   i == 7 ? 0x7F800000 :
                                   i == 8 ? 0xBF800000 : 0x3E000000;
        camera(&eye, &head, basis);
        assert(eye.x == 123 && eye.y == -456 && fabs(eye.z - 50.8f) < .0001);
    }
    /* Camera fallback must preserve the original vector-copy ABI. */
    ped[0x46D] = 1;
    assert(camera(&eye, &head, basis) == &eye);
    assert(memcmp(&eye, &head, sizeof(eye)) == 0);
    ped[0x46D] = 0;
    *(DWORD *)(ped + 0x14) = 0;
    camera(&eye, &head, basis);
    assert(memcmp(&eye, &head, sizeof(eye)) == 0);
    *(DWORD *)(module + 0x6B431) = 0;
    FlushInstructionCache(GetCurrentProcess(), module + 0x6B430, 6);
    camera(&eye, &head, basis);
    assert(memcmp(&eye, &head, sizeof(eye)) == 0);
    VirtualFree(module, 0, MEM_RELEASE);
    puts("Camera ABI, walking bob, recovery isolation, and fallback checks passed.");
    return 0;
}
