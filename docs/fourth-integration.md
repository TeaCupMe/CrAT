# Четвёртая параллельная сборка CrAT

`integration/v0.4.0` в ветке `codex/wave4` объединяет [третью сборку](third-integration.md),
медиапак из [PR №4](https://github.com/TeaCupMe/CrAT/pull/4) и первые изменения
для [BlackPill STM32F411CEU6](blackpill-f411.md). Тег `media/v0.1.0` отмечает
исходную поставку медиапака в `main`. Для испытаний используйте интеграционный тег.

На каждом тестовом хосте выполните из корня чистой рабочей копии.

```sh
git fetch origin --tags
git switch --detach integration/v0.4.0
```

## Домашний сервер

Сначала сверьте [условия запуска и обновления](../deploy/README.md). Для существующей
установки сохраните согласованные резервные копии обеих БД, томов `moodle-data`
и `crat-artifacts`, ключей и `deploy/.env`. Сохраните прежнее имя проекта Compose.
Скрипт оставляет существующий файл окружения на месте.

```sh
cd deploy
sh setup.sh
docker compose config --quiet
docker compose build
docker compose up -d --no-build
docker compose ps -a
sh check.sh
```

1. Через VPN на `10.8.0.12:9898` проверяются панель, шесть файлов из `media/web/`,
   API, БД и том прошивок. На `10.8.0.12:9899` проверяется вход в Moodle.
2. В [панели](https://crat.crtech.space) проверьте логотипы и значки в обеих темах.
   В деморежиме откройте «Сценарии», измените черновик BluePill, выберите
   «Пример BlackPill», затем «Блоки» и «Экспорт YAML». Ожидается
   `uart_gpio_control_f411.yaml`. Вернитесь к черновику и проверьте свои правки.
   Пример BlackPill доступен локально без публикации на сервере.
3. Проверьте [вход в Moodle](https://moodle.crtech.space). Передача попыток и оценок
   проверяется отдельно в [CLI-прототипе K4](../integrations/moodle/README.md).
   Домашние сайты пока работают раздельно. Используйте только тестовые данные.

## Раннер

Для пассивной проверки Raspberry Pi с J-Link и CP2102 в ранее обнаруженных портах
достаточно Python 3. При изменении разводки сначала повторите инвентаризацию без
`--expect-usb` и сравните фактические порты с [описанием стенда](base-bench.md).

```sh
python3 tools/bench_inventory.py --usb-access --expect-usb 1-1.5 1-1.4
```

Для виртуального прогона на машине с uv плата и USB-приборы не требуются.

```sh
uv sync --locked --all-packages
profile=examples/profiles/blackpill_basic.yaml
scenario=examples/scenarios/uart_gpio_control_f411.yaml
uv run --locked python -m tools.check_dut "$profile" "$scenario"
uv run --locked crat-runner run-virtual "$scenario" --profile "$profile" --firmware reference > f411-run.json
uv run --locked crat-analyze "$scenario" f411-run.json > f411-analysis.json
uv run --locked crat-grade examples/rubrics/uart_gpio_points.yaml f411-analysis.json --maximum 100
```

Ожидаются пять тестов, 28 метрик и `grade.value` со значением `100.00`.
Повторите последние три команды с `--firmware partial` вместо `--firmware reference`
для результата `85.00`. [Подробности прогона](execution.md).

Команда `tools.check_dut` принимает также `--firmware путь.bin` для проверки
векторов локального файла и `--expect-usb 1-1.5 1-1.4` для сверки USB на Pi.
Даже при успехе сохраняются `dut_verified=false` и `admission=requires_engineer`.
Пока не подтверждены ревизия PCB, разводка и допуск H1, физическая прошивка
и испытания на реальной плате остаются отдельным этапом.

## Точки интеграции

| Направления | Что вошло |
| --- | --- |
| D1, V1, O1 | Панель читает [единый каталог](../media/README.md). CI проверяет расположение файлов и состав MANIFEST. Образ web содержит только используемые ресурсы. |
| S2, S3, D2 | Сервер сохраняет платформу исходной сдачи и проверяет векторы. CLI Moodle сверяет размер и целостность файла при повторе. PostgreSQL блокирует совместимую попытку в транзакции. Подключение выбора к HTTP-выдаче назначения ещё предстоит. |
| H1, L1, K7 | Проектный профиль, проверка перед запуском, сравнение ожидаемого и моделируемого DUT, совместимость ранее опубликованных сценариев BluePill. |

Для проверки исходного кода после [настройки окружения](development.md)
выполните `corepack pnpm run check` и `corepack pnpm run contracts:verify`.
