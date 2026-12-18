# Локальная разработка CrAT

В корне проекта находятся два рабочих пространства. uv объединяет приложения Python и общие библиотеки, pnpm управляет веб-приложением и Pyright. Для базовых проверок достаточно локальной машины с Git, uv и Node.js с Corepack. При первой установке нужен доступ к реестрам пакетов. Для [интеграционных тестов хранилища](storage.md#проверка-на-временном-postgresql) нужен PostgreSQL. Docker, Moodle, VPN и физический стенд для локальных проверок не требуются.

## Чистая установка

Используйте Node.js из [файла версии](../.node-version) и uv 0.12.23, как в CI. Версия Python указана в [файле интерпретатора](../.python-version), pnpm — в поле `packageManager` [корневого проекта](../package.json). Corepack запускает закреплённый pnpm без изменения системных команд.

Все команды выполняются из корня репозитория в PowerShell или Bash.

```sh
uv --version
node --version
corepack --version
uv sync --locked --all-packages
corepack pnpm install --frozen-lockfile
corepack pnpm run check
```

uv создаёт `.venv` и при необходимости загружает Python. Активировать окружение вручную не требуется. Обе установки сверяют описания пакетов с [uv.lock](../uv.lock) и [pnpm-lock.yaml](../pnpm-lock.yaml). После изменения зависимостей обновляйте соответствующий файл фиксации вместе с манифестом.

## Локальный запуск

В первом терминале запустите API.

```sh
corepack pnpm dev:api
```

Во втором запустите веб-приложение.

```sh
corepack pnpm dev:web
```

Для [входа сотрудников через S1](staff-session.md) нужен HTTPS. Корневая страница открывает [макеты U1](staff-ui.md#проверка-макетов-u1). Для проверки реального соединения перейдите к [проверке API](http://127.0.0.1:5173/#health). Ожидается сообщение «API отвечает». Vite передаёт запросы `/api` локальному серверу на порту 8000. [Состояние процесса](http://127.0.0.1:8000/api/v1/system/health) возвращает `{"service":"crat-api","status":"ok"}`. Доступна [страница OpenAPI](http://127.0.0.1:8000/docs). Если API недоступен, проверьте первый терминал и нажмите «Проверить снова». Для остановки используйте Ctrl+C в обоих терминалах.

Оба процесса разработки слушают только loopback. На сервере и для обмена с раннером действуют [требования HTTPS](security.md#сеть-и-секреты). Проверка доступности и [список версий](http://127.0.0.1:8000/api/v1/system/versions) работают без подключения к БД и устройствам. Формат ответов описан в [K1](rest.md).

Проверить установленную команду раннера без оборудования можно отдельно.

```sh
uv run --no-sync crat-runner --version
uv run --no-sync crat-runner virtual --profile examples/profiles/bluepill_basic.yaml --case normal
uv run --no-sync crat-runner run-virtual examples/scenarios/uart_gpio_control.yaml --profile examples/profiles/bluepill_basic.yaml
```

Проверить [соответствие профиля требованиям лабораторной](hardware-profile.md#статическая-проверка-c3) можно без подключения к стенду.

```sh
uv run --locked crat-check-hardware examples/profiles/bluepill_basic.yaml examples/requirements/uart_gpio_control.yaml
```

Для [разбора сценария и проверки совместимости](dsl.md#проверка-сценария) требования можно вывести непосредственно из YAML.

```sh
uv run --locked crat-check-scenario examples/scenarios/uart_gpio_control.yaml --profile examples/profiles/bluepill_basic.yaml
```

## Проверки C1–C5, E1–E4, M1–M2, U1 и K1–K8

| Команда после установки | Что проверяет |
| --- | --- |
| `uv run --no-sync python -m pytest tests/integration/test_runner_protocol.py tests/integration/test_contracts.py` | [Протокол раннера](runner-api.md), примеры данных и OpenAPI без подключения стенда |
| `uv run --no-sync python -m pytest -v packages/contracts/tests/test_codec.py tests/integration/test_bundle.py` | [Комплект K3](measurement-bundle.md), двоичный формат, передача блоками и повторный расчёт шести оценок |
| `uv run --no-sync python -m pytest -q tests/integration/test_ipc.py` | [K7](runner-ipc.md), отдельные процессы с виртуальными драйверами, тайм-ауты, восстановление и журнал K3 |
| `corepack pnpm --filter @crat/web test` | [Клиент K5](staff-api.md) и веб-тесты |
| `uv run --no-sync python -m pytest -q tests/integration/test_moodle_protocol.py tests/integration/test_contracts.py` | [K4](moodle-api.md), привязка, попытки и подтверждения |
| `php integrations/moodle/probe/test_delivery.php` | Решения плагина по ревизиям без развёртывания Moodle. [Полный тест M2](../integrations/moodle/README.md) запускается отдельно |
| `corepack pnpm contracts:check` | Совпадение JSON Schema, OpenAPI и типов TypeScript с результатом генерации и сверка с эталоном v1 |
| `corepack pnpm run contracts:verify` | [K8](compatibility.md), полный обмен на тестовых данных с PHP CLI и временной PostgreSQL, включая проверку несовместимых изменений |
| `corepack pnpm run check:python` | Формат Ruff, линтинг, строгий Pyright, pytest, сборка четырёх Python-пакетов из исходных архивов |
| `corepack pnpm run check:web` | Строгий TypeScript, Vitest, production-сборка Vite |
| `corepack pnpm run check` | Сверку контрактов, затем проверки Python и веб-приложения. Без `CRAT_TEST_DATABASE_URL` пропускаются тесты PostgreSQL, без PHP CLI пропускается обмен с PHP |
| `uv run --locked python tools/test_postgres.py --all` | Полный pytest с отдельным временным PostgreSQL, включая [проверку очереди K6](jobs.md#проверка). Путь к утилитам можно передать через [параметр --bin](storage.md#проверка-на-временном-postgresql) |

После изменения [контрактов](contracts.md) выполните `corepack pnpm contracts:generate` и проверьте изменения сгенерированных файлов.

Python-артефакты появляются в `dist/`, веб-сборка — в `apps/web/dist/`. [GitHub Actions](../.github/workflows/ci.yml) запускает установку с фиксированными зависимостями и те же группы проверок на Ubuntu и Windows при push, pull request и ручном запуске. Отдельное задание K8 на Ubuntu использует PostgreSQL 17 и PHP CLI. В CI не нужны ключи интеграции и доступ к лаборатории.

## Границы каркаса

- `apps/server` — FastAPI, проверка доступности процесса, [миграции и хранилище](storage.md), [анализ сохранённых измерений](analysis.md) командой `crat-analyze` и [расчёт оценки](evaluation.md) командой `crat-grade`.
- `apps/runner` — команда `crat-runner` с `--help`, `--version`, [диагностикой стенда](virtual-bench.md) и [запуском сценария](execution.md) без подключения оборудования.
- `apps/web` — диагностическая страница React и запрос через прокси Vite.
- `packages/contracts` — общие модели Pydantic, схемы документов и каталог OpenAPI.
- `packages/scenario` — каталог платформ, разбор YAML-сценариев и профилей, проверка связей и требований к оборудованию. Сценарий первой лабораторной выполняет раннер.
- Каталоги драйверов, плагина Moodle, прошивок и развёртывания содержат ориентиры для [следующих задач](backlog.md).
