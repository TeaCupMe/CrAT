#include "protocol.h"

static bool matches(const struct device *state, const char *command) {
    unsigned i = 0;
    while (command[i]) {
        if (i >= state->used || state->line[i] != command[i])
            return false;
        ++i;
    }
    return i == state->used;
}

static const char *dispatch(struct device *state) {
    if (VARIANT == EMPTY)
        return 0;
    if (state->invalid)
        return VARIANT == PARTIAL ? 0 : "ERROR\r\n";
    if (VARIANT == SELFTEST) {
        if (matches(state, "PING"))
            return "SELFTEST\r\n";
        if (PA1_BRR136) {
            if (matches(state, "HIGH") || matches(state, "LOW") || matches(state, "STOP")) {
                state->on = matches(state, "HIGH");
                return "OK\r\n";
            }
            return "ERROR\r\n";
        }
        if (matches(state, "MIRROR") || matches(state, "STOP")) {
            state->mirror = matches(state, "MIRROR");
            return "OK\r\n";
        }
        return "ERROR\r\n";
    }
    if (matches(state, "ON") || matches(state, "OFF")) {
        state->on = matches(state, "ON");
        return "OK\r\n";
    }
    if (matches(state, "STATUS"))
        return state->on ? "ON\r\n" : "OFF\r\n";
    return VARIANT == PARTIAL ? 0 : "ERROR\r\n";
}

void reject_line(struct device *state) {
    state->invalid = true;
    state->previous_cr = false;
}

const char *accept_byte(struct device *state, uint8_t byte) {
    if (byte == '\n' && state->previous_cr) {
        if (!state->invalid)
            --state->used;  /* remove the CR */
        const char *reply = dispatch(state);
        state->previous_cr = false;
        state->invalid = false;
        state->used = 0;
        return reply;
    }
    state->previous_cr = byte == '\r';
    if (state->used == sizeof(state->line))
        state->invalid = true;
    else
        state->line[state->used++] = (char)byte;
    return 0;
}
