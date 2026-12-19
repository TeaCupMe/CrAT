/* STM32F411CE, reset clock HSI 16 MHz. No external crystal or runtime. */
#include <stdint.h>

#define REG(addr) (*(volatile uint32_t *)(addr))
#define RCC_AHB1ENR REG(0x40023830u)
#define RCC_APB2ENR REG(0x40023844u)
#define MODER       REG(0x40020000u)
#define PUPDR       REG(0x4002000cu)
#define ODR         REG(0x40020014u)
#define BSRR        REG(0x40020018u)
#define AFRH        REG(0x40020024u)
#define SR          REG(0x40011000u)
#define DR          REG(0x40011004u)
#define BRR         REG(0x40011008u)
#define CR1         REG(0x4001100cu)
#define PA1         (1u << 1)

typedef void (*handler)(void);
extern uint32_t stack_top;
static void reset(void);
static void fault(void) {
    BSRR = PA1 << 16;
    for (;;) {}
}

__attribute__((section(".vectors"),used))
static const handler vectors[128] = {
    (handler)&stack_top, reset, [2 ... 127] = fault,
};

/* Last 32 receive events for SWD diagnostics. Upper half = SR, lower = data. */
static volatile uint32_t rx_log[33] __attribute__((section(".trace")));

static void reply(const char *s) {
    while (*s) {
        while (!(SR & (1u << 7))) {}
        DR = (unsigned char)*s++;
    }
}

static void command(const char *s, unsigned n) {
    if (n == 2 && s[0]=='O' && s[1]=='N') {
        BSRR = PA1;
        reply("OK\r\n");
    } else if (n == 3 && s[0]=='O' && s[1]=='F' && s[2]=='F') {
        BSRR = PA1 << 16;
        reply("OK\r\n");
    } else if (n == 6 && s[0]=='S' && s[1]=='T' && s[2]=='A' &&
               s[3]=='T' && s[4]=='U' && s[5]=='S') {
        reply((ODR & PA1) ? "ON\r\n" : "OFF\r\n");
    } else {
        reply("ERROR\r\n");
    }
}

static void reset(void) {
    RCC_AHB1ENR |= 1u;
    RCC_APB2ENR |= 1u << 4;
    (void)RCC_APB2ENR;
    /* Only PA1 (push-pull, initially low) and PA9/10 (AF7). Keep SWD. */
    BSRR = PA1 << 16;
    AFRH = (AFRH & ~0xff0u) | 0x770u;
    PUPDR = (PUPDR & ~(3u << 20)) | (1u << 20);
    MODER = (MODER & ~((3u << 2) | (15u << 18))) | (1u << 2) | (10u << 18);
    /* Bench-specific HSI/CP2102 trim at 115200. BRR 133..138 passed on
       this pair. Nominal 139 gave noise flags on back-to-back frames. */
    BRR = 136u;
    for (unsigned i = 0; i < 33; i++) rx_log[i] = 0;
    CR1 = (1u << 13) | (1u << 3) | (1u << 2);
    char line[7]; /* STATUS plus CR */
    unsigned len = 0, bad = 0, prev_cr = 0;
    for (;;) {
        uint32_t flags = SR;
        if (!(flags & 0x2fu)) continue;
        const char c = (char)DR; /* SR then DR clears receive errors */
        rx_log[1 + (rx_log[0] & 31)] = (flags << 16) | (unsigned char)c;
        rx_log[0]++;
        if (flags & 15u) bad = 1;
        if (!(flags & (1u << 5))) continue;
        if (prev_cr && c == '\n') {
            if (bad) reply("ERROR\r\n");
            else command(line, len - 1);
            len = bad = prev_cr = 0;
        } else {
            prev_cr = (c == '\r');
            if (len < sizeof line) line[len++] = c;
            else bad = 1;
        }
    }
}
