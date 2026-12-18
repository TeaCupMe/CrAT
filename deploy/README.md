# Домашний сервер CrAT и Moodle за nginx на VPS

Тестовая конфигурация для Ubuntu, Docker Engine и Docker Compose v2.
На VPS остаются nginx и сертификаты. HTTPS завершается на VPS. До
домашнего сервера трафик идёт по VPN через HTTP.

| Внешний адрес | Адрес в VPN | Что доступно |
| --- | --- | --- |
| https://crat.crtech.space | 10.8.0.12:9898 | Панель с демоданными K5, редактор YAML и блоков |
| https://crat.crtech.space/api/v1/system/health | 10.8.0.12:9898 | Настоящий FastAPI с сеансами и лабораториями |
| https://moodle.crtech.space | 10.8.0.12:9899 | Отдельный Moodle 5.3.2, PHP 8.4, Apache и cron |

Это окружение для испытаний. Веб-панель использует макет данных.
Кнопка «Войти в деморежим» не проверяет пароль в CrAT. Прототип
`local_cratprobe` предназначен только для CLI и в веб-образ не входит.
Автоматическая доставка работ из LMS, Worker, Scheduler и раннер на
Raspberry Pi пока не подключены. Не загружайте реальные студенческие работы.

Базовые образы закреплены по digest. При обновлении сверяйте теги Node.js и
Python с `.node-version` и `.python-version`, обновляйте digest и проверяйте
сборку перед развёртыванием. Проверка `check.sh` сверяет домены, опубликованные
адреса и порты с настройками контейнеров.

## Перед запуском

1. Проверьте адрес на домашнем сервере через `ip -br addr` и свободные порты
   через `ss -ltn`. Для публикации Docker адрес `10.8.0.12` должен уже
   принадлежать интерфейсу на этом сервере. После перезагрузки сначала
   поднимите VPN, затем контейнеры. Перед каждым запуском проверяйте адрес
   через `sh setup.sh`. Запрещён адрес `0.0.0.0`. При `docker compose up`
   сервис `vpn-check` проверяет адрес перед запуском `web` и `moodle`.
   Не отключайте зависимости при запуске этих сервисов.
