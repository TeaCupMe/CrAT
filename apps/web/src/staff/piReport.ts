// This projection is the only interface between an untrusted local file and
// the view. No paths, device identities, products, serials or raw errors leave it.
const roleNames = { probe: "J-Link", serial: "CP2102 · UART", gpio: "GPIO" };
type Role = keyof typeof roleNames;
const roles = Object.keys(roleNames) as Role[];
const jlink = {
  matched: "Дескриптор J-Link совпал с картой",
  not_requested: "Сверка дескриптора не запрашивалась",
  skipped: "Сверка дескриптора пропущена",
  descriptor_mismatch: "Дескриптор J-Link отличается от карты",
  changed: "Устройство изменилось во время проверки",
};
const deps = ["JLinkExe", "libjlinkarm", "libusb", "libgpiod", "pyserial"];
const library: Record<string, string> = {
  arm64_elf: "Формат ELF AArch64", missing: "Не найдено", unavailable: "Нет доступа",
  not_regular: "Нужен обычный файл", not_executable: "Нет права запуска",
  incompatible_elf: "Несовместимый формат ELF",
};
const causes: Record<string, string> = {
  unsupported_os: "Запустите диагностику под Linux на Raspberry Pi.",
  privileged_user: "Запуск от root запрещён. Используйте учётную запись crat-runner.",
  service_account_unverified: "Не удалось подтвердить учётную запись crat-runner.",
  host_model: "Проверьте модель хоста. Ожидается Raspberry Pi 3 Model B.",
  host_architecture: "Требуются AArch64 и 64-разрядный Python.",
  host_os: "Ожидается Ubuntu 24.04.", python_version: "Требуется Python 3.12.",
  inventory_unavailable: "Не удалось прочитать сведения об оборудовании.",
  inventory_reported_problems: "Инвентаризация выявила проблемы.",
  inventory_reported_warnings: "Инвентаризация содержит предупреждения.",
  bench_snapshot_required: "Нужен полный снимок стенда.",
  partial_gpio_inventory: "Получены неполные сведения о GPIO.",
  diagnostic_timeout: "Истекло время диагностики.", invalid_timeout: "Задайте время от 1 до 60 секунд.",
  invalid_map: "Проверьте файл карты.", invalid_profile: "Проверьте профиль стенда.",
  invalid_scenario: "Проверьте сценарий.", instrument_set_mismatch: "Состав приборов не совпадает с профилем.",
  channel_not_observable: "Выбранный канал отсутствует в карте наблюдения.",
};
const issues: Record<string, string> = {
  missing: "Прибор не обнаружен.", ambiguous: "Несколько кандидатов. Проверьте подключения.",
  binding_mismatch: "Сверьте порт и модель с картой подключения.", driver_missing: "Не найден драйвер cp210x.",
  tty_unresolved: "Не удалось однозначно определить последовательный порт.",
  wrong_tty_node: "Последовательный порт отличается от ожидаемого.",
  wrong_usb_node: "Путь программатора отличается от ожидаемого.",
  descriptor_mismatch: jlink.descriptor_mismatch, changed: jlink.changed,
  access_denied: "Нет доступа. Проверьте права учётной записи crat-runner.",
  access_unavailable: "Устройство недоступно для чтения и записи.", access_unchecked: "Права не проверены.",
  address_unavailable: "Не удалось определить адрес устройства.", node_mismatch: "Узел не соответствует устройству.",
  node_unavailable: "Узел устройства недоступен.", invalid_node: "Неверный тип узла устройства.",
  inventory_conflict: "Сведения инвентаризации противоречат друг другу.",
  profile_mismatch: "Запись карты не соответствует профилю.",
  controller_unresolved: "Контроллер GPIO не определён.", controller_missing: "Контроллер GPIO не найден.",
  metadata_unavailable: "Не удалось прочитать параметры контроллера.",
  possible_controller_inaccessible: "Один из возможных контроллеров недоступен.",
  gpio_info_unavailable: "Данные GPIO недоступны.", gpio_info_unchecked: "Параметры GPIO не проверены.",
  gpio_info_inconsistent: "Сведения о GPIO противоречат друг другу.",
  gpio_candidates_inconsistent: "Список контроллеров GPIO изменился.",
  channel_not_observable: causes.channel_not_observable!,
};

