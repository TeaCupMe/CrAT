# Тринадцатая сборка · диагностика Raspberry Pi и просмотр измерений

В `integration/v0.13.0` появились две независимые возможности.
На Raspberry Pi можно проверить обнаружение J-Link, CP2102 и контроллера
GPIO. В панели сотрудника доступны временные диаграммы, байты UART и
экспорт записей K3. В этой версии сетевой исполнитель по-прежнему
использует `VirtualBench`. Данные физической платы в панель пока не поступают.

## Проверка Raspberry Pi 3

Оставьте BlackPill отключённой от приборов. J-Link и CP2102 должны быть
подключены к Raspberry Pi по USB. Сверьте порты командой
`python3 tools/bench_inventory.py`. Для первого запуска выполните
[установку раннера на Ubuntu](network-runner.md#установка-службы-на-ubuntu-2404).
Регистрация в CrAT для диагностики не нужна.

Для установленного раннера дождитесь окончания активных заданий.
Запомните, была ли служба запущена. В доверенной копии проекта выполните

```sh
git fetch origin --tags
git switch --detach integration/v0.13.0
sudo systemctl stop crat-runner.service
sudo /usr/bin/python3 -I deploy/runner/install.py update
sudo /usr/bin/python3 -I deploy/runner/install.py diagnose
```

Если служба работала, верните её командой `sudo systemctl start crat-runner.service`.
Запустите отдельную проверку от имени учётной записи службы. Первым
передаётся порт J-Link, вторым — CP2102. Для ранее полученного снимка
Raspberry Pi 3 Model B Rev 1.2 команда выглядит так

```sh
sudo -u crat-runner -- /opt/crat-runner/current/venv/bin/crat-runner diagnose-pi --blackpill-usb 1-1.5 1-1.4 --verify-jlink
```

- `ok=true` и `jlink_verification=matched` подтверждают соответствие
  [пассивной проверки](network-runner.md#пассивная-диагностика-raspberry-pi-без-dut).
  J-Link Commander не запускается. Поддержка конкретного МК и состояние
  SWD остаются непроверенными.
- В `problems` и `instruments` видны конкретные причины отказа.
  Отдельный вызов проверяет права учётной записи на хосте.
  Виртуальная служба сохраняет `PrivateDevices=yes`.
- `admission=requires_engineer` и `dut_verified=false` сохраняются
  даже при успехе. Команда не открывает UART, не запрашивает линии GPIO
  и не пишет во Flash.

## До первого физического прогона

| Этап | Что должно быть подтверждено |
| --- | --- |
| H1 | Ревизия PCB, фактическая схема и питание, защита, уровни, NRST, SWD, линии UART и PA5, допуск инженера по [плану BlackPill](blackpill-f411.md) |
| H2 | Идентификация F411xE, версия и настройки инструментов, смена двух [контрольных образов](firmware-f411.md#проверка-пары-для-h2) и сравнение считанного содержимого |
| H3–H5 | Изоляция, очистка, восстановление после зависания, все пять вариантов прошивки, проверка времени и потерь по реальным сигналам |
| H6–H7 | Проверка прав и привязки службы, приёмка инженером, сетевой прогон лабораторной с UART и PA5 в K3 |

Дата испытания зависит от подтверждения ревизии и готовности физического
стенда. Прохождение программных тестов не закрывает эти этапы.

## Обновление сервера с 0.12

Установка диагностики на Pi не требует изменения Moodle. Для просмотра
измерений обновите сервер и панель вместе. Дождитесь передачи результатов,
сохраните согласованные копии обеих баз, томов, включая `exchange-key`,
`runner-state`, закрытых файлов `deploy/.env` и `deploy/.exchange`.
Сохраните имя проекта Compose. Для внешнего раннера опустите
`--profile virtual` и `virtual-runner`.

```sh
git fetch origin --tags
git switch --detach integration/v0.13.0
cd deploy
sh setup.sh
docker compose --profile virtual config --quiet
docker compose build
docker compose --profile demo --profile virtual stop cron moodle virtual-runner demo-worker worker scheduler web api
docker compose --profile virtual up -d --no-build
docker compose --profile virtual ps -a
sh check.sh
```

Миграция остаётся `0021_test_runs`. Для локального курса 0.5 при необходимости
дополнительно выполните `docker compose --profile demo up -d --no-build --no-deps demo-worker`.
При чистой установке выполните [подготовку Ubuntu](../deploy/README.md)
и [регистрацию](sixth-integration.md#первый-запуск-в-docker).

## Что видно в панели

Выполните [тестовый запуск](twelfth-integration.md#первый-запуск-из-панели)
и откройте «Измерения». В журнале студенческих сдач перейдите от критерия
к связанному фрагменту. Проверьте фронты PA5, команды и ответы UART, курсоры
и наложение повторений. Для выгрузки доступны CSV, JSON и VCD.
[Руководство сотрудника](staff-session.md#измерения-gpio-и-uart)
описывает ограничения выбора. При чтении и экспорте сервер заново проверяет
право доступа. В Moodle сырые записи не отправляются.
