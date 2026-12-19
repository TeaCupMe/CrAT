.syntax unified
.cpu cortex-m4
.thumb

.section .vectors, "a", %progbits
.word _stack, Reset_Handler
.rept 5
    .word Fault
.endr
.word 0, 0, 0, 0
.word Fault, Fault, 0, Fault, Fault
/* External IRQ slots 0 through SPI5 (85). This firmware uses polling. */
.rept 86
    .word Fault
.endr

.section .text.Reset_Handler, "ax", %progbits
.global Reset_Handler
.type Reset_Handler, %function
.thumb_func
Reset_Handler:
    ldr r0, =0xe000ed08
    ldr r1, =0x08000000
    str r1, [r0]
    dsb
    isb
    ldr r0, =_data_load
    ldr r1, =_data_start
    ldr r2, =_data_end
1:  cmp r1, r2
    bhs 2f
    ldr r3, [r0], #4
    str r3, [r1], #4
    b 1b
2:  ldr r1, =_bss_start
    ldr r2, =_bss_end
    movs r3, #0
3:  cmp r1, r2
    bhs 4f
    str r3, [r1], #4
    b 3b
4:  bl main
.size Reset_Handler, .-Reset_Handler

.type Fault, %function
.thumb_func
Fault:
    b Fault
.size Fault, .-Fault
