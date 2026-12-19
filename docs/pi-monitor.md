# Как проверить приборы Raspberry Pi через CrAT

С `integration/v0.15.0` можно видеть в панели подключение и отключение
J-Link и CP2102, наличие контроллера GPIO и проблемы с доступом. Сервер
отделяет наблюдателя от виртуального раннера и не выдаёт ему заданий.
Наблюдатель не открывает UART, не запускает J-Link Commander, не запрашивает
линии GPIO и не меняет состояние BlackPill.

## 1. Подготовьте лабораторию на домашнем сервере

Обновите [сервер и панель](fifteenth-integration.md) вместе. В каталоге
`deploy` повторите публикацию примера, даже если уже работали с 0.14.
Подставьте UUID учётной записи преподавателя CrAT.

```sh
docker compose exec api python -m crat_server.home_exchange network UUID_ПРЕПОДАВАТЕЛЯ
```

Команда добавит в материалы лаборатории «BlackPill · STM32F411CEU6 · PA1 → BCM27».
Повторная команда с неизменившимся примером сохраняет версию.
Старые задания, регистрации и личные материалы не изменяются.
Управлять наблюдением может инженер или администратор лаборатории.
Если администратор ещё не назначен, используйте существующую учётную запись
первичного администратора CrAT и [порядок назначения](eighth-integration.md).

## 2. Подготовьте Pi 3B с Ubuntu 24.04 arm64

Из доверенной копии проекта на Pi установите или обновите
[пакет раннера](network-runner.md#установка-службы-на-ubuntu-2404)
до той же версии. Для наблюдения регистрировать виртуальный стенд не нужно.
Существующая служба `crat-runner.service` по-прежнему изолирована от устройств.
Если наблюдатель уже работает, перед сменой версии остановите
`crat-monitor.service`. Сохраните его каталог состояния и локальную карту.

Сверьте `python3 tools/bench_inventory.py --usb-access --expect-usb 1-1.5 1-1.4`
и `python3 tools/bench_inventory.py --host-only --gpio-info` с фактической
топологией. Для [проверенного комплекта](blackpill-f411.md) карта
[blackpill-pa1-pi3.json](../examples/bench/blackpill-pa1-pi3.json) задаёт

| Прибор | Ожидаемая привязка |
| --- | --- |
| J-Link | USB `1-1.5`, `1366:0105` |
| CP2102 | USB `1-1.4`, `10c4:ea60`, драйвер `cp210x` |
| GPIO | Контроллер `pinctrl-bcm2835`, 54 линии, PA1 по профилю наблюдается на BCM27 |

Порт TTY определяется заново. По совпадению модели и USB-порта нельзя отличить
замену прибора. Наличие GPIO не подтверждает фактическую проводку.

## 3. Настройте отдельную службу наблюдения

На первой установке создайте отдельную системную учётную запись, без
дополнительных групп, с собственным каталогом состояния. Команды выполняются
из корня репозитория. Если эта учётная запись уже создана для монитора,
сохраните её и каталог. Не используйте каталог виртуального раннера.

```sh
sudo useradd --system --user-group --no-create-home --home-dir /var/lib/crat-monitor --shell /usr/sbin/nologin crat-monitor
sudo install -d -o crat-monitor -g crat-monitor -m 0700 /var/lib/crat-monitor
sudo install -d -o root -g root -m 0755 /etc/crat-runner
sudo install -o root -g crat-monitor -m 0640 examples/bench/blackpill-pa1-pi3.json /etc/crat-runner/pi3-map.json
```

Если USB-порты отличаются, исправьте в локальной карте `probe.port` и
`serial.port` через `sudoedit /etc/crat-runner/pi3-map.json`.
Установите [файл службы](../deploy/runner/crat-monitor.service).
В нём разрешено чтение метаданных контроллера `/dev/gpiochip0`.
Если на вашем Pi контроллер BCM2835 имеет другой номер, укажите его
вместо `gpiochip0` в правиле `DeviceAllow` перед запуском.
[Политика systemd](https://manpages.ubuntu.com/manpages/noble/man5/systemd.resource-control.5.html)
дополнительно ограничивает доступ к устройствам. Обычные права Linux
продолжают действовать.

```sh
sudo install -o root -g root -m 0644 deploy/runner/crat-monitor.service /etc/systemd/system/crat-monitor.service
sudo systemd-analyze verify /etc/systemd/system/crat-monitor.service
sudo systemctl daemon-reload
```

## 4. Зарегистрируйте один раз

В [панели сотрудника](https://crat.crtech.space/#staff) выберите сетевую
лабораторию BlackPill. Откройте «Стенды» → «Raspberry Pi» → «Добавить наблюдение».
Выберите профиль PA1. Подготовьте команду на Pi, нажмите «Выдать ключ наблюдения»
и введите одноразовый ключ в скрытом запросе терминала. Не вставляйте
его в аргументы команд, журналы и отчёты.

```sh
sudo -u crat-monitor -- /opt/crat-runner/current/venv/bin/crat-runner register-monitor-pi \
  --origin https://crat.crtech.space --state /var/lib/crat-monitor
```

Успешная регистрация печатает UUID. Секрет остаётся в закрытом
`/var/lib/crat-monitor/monitor-identity.json`. При повторном запуске
используйте сохранённый каталог. Порядок [отзыва](runner-api.md) общий
для регистрации по UUID, после отзыва создайте новую регистрацию.

## 5. Проверьте передачу статусов

```sh
sudo systemctl enable --now crat-monitor.service
sudo systemctl is-active crat-monitor.service
sudo journalctl -u crat-monitor.service -n 12 --no-pager
```

Нажмите «Показать приборы». Панель обновляет данные раз в 30 секунд.
Отсутствующий CP2102 должен дать `MISSING`, даже если у J-Link есть
собственный `ttyACM0`. При выключенной службе через 60 секунд без отчётов
статус станет `OFFLINE`. Для проверки смены состояния USB используйте
отдельный сеанс без подключённого DUT и без других программ, работающих
с приборами.

У отдельной учётной записи без прав на узлы ожидаем `INACCESSIBLE`
для подключённых устройств. Это позволяет отличить отказ доступа от
отсутствия адаптера. Выдавать разрешение на передачу по UART или SWD
ради мониторинга не требуется. Статус `DETECTED` подтверждает только
совпадение метаданных и проверку прав на узел. Монитор не проверяет
пригодность реального сигнала, целостность прошивки или питание DUT.
Описание [всех статусов и разового запуска](network-runner.md).

Для остановки без потери регистрации выполните
`sudo systemctl disable --now crat-monitor.service`.
Не запускайте второй экземпляр с тем же каталогом.
