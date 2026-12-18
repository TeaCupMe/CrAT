# Виртуальный стенд CrAT

В E1 раннер выполняет один диагностический обмен по [протоколу лабораторной №1](lab-01-uart.md). Нужны Python и [установленные зависимости проекта](development.md#чистая-установка). Оборудование, сервер и БД не используются.

## Проверка из командной строки

Из корня репозитория выполните команду и при необходимости замените значение `--case`.

```sh
uv run --locked crat-runner virtual --profile examples/profiles/bluepill_basic.yaml --case normal
```

В stdout поступает JSON с признаком `virtual: true`. Запуск с `normal` должен завершиться с кодом 0. При моделировании отрицательного результата ожидается код 1. Ошибка аргументов или профиля даёт код 2 и сообщение в stderr.

| Значение `--case` | Поле `status` | Что видно в результате |
| --- | --- | --- |
| `normal` | `ok` | Ответ `4f4b0d0a` (OK с CR LF), начальный LOW, один фронт и HIGH в момент чтения |
| `silent` | `dut_timeout` | Нет ответа, интервал наблюдения полный, потерь нет |
| `lost-edge` | `incomplete` | PA5 стал HIGH, но фронт потерян. В `gpio.quality` указаны `lost_events: 1` и `complete: false` |
| `gpio-failure` | `driver_error` | Отказ чтения уровня |
| `uart-failure` | `driver_error` | Отказ передачи команды |
| `programmer-failure` | `driver_error` | Отказ записи образа до начала обмена |

После записи тестовых байтов и сброса проходит одна виртуальная секунда. Раннер подготавливает приём на USART1 и захват PA5, отправляет `ON\r\n`, читает уровень через 100 мс и завершает захват через 200 мс. Срок для последнего байта ответа — 500 мс от конца передачи. Ответ, пришедший до чтения GPIO, сохраняет исходные метки времени.

Для штатной модели переход запланирован через 2 мс от конца передачи, последний байт — через 5 мс. Эти величины задаёт [симулятор](../apps/runner/src/crat_runner/simulation.py). Измерений на физической плате команда не производит. Для [запуска всех пяти тестов из YAML](execution.md) используйте команду `run-virtual`. Команда `crat-analyze` [вычисляет метрики](analysis.md) по сохранённому отчёту.

## Использование из Python

В примере первый ответ подавлен. Уровень на PA5 изменится, приём завершится тайм-аутом. Для сравнения можно заменить параметры модели на `Simulation(lost_edges=frozenset({1}))`.

```python
import hashlib
from pathlib import Path

from crat_contracts.hardware import HardwareProfile
from crat_runner.bench import VirtualBench
from crat_runner.simulation import Simulation
from crat_scenario import load_scenario
from crat_scenario.check_hardware import read_document

lab = load_scenario(Path("examples/scenarios/uart_gpio_control.yaml"))
profile = read_document(Path("examples/profiles/bluepill_basic.yaml"), HardwareProfile)
model = Simulation(silent_commands=frozenset({1}))
with VirtualBench(profile, lab.requirements, model) as bench:
    image = b"CrAT virtual fixture"
    bench.programmer.flash(
        image, address=bench.platform.flash.start, sha256=hashlib.sha256(image).hexdigest()
    )
    bench.reset()
    bench.clock.wait_until(bench.clock.now_ns + 1_000_000_000)
    uart = bench.uart("USART1")
    uart.flush()
    reader = uart.receive(until=b"\r\n")
    capture = bench.capture("PA5")
    tx = uart.send(b"ON\r\n")
    bench.clock.wait_until(tx.end_ns + 200_000_000)
    trace = capture.stop()
    reply = reader.wait(tx.end_ns + 500_000_000)
    print(reply.status, trace.edges, trace.quality)
```

## Приборы и наблюдения

[Интерфейсы Python](../apps/runner/src/crat_runner/instruments.py) отделяют команды прибора от реализации. [Стенд](../apps/runner/src/crat_runner/bench.py) получает требования из C4, применяет правила [выбора оборудования](hardware-profile.md) и фиксирует привязки до открытия устройств. Вход в контекст проверяет обнаружение, инициализацию и диагностику выбранных приборов. При выходе раннер закрывает их в обратном порядке. Исправные GPIO прекращают воздействия, программатор удерживает виртуальное устройство в сбросе. Операции отменяются через `cancel()`.

- [GPIO](../apps/runner/src/crat_runner/virtual.py) поддерживает чтение, подачу и отключение уровня, ожидание фронта и одноканальную запись. В записи есть начальное значение, изменения и границы известных потерь. Пропуск фронта не отменяет физическое изменение уровня в модели.
- [UART](../apps/runner/src/crat_runner/virtual_uart.py) принимает байты до разделителя или заданной длины. Срок абсолютный и включительный. При тайм-ауте сохраняются поступившие байты. Можно продвинуть время и забрать запоздавшие байты через `flush()`. Вызов `inject` виртуального адаптера позволяет задать тестовые байты и сроки их появления. Переполнение буфера даёт признак неполноты.
- [Программатор](../apps/runner/src/crat_runner/virtual.py) проверяет SHA-256, адрес и размер до изменения памяти. Он очищает виртуальные Flash и ОЗУ, записывает образ и проверяет содержимое. Входные байты не исполняются. Поведение задаёт `Simulation.firmware`, независимо от содержимого образа.
- Метки времени в наносекундах относятся к `virtual.monotonic`. Часы движутся при передаче и ожиданиях, без задержек в реальном времени. Результаты используют `MeasurementSource` и `Quality` из C2. Метод `bench.hardware(profile_ref)` возвращает `RunHardware` с версиями виртуальных драйверов и выбранными каналами.

## Повторяемые сбои

`Firmware.REFERENCE` отвечает на ON, OFF, STATUS и неизвестные команды. `PARTIAL` игнорирует неизвестные команды. `FAKE` отвечает по логическому состоянию без переключения PA5. `EMPTY` игнорирует все команды. Для проверки направления GPIO `SELFTEST` зеркально передаёт уровни PA0–PA3 на PA4–PA7.

Нумерация в `silent_commands`, `lost_edges` и `Failure.occurrence` начинается с единицы. В рамках одного экземпляра стенда счётчики сохраняются между сбросами. Для точного повторения создайте новый экземпляр с теми же параметрами. Например, `Simulation(failure=Failure("serial", "send", 2))` отключит адаптер при второй передаче. Имя прибора берётся из профиля. Программное отключение доступно через `bench.devices[name].disconnect()`. После устранения сбоя вызовите `reconnect()` и заново откройте стенд для диагностики.

При отказе прибора возникает `DriverError` с именем прибора, операцией и причиной. Раннер не подменяет прибор и не трактует отказ как отсутствие реакции DUT. Виртуальные приборы предназначены для разработки. Привязки к ОС, реальная процедура восстановления и подтверждение временных характеристик относятся к H5. Синхронная дискретизация, генерация импульсов и ШИМ описаны интерфейсами, но недоступны в BluePill Basic.

[Автоматические тесты](../apps/runner/tests/test_virtual.py) проверяют протокол, смену распиновки, границы времени, опоздания, переполнения, потерю событий, отмену операций и восстановление.
