/* STM32F411CEU6, direct reset into user Flash. RM0383 §§6, 7, 19. */
#include "protocol.h"

#define REG(address) (*(volatile uint32_t *)(address))
#define RCC_CR       REG(0x40023800u)
#define RCC_CFGR     REG(0x40023808u)
#define RCC_AHB1ENR  REG(0x40023830u)
#define RCC_APB2ENR  REG(0x40023844u)
#define GPIOA_MODER  REG(0x40020000u)
#define GPIOA_PUPDR  REG(0x4002000cu)
#define GPIOA_IDR    REG(0x40020010u)
#define GPIOA_BSRR   REG(0x40020018u)
#define GPIOA_AFRH   REG(0x40020024u)
#define USART1_SR    REG(0x40011000u)
#define USART1_DR    REG(0x40011004u)
#define USART1_BRR   REG(0x40011008u)
#define USART1_CR1   REG(0x4001100cu)

#define HSI_HZ 16000000u
#define BAUD 115200u
#define RX_ERRORS 15u /* ORE, NF, FE, PE */
#define RX_READY (1u << 5)
#define TX_EMPTY (1u << 7)

static struct device state;

static void init(void) {
    RCC_CR |= 1u;
    while (!(RCC_CR & 2u)) {}
    RCC_CFGR &= ~3u;              /* SYSCLK = internal HSI */
    while (RCC_CFGR & 12u) {}
    RCC_CFGR &= ~((15u << 4) | (7u << 13)); /* AHB and APB2 divide by 1 */
    RCC_AHB1ENR |= 1u;
    (void)RCC_AHB1ENR;
    RCC_APB2ENR |= 1u << 4;
    (void)RCC_APB2ENR;

    if (!MIRROR_SELFTEST) {
        GPIOA_BSRR = LAB_MASK << 16; /* LOW before enabling the output */
        GPIOA_MODER = (GPIOA_MODER & ~(3u << (2 * LAB_PIN))) | (1u << (2 * LAB_PIN));
    }
    /* PA9 TX and PA10 RX use AF7. Keep the debug pins untouched. */
    GPIOA_AFRH = (GPIOA_AFRH & ~0xff0u) | 0x770u;
    GPIOA_PUPDR = (GPIOA_PUPDR & ~(3u << 20)) | (1u << 20);
    GPIOA_MODER = (GPIOA_MODER & ~(15u << 18)) | (10u << 18);
    /* The trial divider is specific to one measured HSI / CP2102 pair. */
    USART1_BRR = PA1_BRR136 ? 136u : (HSI_HZ + BAUD / 2u) / BAUD;
    USART1_CR1 = (1u << 13) | (1u << 3) | (1u << 2); /* UE, TE, RE, 8N1 */
}

static void mirror(void) {
    uint32_t high = outputs(&state, GPIOA_IDR);
    GPIOA_BSRR = high | ((0xf0u & ~high) << 16);
}

static void apply(void) {
    if (MIRROR_SELFTEST) {
        if (state.mirror) {
            mirror();
            GPIOA_MODER = (GPIOA_MODER & ~0xff00u) | 0x5500u;
        } else {
            GPIOA_MODER &= ~0xff00u; /* release PA4..7 */
        }
    } else {
        GPIOA_BSRR = outputs(&state, 0) ? LAB_MASK : LAB_MASK << 16;
    }
}

int main(void) {
    init();
    for (;;) {
        if (MIRROR_SELFTEST && state.mirror)
            mirror();
        uint32_t status = USART1_SR;
        if (!(status & (RX_READY | RX_ERRORS)))
            continue;
        uint8_t byte = (uint8_t)USART1_DR; /* SR then DR clears receive errors */
        if (status & RX_ERRORS) {
            reject_line(&state);
            continue;
        }
        const char *reply = accept_byte(&state, byte);
        if (reply) {
            apply();
            while (*reply) {
                while (!(USART1_SR & TX_EMPTY)) {}
                USART1_DR = (uint8_t)*reply++;
            }
        }
    }
}
