MEMORY {
  FLASH (rx) : ORIGIN = 0x08000000, LENGTH = 64K
  RAM (rwx) : ORIGIN = 0x20000000, LENGTH = 128K
}
stack_top = ORIGIN(RAM) + LENGTH(RAM);
SECTIONS {
  .vectors : { KEEP(*(.vectors)) } > FLASH
  .text : { *(.text*) *(.rodata*) . = ALIGN(4); } > FLASH
  .trace (NOLOAD) : { *(.trace) } > RAM
  .data : { *(.data*) *(.bss*) *(COMMON) } > RAM
  ASSERT(SIZEOF(.data) == 0, "This startup requires no initialized data or BSS")
  ASSERT(SIZEOF(.vectors) == 512, "Bad vector table")
  /DISCARD/ : { *(.ARM.exidx*) *(.ARM.extab*) *(.comment) *(.note*) }
}
