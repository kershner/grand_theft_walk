/* Execute the exact camera thunk in an isolated x86 process, never a game.
   The test supplies fake player/vector functions at the pinned module RVAs. */
#include <windows.h>
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <math.h>

typedef struct { float x, y, z; } Vector;
static BYTE ped[0x800];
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
    assert(fread(module + 0x3B6310, 1, 200, file) > 0);
    fclose(file);
    module[0x6B430] = 0xB8; /* mov eax, fake player; ret */
    *(DWORD *)(module + 0x6B431) = (DWORD)ped;
    module[0x6B435] = 0xC3;
    memcpy(module + 0x1F010, copy, sizeof(copy));
    memcpy(module + 0x1000, caller, sizeof(caller));
    relative_call(module + 0x100F, (DWORD)(module + 0x3B6310));
    camera = (void *)(module + 0x1000);
    *(DWORD *)(ped + 0x14) = (DWORD)matrix;
    matrix[1] = 1; matrix[4] = -1; matrix[10] = 1; /* rotated upright basis */
    matrix[12] = 123; matrix[13] = -456; matrix[14] = 50;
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
    puts("Camera ABI, animated head isolation, and fallback checks passed.");
    return 0;
}
