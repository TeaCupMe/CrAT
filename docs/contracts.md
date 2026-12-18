# Контракты обмена CrAT

Сервер и раннер используют [общие модели Pydantic](../packages/contracts/src/crat_contracts). Из них генерируются 38 документов JSON Schema Draft 2020-12 и схемы данных для [OpenAPI 3.1](../packages/contracts/schemas/v1/openapi.json). Из OpenAPI пакет `openapi-typescript` строит [типы веб-приложения](../apps/web/src/generated/api.ts).

## Как изменить контракт

После [установки зависимостей](development.md#чистая-установка) измените модель и соответствующие тесты. В [каталоге](../apps/server/src/crat_server/catalog.py) добавьте внешний документ в `DOCUMENTS`, а внутреннее сообщение между процессами в `INTERNAL_DOCUMENTS`. Из корня выполните команды в указанном порядке.

```sh
corepack pnpm contracts:generate
corepack pnpm run check
```

Включите в изменение исходники, обновлённые примеры и сгенерированные файлы. Команда `corepack pnpm contracts:check` повторяет генерацию в памяти и завершается с ошибкой при отсутствии или расхождении ожидаемых файлов. Она ничего не перезаписывает. Затем [K8](compatibility.md) сравнивает экспорт с согласованным эталоном v1. Обе проверки входят в CI.

## Сценарий

В C4 добавлены [модель DSL](../packages/contracts/src/crat_contracts/scenario.py) и [схема сценария](../packages/contracts/schemas/v1/Scenario.schema.json). В TypeScript доступны `components["schemas"]["Scenario"]` и `components["schemas"]["Step"]`. [Проверка сценария](dsl.md#проверка-сценария) связывает данные модели с координатами YAML и формирует документ `HardwareRequirements`.

## Документы оборудования

В C3 добавлены схемы [платформы](../packages/contracts/schemas/v1/Platform.schema.json), [аппаратного профиля](../packages/contracts/schemas/v1/HardwareProfile.schema.json) и [требований](../packages/contracts/schemas/v1/HardwareRequirements.schema.json). Связи между этими документами проверяет [команда crat-check-hardware](hardware-profile.md#статическая-проверка-c3).

## Общий пример

В [примере UART и GPIO](../examples/contracts/uart-run.json) студент с внешним идентификатором `0019` сдал прошивку. Стенд уже закончил запуск, а сервер ещё оценивает попытку. Поэтому у запуска состояние `COMPLETED`, у попытки — `EVALUATING`, оценка пока отсутствует. Идентификаторы и контрольные суммы синтетические. Бинарные файлы к примеру не приложены.

| Часть примера | Схема | Содержание |
| --- | --- | --- |
| `check_version` | [CheckVersion](../packages/contracts/schemas/v1/CheckVersion.schema.json) | Опубликованные версии сценария, рубрики, требований к оборудованию и функций анализа |
| `attempt` | [Attempt](../packages/contracts/schemas/v1/Attempt.schema.json) | Экземпляр LMS, данные на момент сдачи, состояние и одна текущая ревизия оценки при наличии |
| `run` | [Run](../packages/contracts/schemas/v1/Run.schema.json) | Стенд и ровно одно основание запуска по полю `origin.type` — попытка студента, запрос сотрудника или диагностика |
| `manifest` | [ResultManifest](../packages/contracts/schemas/v1/ResultManifest.schema.json) | Фактический профиль и приборы, ссылки на бинарные объекты и измерения одного запуска |
| Элемент `manifest.measurements` | [Measurement](../packages/contracts/schemas/v1/Measurement.schema.json) | По полю `kind` выбирается `scalar`, `event`, `digital_edges`, `digital_samples`, `uart_stream` или `binary` |

Каждая часть проверяется отдельно. Внешняя обёртка объединяет данные для тестов. При передаче комплекта раннер отправит только содержимое `manifest`, а затем запрошенные блоки объектов.

```python
import json
from pathlib import Path
from crat_contracts.measurements import ResultManifest

example = json.loads(Path("examples/contracts/uart-run.json").read_text(encoding="utf-8"))
manifest = ResultManifest.model_validate(example["manifest"])
for record in manifest.measurements:
    print(record.root.kind, record.root.measurement)
```

В TypeScript можно получить тип модели и тип тела конкретного запроса из одного модуля. Пути импорта приведены для файлов в `apps/web/src`.

```ts
import type { components, operations } from "./generated/api";

type Run = components["schemas"]["Run"];
type Manifest = operations["putManifest"]["requestBody"]["content"]["application/json"];
```

[Тест Python](../tests/integration/test_contracts.py) проверяет JSON Schema, повторное чтение после сериализации Pydantic и саму OpenAPI. [Тест веб-приложения](../apps/web/src/contracts.test.ts) проверяет тот же файл через Ajv и использует сгенерированные типы. TypeScript сам по себе не проверяет ответы по сети. В [клиенте проверки доступности](../apps/web/src/health.ts) значения ответа проверяются при выполнении.

## Правила формата

- Версия формата документа `schema_version` равна `"1.0"`. Номер публикации `version` и версия формата независимы. Неизвестные поля моделей запрещены.
- Идентификаторы CrAT передаются как UUID, внешние идентификаторы LMS — строками с сохранением ведущих нулей. Оценка и максимум шкалы передаются десятичными строками. SHA-256 записывается 64 строчными шестнадцатеричными символами.
- Календарное время содержит часовой пояс. Начало и конец [измерения](measurements.md) задаются относительно часов `clock_id` в наносекундах. Счётчики и относительное время ограничены максимальным точным целым JavaScript `2^53 − 1`. В параметрах UART число стоповых битов задаётся строкой `"1"`, `"1.5"` или `"2"`.
- Pydantic дополнительно проверяет связи между полями. Например, у записи не может быть отрицательной длительности, а в комплекте должны существовать указанные прибор и бинарный объект. Проверка JSON Schema не заменяет эти проверки. Проверку наличия блоков и совпадения хешей воспроизводит модель K2.

## Общие правила K1

[Правила REST](rest.md) определяют обработку ошибок, выбор учётных данных, повтор команд, страницы и версии. [Пример](../examples/contracts/rest.json) сверяется с четырьмя новыми схемами в Python и TypeScript. Следующие контракты распределены между [шестью направлениями](parallel.md).

## Обмен с раннером K2

[Контракт K2](runner-api.md) добавляет пять самостоятельных схем. Это `Heartbeat`, `Assignment`, `UploadPlan`, `RunSnapshot` и `RunFailure`. Остальные сообщения описаны в компонентах OpenAPI. [Общий пример](../examples/contracts/runner.json) читают Python и TypeScript. При переходе от проекта K1 к K2 изменены ещё не опубликованные в FastAPI модели назначения и доставки. Прогресс выделен из продления в самостоятельную команду.

## Комплект измерений K3

[Формат K3](measurement-bundle.md) использует манифест K2 и отдельный объект [JournalIndex](../packages/contracts/schemas/v1/JournalIndex.schema.json). Он связывает шаги с измерениями и сохраняет причину тайм-аута или пропуска. Двоичные объекты UART и GPIO имеют свою версию. [Пример переполнения UART](../examples/contracts/journal-index.json) проверяется в Python и TypeScript.

## Обмен с Moodle K4

[Контракт K4](moodle-api.md) добавляет семь самостоятельных схем. Это `AssignmentBinding`, `MoodleSubmission`, `LmsAttempt`, `GradeAcknowledgement`, `GradeConflict`, `DeliveryState` и `StudentReport`. [Две сдачи и три публикации](../examples/contracts/moodle.json) читают Python, PHP и TypeScript. Проектируемая операция `submitAttempt` расширяет метаданные C2 полем `binding_id`. Внутренняя `Submission` сохраняет прежнюю форму.

## Панель сотрудников K5

[Контракт K5](staff-api.md) добавляет восемь самостоятельных схем. Это `StaffSession`, `Laboratory`, `ContentDraft`, `ValidationResult`, `Bench`, `AttemptPage`, `StaffReport`, `RecalculationPreview`. Вместе с типами генерируется [таблица маршрутов](../apps/web/src/generated/staffRoutes.ts). [Макет U1](staff-ui.md#проверка-макетов-u1) и тесты используют [общие данные](../examples/contracts/staff.json).

## Взаимодействие API, Worker и Scheduler K6

[Контракт K6](jobs.md) использует две самостоятельные схемы для внутренней очереди PostgreSQL. [JobRequest](../packages/contracts/schemas/v1/JobRequest.schema.json) задаёт неизменяемые входные данные, [JobSnapshot](../packages/contracts/schemas/v1/JobSnapshot.schema.json) — состояние и право обработки. [Примеры](../examples/contracts/jobs.json) сверяются с квитанцией K2. Внешних маршрутов у этих документов нет.

## Процессы раннера K7

[Локальный протокол K7](runner-ipc.md) использует [WorkerCommand](../packages/contracts/schemas/v1/WorkerCommand.schema.json) и [WorkerEvent](../packages/contracts/schemas/v1/WorkerEvent.schema.json). [Общий пример](../examples/contracts/ipc.json) основан на назначении K2. Завершённый результат передаётся в формате K3. Обе схемы относятся к внутренним документам и исключены из OpenAPI.

## Какие маршруты доступны

FastAPI публикует в `/openapi.json` только работающие маршруты. Доступны `GET /api/v1/system/health` и `GET /api/v1/system/versions`. В статическом каталоге к ним добавлены 59 [проектируемых операций](api-data.md#группы-rest-api) с признаком `x-implementation-status: planned`. Они позволяют согласовать запросы и ответы до реализации обработчиков.

При реализации операции удалите её из `PLANNED` в экспортёре и сохраните её `operationId` в FastAPI для существующих потребителей. Экспортёр отклонит совпадение метода и пути у проектируемого и действующего маршрутов.
