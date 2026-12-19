/* Only the 64 KiB lab partition is addressable by the linker. */
ENTRY(Reset_Handler)
MEMORY {
    FLASH (rx)  : ORIGIN = 0x08000000, LENGTH = 64K
    SRAM  (rwx) : ORIGIN = 0x20000000, LENGTH = 128K
}
_stack = ORIGIN(SRAM) + LENGTH(SRAM);

SECTIONS {
    .vectors : { KEEP(*(.vectors)) } > FLASH
    .text : {
        *(.text.Reset_Handler)
        *(.text*)
        *(.rodata*)
        . = ALIGN(4);
    } > FLASH
    .data : {
        _data_start = .;
        *(.data*)
        . = ALIGN(4);
        _data_end = .;
    } > SRAM AT > FLASH
    _data_load = LOADADDR(.data);
    .bss (NOLOAD) : {
        _bss_start = .;
        *(.bss*) *(COMMON)
        . = ALIGN(4);
        _bss_end = .;
    } > SRAM
    ASSERT(SIZEOF(.vectors) == 408, "Unexpected F411 vector table")
    ASSERT(_bss_end + 2048 <= _stack, "Reserve 2 KiB for stack")
}
