/* Native test for the very same per-variant parser and output policy as the ARM build. */
#include "protocol.h"
#include <assert.h>
#include <stddef.h>
#include <string.h>

static struct device dut;

static void check(const char *request, const char *response, unsigned pa1) {
    for (; *request; ++request) {
        const char *reply = accept_byte(&dut, (uint8_t)*request);
        if (request[1] || !response)
            assert(!reply);
        else
            assert(reply && strcmp(reply, response) == 0);
    }
    assert(outputs(&dut, 0) == pa1);
}

int main(void) {
    assert(!outputs(&dut, 0));
    if (VARIANT == SELFTEST && PA1_BRR136) {
        const unsigned high = 1u << 1;
        check("PING\r\n", "SELFTEST\r\n", 0);
        check("ON\r\n", "ERROR\r\n", 0);
        check("MIRROR\r\n", "ERROR\r\n", 0);
        check("HIGH\r", NULL, 0);
        check("\n", "OK\r\n", high);
        check("HIGH\r\n", "OK\r\n", high);
        check("PING\r\n", "SELFTEST\r\n", high);
        check("MIRROR\r\n", "ERROR\r\n", high);
        for (unsigned i = 0; i < 16; ++i)
            assert(!dut.mirror && outputs(&dut, i) == high);
        check("LOW\r\n", "OK\r\n", 0);
        reject_line(&dut);
        check("HIGH\r\n", "ERROR\r\n", 0);
        check("HIGH\r\n", "OK\r\n", high);
        check("STOP\r\n", "OK\r\n", 0);
        check("STOP\r\n", "OK\r\n", 0);
    } else if (VARIANT == SELFTEST) {
        check("ON\r\n", "ERROR\r\n", 0);
        check("PING\r\n", "SELFTEST\r\n", 0);
        assert(!dut.mirror && !outputs(&dut, 15));
        check("MIRROR\r\n", "OK\r\n", 0);
        for (unsigned i = 0; i < 16; ++i)
            assert(outputs(&dut, 0xff00u | i) == i * 16);
        check("STOP\r\n", "OK\r\n", 0);
        assert(!dut.mirror && !outputs(&dut, 15));
    } else if (VARIANT == EMPTY) {
        check("ON\r\nOFF\r\nSTATUS\r\nBAD\r\n", NULL, 0);
    } else {
        unsigned high = VARIANT == FAKE ? 0 : (1u << 1);
        const char *error = VARIANT == PARTIAL ? NULL : "ERROR\r\n";
        check("STATUS\r\n", "OFF\r\n", 0);
        check("ON\r", NULL, 0);
        check("\n", "OK\r\n", high);
        check("ON\r\n", "OK\r\n", high);
        check("STATUS\r\n", "ON\r\n", high);
        check("BAD\r\n", error, high);
        check("OFF\r\n", "OK\r\n", 0);
        check("OFF\r\n", "OK\r\n", 0);
        check("STATUS\r\n", "OFF\r\n", 0);
        check("BAD\r\n", error, 0);
        check("\r\n", error, 0);
        check("ON\n", NULL, 0);
        check("\r\n", error, 0);
        check("ON", NULL, 0);
        assert(!accept_byte(&dut, 0));
        check("\r\n", error, 0);
        for (unsigned i = 0; i < 70000; ++i)
            assert(!accept_byte(&dut, 'x'));
        check("ON\r\n", error, 0);
        check("ON", NULL, 0);
        reject_line(&dut);
        check("\r\n", error, 0);
        check("ON\r\n", "OK\r\n", high);
    }
    return 0;
}