2. Ограничьте порты 9898 и 9899 адресом VPS внутри VPN. Проверяйте правила
   маршрутизации Docker и фильтрацию пересылаемых пакетов. Обычного UFW
   может оказаться недостаточно. См. [документацию Docker](https://docs.docker.com/engine/network/firewall-iptables/).
3. На время испытаний ограничьте доступ к обоим доменам на VPS, например
   списком разрешённых IP. Сохраните имеющиеся настройки TLS и проверьте
   [заголовки nginx](#настройки-nginx-на-vps). Используйте чистую установку,
   не подключайте базы или файлы рабочей LMS.
4. Нужны Git, curl, OpenSSL, доступ к репозиторию CrAT, Docker Hub, PyPI, GitHub и
   реестрам пакетов. Проверьте `docker compose version` и `docker info`.
   Используйте учётную запись с доступом к Docker. В Compose проект называется
   `crat-home`. Убедитесь, что такого проекта и его томов ещё нет.

## Первый запуск на домашнем сервере

В новой папке репозитория из корня выполните команды ниже. Не используйте
`sudo` для отдельных шагов вперемешку с обычным пользователем.

```bash
cd deploy
sh setup.sh
docker compose config --quiet
docker compose build
docker compose up -d --no-build
docker compose ps -a
sh check.sh
```

Скрипт создаёт закрытый файл `.env` со случайными паролями. До первого
`up` при необходимости измените в нём `MOODLE_ADMIN_EMAIL` на действующий адрес.
Повторный запуск оставляет файл на месте. Для существующей установки без `CRAT_CURSOR_KEY` добавьте в `.env` отдельную строку с этим именем и результатом `openssl rand -hex 32`. Иначе после перезапуска API придётся начать обход страниц заново. Сохраните его отдельно в защищённой
копии. Не выкладывайте файл, вывод `docker compose config` без `--quiet`
или полный `docker inspect`. Администраторы Docker имеют доступ к секретам.
Создание нового файла поверх существующих томов не меняет пароли PostgreSQL.

При первом запуске создаются две БД с отдельными ролями, выполняются
миграции CrAT и CLI-установка Moodle с флагом `--agree-license`.
Перед запуском ознакомьтесь с [лицензией Moodle](https://moodledev.io/general/license).
Первичная установка занимает несколько минут. Состояние `Exited (0)` для
`vpn-check`, `migrate` и `moodle-init` означает успешное завершение одноразовых
задач. При ошибке проверьте `docker compose logs --tail 80 vpn-check migrate moodle-init`.
При частично созданной базе сначала выясните причину сбоя. Тома автоматически
не очищаются. До запуска установщика создаётся отметка `.crat-installing`
в томе `moodle-data`. Она снимается только после успешного выхода CLI
и проверки БД. При прерывании восстановите согласованные копии базы и
`moodle-data` либо повторите тестовую установку на новых пустых томах.
Не удаляйте отметку для принудительного запуска. Для прежних установок
проверяются завершение настройки ролей и наличие активного администратора
из списка `siteadmins`. Изменение логина администратора допустимо.

Для регрессионной проверки на тестовой установке выполните из `deploy`
`docker compose run --rm --no-deps -T moodle-init php < test-moodle-state.php`.
Проверка имитирует незавершённую установку, переименование и блокировку
администратора в отдельной схеме PostgreSQL, затем откатывает транзакцию.

### Вход и проверка

Для Moodle логин `admin`. Прочтите начальный пароль только в приватном терминале
через `grep '^MOODLE_ADMIN_PASSWORD=' .env`, смените его при первом входе и
настройте адреса поддержки, отправку почты и часовой пояс. Пароль в файле
после смены уже не используется установленной LMS. Создание администратора
API CrAT выполняется отдельно, один раз, с интерактивным вводом другого пароля.

```bash
docker compose exec api python -m crat_server.sessions create admin "Администратор" --bootstrap
docker compose exec api crat-db current
curl -fsS https://crat.crtech.space/api/v1/system/health
curl -fsS https://crat.crtech.space/api/v1/staff/session -o /dev/null
curl -fsSL https://moodle.crtech.space/login/index.php -o /dev/null
```

Ожидаются миграция `0005_attempts` и ответ health с `status=ok`.
Откройте оба домена. В CrAT выберите «Сценарии» → «Блоки».
В Moodle проверьте вход и журнал выполнения планировщика. Для диагностики
из VPS без DNS и TLS используйте

```bash
curl -fsS -H 'Host: crat.crtech.space' http://10.8.0.12:9898/api/v1/system/health
curl -sSI -H 'Host: moodle.crtech.space' -H 'X-Forwarded-Proto: https' http://10.8.0.12:9899/login/index.php
```

## Настройки nginx на VPS

Сверьте соответствующие `location /` в существующих HTTPS-блоках каждого
домена. Заголовки задаются на доверенной границе. Входящие значения
X-Forwarded-For от клиента не используются. Moodle настроена на внешний HTTPS
через `sslproxy`, с сохранением исходного Host и корнем сайта `public/`.

```nginx
# crat.crtech.space
location / {
    proxy_pass http://10.8.0.12:9898;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto https;
}

# moodle.crtech.space, в его отдельном server
location / {
    proxy_pass http://10.8.0.12:9899;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto https;
    client_max_body_size 72m;
    proxy_read_timeout 180s;
}
```

Если меняли конфигурацию, выполните на VPS `sudo nginx -t && sudo systemctl reload nginx`.
При 502 проверьте адрес интерфейса VPN и ответы из VPS. Цикл
перенаправлений обычно требует проверки Host и внешнего URL Moodle.

## Данные и остановка

`docker compose stop` останавливает сервисы. Для повторного запуска используйте
`sh setup.sh && docker compose up -d --no-build`. Сохраняйте обе базы и том `moodle-data`
вместе с конфигурацией и секретами. Не применяйте `down -v` к этой установке.
Переход на другую версию Moodle требует отдельной процедуры обновления,
проверки совместимости и резервной копии. Установщик не обновляет существующую LMS.

Подробности приведены в [требованиях Moodle](https://moodledev.io/general/releases/5.3),
[описании прокси nginx](https://nginx.org/en/docs/http/ngx_http_proxy_module.html),
[плане эксплуатации](../docs/operations.md) и [инструкции локальной сборки](../docs/first-integration.md).