function requireValue(value: unknown): asserts value {
  if (!value) throw Error("Недопустимый отчёт диагностики Raspberry Pi");
}
function record(value: unknown): Record<string, unknown> {
  requireValue(value && typeof value === "object" && !Array.isArray(value));
  return value as Record<string, unknown>;
}
function strings(value: unknown): string[] {
  requireValue(Array.isArray(value) && value.length <= 256 && value.every((v) => typeof v === "string"));
  return value;
}
function known(map: Record<string, string>, key: string) {
  return Object.hasOwn(map, key) ? map[key] : undefined;
}
function explain(code: string) {
  if (known(causes, code)) return causes[code]!;
  if (/^gpiochip\d+_access_denied$/.test(code)) return "Часть контроллеров GPIO недоступна.";
  for (const role of roles) {
    if (!code.startsWith(role + "_")) continue;
    const detail = known(issues, code.slice(role.length + 1));
    if (detail) return roleNames[role] + " · " + detail;
  }
  for (const key of deps) {
    if (!code.startsWith(key + "_")) continue;
    const detail = known(library, code.slice(key.length + 1));
    if (detail) return key + " · " + detail;
  }
  return "Неизвестный код диагностики. Проверьте исходный отчёт на Raspberry Pi.";
}

function hostInfo(host: Record<string, unknown>) {
  if (!Object.keys(host).length) return { complete: false, fields: [] };
  const model = typeof host.model === "string" && /^Raspberry Pi 3 Model B( Rev [0-9]\.[0-9])?$/.test(host.model);
  const ubuntu = Array.isArray(host.os) && host.os.length === 2 && host.os[0] === "ubuntu" && host.os[1] === "24.04";
  const python = typeof host.python === "string" && /^3\.12\.\d{1,3}$/.test(host.python);
  const arch = host.machine === "aarch64" && host.bits === 64;
  const complete = model && ubuntu && arch && python && host.service_account === true;
  return { complete, fields: [
    model ? "Raspberry Pi 3 Model B" : "Модель не подтверждена",
    ubuntu ? "Ubuntu 24.04" : "ОС не подтверждена",
    arch ? "AArch64 · 64 бита" : "Архитектура не подтверждена",
    python ? "Python 3.12" : "Python 3.12 не подтверждён",
    host.service_account === true ? "Пользователь crat-runner" : "Учётная запись не подтверждена",
  ] };
}

function instrument(role: Role, raw: unknown) {
  const item = record(raw);
  const codes = strings(item.issues);
  requireValue(item.status === (codes.length ? "excluded" : "candidate"));
  const channels = strings(item.channels).filter((name) => /^(BCM([0-9]|[1-4][0-9]|5[0-3])|SWD|NRST|USART[1-8])$/.test(name));
  return {
    name: roleNames[role], candidate: !codes.length, channels,
    issues: codes.map((code) => known(issues, code) ?? "Неизвестная причина исключения."),
  };
}

export function piReport(input: unknown) {
  const data = record(input);
  requireValue(data.schema === "crat.runner.pi-diagnostics/1" && data.admission === "requires_engineer"
    && data.dut_verified === false && typeof data.ok === "boolean");
  const verification = data.jlink_verification;
  requireValue(typeof verification === "string" && known(jlink, verification));
  const host = hostInfo(record(data.host));
  const dependencies = record(data.dependencies);
  const devices = record(data.instruments);
  const problems = strings(data.problems);
  const warnings = strings(data.warnings);
  const instruments = roles.filter((role) => Object.hasOwn(devices, role)).map((role) => instrument(role, devices[role]));
  const matched = data.snapshot_matches;
  requireValue(matched === undefined || typeof matched === "boolean");
  const libraries = deps.filter((name) => Object.hasOwn(dependencies, name)).map((name) => {
    const value = dependencies[name];
    requireValue(typeof value === "string");
    const status = name === "pyserial" && /^\d{1,2}(\.\d{1,3}){1,3}$/.test(value)
      ? "Установлен" : known(library, value) ?? "Не удалось проверить";
    return { name, status };
  });
  if (data.ok) {
    requireValue(!problems.length && !warnings.length && matched && instruments.length === roles.length
      && instruments.every((item) => item.candidate) && host.complete
      && deps.slice(0, 3).every((name) => dependencies[name] === "arm64_elf")
      && (verification === "matched" || verification === "not_requested"));
  } else requireValue(problems.length || matched === false);
  return {
    ok: data.ok, host: host.fields, libraries, instruments, matched, verification: jlink[verification as keyof typeof jlink],
    problems: [...new Set(problems.map(explain))], warnings: [...new Set(warnings.map(explain))],
  };
}

export async function readPiReport(file: Blob) {
  requireValue(file.size > 0 && file.size <= 1024 * 1024);
  const text = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
  return piReport(JSON.parse(text));
}
