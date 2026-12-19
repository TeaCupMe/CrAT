#pragma once
#include <stdbool.h>
#include <stdint.h>

#define REFERENCE 1
#define PARTIAL 2
#define FAKE 3
#define EMPTY 4
#define SELFTEST 5

/* Lab 1 on BlackPill. The eight-line engineering mirror has separate wiring. */
#define LAB_PIN 1u
#define LAB_MASK (1u << LAB_PIN)

#ifndef PA1_BRR136
#define PA1_BRR136 0
#elif PA1_BRR136 != 1
#error Select the PA1 trial explicitly or omit PA1_BRR136
#endif
#define MIRROR_SELFTEST (VARIANT == SELFTEST && !PA1_BRR136)

#if !defined(VARIANT) || VARIANT < REFERENCE || VARIANT > SELFTEST
#error Choose one firmware variant
#endif

struct device {
    char line[7];  /* longest supported command plus CR */
    unsigned used;
    bool invalid;
    bool previous_cr;
    bool on;
    bool mirror;
};

/* A non-null result is a complete reply, including CR LF. */
const char *accept_byte(struct device *state, uint8_t byte);
void reject_line(struct device *state);

static inline uint32_t outputs(const struct device *state, uint32_t inputs) {
    if (MIRROR_SELFTEST)
        return state->mirror ? (inputs & 15u) << 4 : 0;
    return VARIANT != FAKE && state->on ? LAB_MASK : 0;
}
