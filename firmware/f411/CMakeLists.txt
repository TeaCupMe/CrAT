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
function(add_firmware variant name out)
  string(TOUPPER "${variant}" mode)
  add_custom_command(
    OUTPUT "${out}/${name}.bin" "${out}/${name}.elf"
    BYPRODUCTS "${out}/${name}.map"
    COMMAND "${ARMCC}" ${warnings} -mcpu=cortex-m4 -mthumb -mfloat-abi=soft
      -ffreestanding -nostdlib -Os -ffunction-sections -fdata-sections -DVARIANT=${mode} ${ARGN}
      -T stm32f411.ld -Wl,--gc-sections,--build-id=none "-Wl,-Map=${out}/${name}.map"
      startup.S main.c protocol.c -o "${out}/${name}.elf"
    COMMAND "${OBJCOPY}" -O binary "${out}/${name}.elf" "${out}/${name}.bin"
    WORKING_DIRECTORY "${source}"
    DEPENDS startup.S stm32f411.ld main.c protocol.c protocol.h
    VERBATIM)
  add_custom_command(
    OUTPUT "${out}/test-${name}.exe"
    COMMAND "${CMAKE_COMMAND}" -E env --modify "PATH=path_list_prepend:${host_bin}"
      "${HOSTCC}" ${warnings} -DVARIANT=${mode} ${ARGN} test_protocol.c protocol.c
      -o "${out}/test-${name}.exe"
    WORKING_DIRECTORY "${source}"
    DEPENDS test_protocol.c protocol.h protocol.c
    VERBATIM)
  add_custom_target(check-${name}
    COMMAND "${CMAKE_COMMAND}" -E env --modify "PATH=path_list_prepend:${host_bin}"
      "${out}/test-${name}.exe"
    DEPENDS "${out}/test-${name}.exe" "${out}/${name}.bin"
    VERBATIM)
endfunction()

# Explicitly requested only. Keep both the file names and the manifest
# distinct from stock images used by the H2 baseline verifier.
set(trial "pa1-brr136")
set(trial_dir "${out}/${trial}")
foreach(name IN LISTS variants)
  add_firmware("${name}" "${name}" "${out}")
  list(APPEND checks check-${name})
  add_firmware("${name}" "${trial}-${name}" "${trial_dir}" -DPA1_BRR136=1)
  list(APPEND trial_checks check-${trial}-${name})
  list(APPEND trial_variants "${trial}-${name}")
endforeach()

add_custom_target(check-${trial}
  COMMAND "${CMAKE_COMMAND}" "-Dvariants=${trial_variants}" -P "${source}/verify.cmake"
  WORKING_DIRECTORY "${trial_dir}"
  DEPENDS ${trial_checks} VERBATIM)
add_custom_target(verify-${trial}
  COMMAND "${CMAKE_COMMAND}" -E compare_files --ignore-eol
    "${trial_dir}/SHA256SUMS" "${source}/${trial}/SHA256SUMS"
  DEPENDS check-${trial} VERBATIM)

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
