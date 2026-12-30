#ifndef GTW_RADIO_H
#define GTW_RADIO_H

/* Shared GTWRadio export, matching the classic bridge and core/radio.py. */
typedef struct {
    uint32_t protocol, game, ready;
    volatile uint32_t enabled, heartbeat, station, playing, frames;
} RadioState;

typedef char RadioSizeMustBe32[sizeof(RadioState) == 32 ? 1 : -1];

static int radio_lease_active(const RadioState *radio, uint32_t now)
{
    return radio->enabled && now - radio->heartbeat < 1500;
}

#endif
