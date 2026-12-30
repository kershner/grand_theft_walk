/* Shared one-shot vehicle explosion selection. */
#define EXPLODE_CAP 5
#define EXPLODE_RADIUS 100.0f

typedef struct {
    volatile LONG pending;
    volatile DWORD issued;
    float x, y, z;
} ExplodeRequest;

typedef struct {
    uintptr_t car[EXPLODE_CAP];
    float distance[EXPLODE_CAP];
} ExplodeTargets;

static void explode_consider(ExplodeTargets *targets, uintptr_t car,
                             float x, float y, float z)
{
    float distance = x * x + y * y + z * z;
    int i, j;
    if (!car || !(distance <= EXPLODE_RADIUS * EXPLODE_RADIUS)) return;
    for (i = 0; i < EXPLODE_CAP; i++)
        if (targets->car[i] == car) return;
    for (i = 0; i < EXPLODE_CAP; i++) {
        if (!targets->car[i] || distance < targets->distance[i]) {
            for (j = EXPLODE_CAP - 1; j > i; j--) {
                targets->car[j] = targets->car[j - 1];
                targets->distance[j] = targets->distance[j - 1];
            }
            targets->car[i] = car;
            targets->distance[i] = distance;
            return;
        }
    }
}

static BOOL explode_requested(ExplodeRequest *request, DWORD now)
{
    return request->pending && InterlockedExchange(&request->pending, 0) &&
           now - request->issued < 1000;
}

/* Search points for engines that expose nearest-vehicle queries. All results
   are still checked against the radius around the player. */
#define EXPLODE_AXIS_PROBE (EXPLODE_RADIUS * .60f)
#define EXPLODE_DIAGONAL_PROBE (EXPLODE_RADIUS * .44f)
#define EXPLODE_PROBES { \
    {0, 0}, {EXPLODE_AXIS_PROBE, 0}, {-EXPLODE_AXIS_PROBE, 0}, \
    {0, EXPLODE_AXIS_PROBE}, {0, -EXPLODE_AXIS_PROBE}, \
    {EXPLODE_DIAGONAL_PROBE, EXPLODE_DIAGONAL_PROBE}, \
    {-EXPLODE_DIAGONAL_PROBE, EXPLODE_DIAGONAL_PROBE}, \
    {EXPLODE_DIAGONAL_PROBE, -EXPLODE_DIAGONAL_PROBE}, \
    {-EXPLODE_DIAGONAL_PROBE, -EXPLODE_DIAGONAL_PROBE} \
}
