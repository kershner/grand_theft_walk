#ifndef GTW_RADIO_H
#define GTW_RADIO_H

/* Shared GTWRadio export, matching the classic bridge and core/radio.py. */
typedef struct {
    uint32_t protocol, game, ready;
    volatile uint32_t enabled, heartbeat, station, playing, frames;
} RadioState;

typedef char RadioSizeMustBe32[sizeof(RadioState) == 32 ? 1 : -1];

/* Optional localized track label export used by the GTA IV and V bridges. */
typedef struct {
    volatile LONG sequence;
    uint32_t station, updated;
    char label[256];
} RadioTrack;

static void radio_publish_track(RadioTrack *track, uint32_t station, uint32_t now, const char *label)
{
    InterlockedIncrement(&track->sequence);
    track->station = station;
    track->updated = now;
    track->label[0] = 0;
    if (label && strcmp(label, "NULL"))
        strncpy(track->label, label, sizeof(track->label) - 1);
    InterlockedIncrement(&track->sequence);
}

static int radio_lease_active(const RadioState *radio, uint32_t now)
{
    return radio->enabled && now - radio->heartbeat < 1500;
}

#endif
