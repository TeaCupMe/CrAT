cmake_minimum_required(VERSION 3.25)
project(crat_f411 NONE)
find_program(ARMCC arm-none-eabi-gcc REQUIRED)
find_program(OBJCOPY arm-none-eabi-objcopy REQUIRED)
find_program(HOSTCC NAMES gcc clang cc REQUIRED)
set(source "${CMAKE_CURRENT_SOURCE_DIR}")
set(out "${CMAKE_CURRENT_BINARY_DIR}")
set(warnings -std=c11 -Wall -Wextra -Werror)
# Let each native tool resolve its own DLLs when multiple GCC distributions coexist.
get_filename_component(host_bin "${HOSTCC}" DIRECTORY)
set(variants reference partial fake empty selftest)
foreach(name IN LISTS variants)
  string(TOUPPER "${name}" mode)
  add_custom_command(
    OUTPUT "${out}/${name}.bin" "${out}/${name}.elf"
    BYPRODUCTS "${out}/${name}.map"
    COMMAND "${ARMCC}" ${warnings} -mcpu=cortex-m4 -mthumb -mfloat-abi=soft
      -ffreestanding -nostdlib -Os -ffunction-sections -fdata-sections -DVARIANT=${mode}
      -T stm32f411.ld -Wl,--gc-sections,--build-id=none "-Wl,-Map=${out}/${name}.map"
      startup.S main.c protocol.c -o "${out}/${name}.elf"
    COMMAND "${OBJCOPY}" -O binary "${out}/${name}.elf" "${out}/${name}.bin"
    WORKING_DIRECTORY "${source}"
    DEPENDS startup.S stm32f411.ld main.c protocol.c protocol.h
    VERBATIM)
  add_custom_command(
    OUTPUT "${out}/test-${name}.exe"
    COMMAND "${CMAKE_COMMAND}" -E env --modify "PATH=path_list_prepend:${host_bin}"
      "${HOSTCC}" ${warnings} -DVARIANT=${mode} test_protocol.c protocol.c
      -o "${out}/test-${name}.exe"
    WORKING_DIRECTORY "${source}"
    DEPENDS test_protocol.c protocol.h protocol.c
    VERBATIM)
  add_custom_target(check-${name}
    COMMAND "${CMAKE_COMMAND}" -E env --modify "PATH=path_list_prepend:${host_bin}"
      "${out}/test-${name}.exe"
    DEPENDS "${out}/test-${name}.exe" "${out}/${name}.bin"
    VERBATIM)
  list(APPEND checks check-${name})
endforeach()

add_custom_target(check ALL
  COMMAND "${CMAKE_COMMAND}" "-Dvariants=${variants}" -P "${source}/verify.cmake"
  DEPENDS ${checks} VERBATIM)
add_custom_target(verify-baseline
  COMMAND "${CMAKE_COMMAND}" -E compare_files --ignore-eol "${out}/SHA256SUMS" "${source}/SHA256SUMS"
  DEPENDS check VERBATIM)

# Exact diagnostic image used for the PA1 / BCM27 bench trial. Its startup
# and calibrated UART divider are independent of the five teaching variants.
add_custom_command(
  OUTPUT "${out}/bench.bin" "${out}/bench.elf"
  COMMAND "${ARMCC}" -mcpu=cortex-m4 -mthumb -mfloat-abi=soft -Os -std=gnu11
    -Wall -Wextra -Werror -ffreestanding -nostdlib -Wl,--build-id=none
    -T bench.ld bench.c -o "${out}/bench.elf"
  COMMAND "${OBJCOPY}" -O binary "${out}/bench.elf" "${out}/bench.bin"
  WORKING_DIRECTORY "${source}/bench"
  DEPENDS bench/bench.c bench/bench.ld
  VERBATIM)
add_custom_target(verify-bench
  COMMAND "${CMAKE_COMMAND}" -E compare_files "${out}/bench.bin" "${source}/bench/bench.bin"
  DEPENDS "${out}/bench.bin" VERBATIM)
add_dependencies(verify-baseline verify-bench)
