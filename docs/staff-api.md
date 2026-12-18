# API панели сотрудников · K5

[OpenAPI 3.1](../packages/contracts/schemas/v1/openapi.json) описывает 38 операций с префиксом `/api/v1/staff`. В S1 подключены первые восемь операций от `getSession` до `setMemberRoles` и `downloadFirmware`. Остальные имеют статус `planned`. Источники — [Pydantic](../packages/contracts/src/crat_contracts/staff.py) и [каталог](../apps/server/src/crat_server/catalog.py). [Клиент](../apps/web/src/staff/client.ts) использует сгенерированные [пути](../apps/web/src/generated/staffRoutes.ts) и [типы](../apps/web/src/generated/api.ts). В [макетах U1](staff-ui.md#проверка-макетов-u1) ему передана локальная [заглушка](../apps/web/src/staff/mock.ts). Автоматическое получение решений о правах по заданиям Moodle остаётся в D2.

## Проверка доступа S1

Для устойчивых курсоров списков задайте один секрет `CRAT_CURSOR_KEY` во всех процессах API, например результат `openssl rand -hex 32`. Без него процесс создаёт временный ключ. Смена ключа требует заново открыть первую страницу. Повторный вход того же сотрудника при неизменном ключе сохраняет курсор.

После [установки](development.md) укажите `CRAT_DATABASE_URL` для отдельной базы PostgreSQL. Запускайте команды с доверенной консоли. Секреты вводятся интерактивно. Первая команда создаёт основную лабораторию. Флаг `--bootstrap` даёт пользователю роль администратора этой лаборатории и право создавать другие лаборатории. Без флага сотрудник получает пустой список лабораторий до назначения роли. Сохраните UUID, которые печатает команда создания.

```sh
uv run --no-sync crat-db upgrade
uv run --no-sync python -m crat_server.sessions create admin "Администратор" --bootstrap
uv run --no-sync python -m crat_server.sessions create teacher "Преподаватель"
```

Для отзыва всех сеансов передайте UUID пользователя в `uv run --no-sync python -m crat_server.sessions revoke UUID`. Для HTTP-клиента нужен HTTPS. Локальный анонимный сеанс действует 15 минут, после входа срок составляет 8 часов. В БД сохраняются хеши Argon2id для пароля и SHA-256 для случайного идентификатора сеанса. Предел входа за минуту составляет 10 попыток на имя и 60 на IP. Изменения лабораторий и ролей попадают в `staff_audit`.

[Интеграционный тест](../tests/integration/test_postgres.py) `test_staff_http_access` использует две лаборатории и две учётные записи. Он проверяет сеансы, запреты доступа, конфликт ревизий, повтор команды, отзыв роли и отзыв сеанса. [Запуск на временном PostgreSQL](storage.md#проверка-на-временном-postgresql) не требует постоянной БД и аппаратуры. Список разрешений лаборатории задаёт верхнюю границу доступа. Для студенческих работ требуется отдельная проверка задания и прав Moodle.

## Скачивание прошивки

После `crat-db upgrade` до `0007_firmware_access` настройте тот же `CRAT_ARTIFACT_ROOT`, что и для [приёма образов](moodle-api.md#приём-через-http). Для `GET /api/v1/staff/attempts/{id}/firmware` нужны HTTPS и действующий сеанс сотрудника. В пути указывается UUID попытки CrAT. Лаборатория берётся из неизменяемой привязки задания на момент сдачи. Обязательны право `download_firmware` в этой лаборатории и свежее подтверждение из Moodle.

[Серверный код D2](../apps/server/src/crat_server/attempts.py) после проверки связанной учётной записи передаёт решение через `record_firmware_access(db, instance, staff_id, access, allowed=True)`. В `CourseAccess` входят идентификаторы связи, преподавателя, курса и задания. Отрицательное решение с `allowed=False` удаляет подтверждение. Отзыв ключа экземпляра удаляет все его подтверждения. Срок кеша составляет пять минут с момента записи и при чтении не продлевается. До подключения обмена правами D2 сервер по умолчанию закрывает доступ. Сама роль преподавателя или наличие активного токена LMS недостаточны.

Если привязка без лаборатории или нет свежего подтверждения, сервер возвращает 404. Если сотрудник состоит в лаборатории без нужного права, он получает 403. При недоступном или повреждённом образе возвращается 503. Сервер сверяет SHA-256 и размер до выдачи байтов. Для каждой выдачи в `staff_audit` сохраняются сотрудник, лаборатория, время, действие `downloadFirmware`, UUID попытки и UUID серверного объекта. [Тест на временном PostgreSQL](../tests/integration/test_postgres.py) `test_download_firmware` проверяет успешный повтор, изоляцию по заданиям, отзыв прав, истечение кеша и повреждение файла.

## Сеанс и границы доступа

1. При загрузке вызвать `getSession`. До входа сервер выдаёт анонимный сеанс с `user: null`, сроком действия и CSRF. При действующем сеансе возвращает личность и возможность создавать лаборатории. Только начальное чтение допускает отсутствие cookie.
2. Передать логин и пароль в JSON командой `loginStaff`. Для всех POST и PUT нужны cookie, `X-CSRF-Token` и UUID `Idempotency-Key` по [K1](rest.md). Вход и выход заменяют идентификатор сеанса и CSRF. После выхода возвращается анонимный сеанс. Cookie имеет атрибуты `Secure`, `HttpOnly`, `SameSite=Lax`, `Path=/`. Ответы содержат `Cache-Control: no-store`. Клиент использует один origin и хранит CSRF в памяти.
3. Получить лаборатории. В каждой свои `roles` и `permissions`. При переключении сбросить выбор, поиск и данные прежней лаборатории. Для нового назначения ролей передать ревизию 0, для изменения — текущую ревизию членства. Пустой набор отзывает роли. Перед снятием роли последнего администратора назначьте другого администратора этой лаборатории, иначе сервер вернёт `409 last_lab_admin`. Указать основание. Создание лаборатории проверяется по `can_create_laboratory`.
4. Сервер проверяет [доступ](access.md) по фактической лаборатории каждого объекта, в том числе по UUID без лаборатории в пути, при чтении операции и повторе команды. Владение UUID прав не даёт. Роль инженера и роль администратора сами по себе не открывают оценки. У преподавателя проверяются его задания и права связанной учётной записи Moodle. При чтении срок кеша прав до пяти минут. Для изменения балла и массовых операций, включая подтверждение, обязательна свежая проверка. Без подтверждения действие блокируется.
5. Для связи преподавателя выбрать интеграцию и получить краткоживущий код. Погашение кода выполняет [Moodle](moodle-api.md). Одноразовый токен стенда предназначен для [регистрации раннера](runner-api.md). Оба секрета выдаются однократно. Запрещена запись паролей, кодов, cookie и CSRF в журналы и ответы повторных команд. При потере ответа входа или выхода перечитать сеанс. При потере одноразового секрета выпустить новый с новым ключом и отозвать прежний.

## Каталог

Идентификаторы в пути имеют формат UUID. Для списков предусмотрены `limit`, `cursor` и `next_cursor`. Фильтры попыток — `assignment_id`, `status`, `search`. При смене фильтра начать с первой страницы. В таблице указаны типы JSON, кроме двух операций с файлами.

| Метод и путь | operationId | Запрос | Успех |
| --- | --- | --- | --- |
| `GET /session` | `getSession` | — | 200 `StaffSession` |
| `POST /session` | `loginStaff` | `Login` | 200 `StaffSession` |
| `POST /logout` | `logoutStaff` | — | 200 `StaffSession` |
| `GET /laboratories` | `listLaboratories` | — | 200 `LaboratoryPage` |
| `POST /laboratories` | `createLaboratory` | `CreateLaboratory` | 200 `Laboratory` |
| `PUT /laboratories/{lab}` | `renameLaboratory` | `RenameLaboratory` | 200 `Laboratory` |
| `GET /laboratories/{lab}/members` | `listMembers` | — | 200 `MemberPage` |
| `PUT /laboratories/{lab}/members/{id}` | `setMemberRoles` | `SetRoles` | 200 `Member` |
| `GET /laboratories/{lab}/content` | `listContent` | — | 200 `ContentPage` |
| `POST /laboratories/{lab}/content` | `createContent` | `CreateContent` | 200 `ContentDraft` |
| `GET /content/{id}/draft` | `getDraft` | — | 200 `ContentDraft` |
| `PUT /content/{id}/draft` | `saveDraft` | `SaveDraft` | 200 `ContentDraft` |
| `POST /content/{id}/validate` | `validateDraft` | `Revision` | 200 `ValidationResult` |
| `POST /content/{id}/versions` | `publishDraft` | `PublishDraft` | 200 `PublishedContent` |
| `GET /content/{id}/versions` | `listVersions` | — | 200 `VersionPage` |
| `GET /versions/{id}` | `getVersion` | — | 200 `PublishedContent` |
| `POST /versions/{id}/restore` | `restoreDraft` | `Revision` | 200 `ContentDraft` |
| `GET /laboratories/{lab}/benches` | `listBenches` | — | 200 `BenchPage` |
| `POST /laboratories/{lab}/benches` | `createBench` | `BenchConfig` | 200 `Bench` |
| `PUT /benches/{id}` | `updateBench` | `UpdateBench` | 200 `Bench` |
| `POST /benches/{id}/registration-tokens` | `issueRegistrationToken` | `Revision` | 200 `RegistrationToken` |
| `POST /benches/{id}/commands` | `commandBench` | `BenchCommand` | 202 `Operation` |
| `POST /laboratories/{lab}/test-runs` | `launchTest` | `TestLaunch` + файл | 202 `Operation` |
| `GET /test-runs/{id}` | `getTestRun` | — | 200 `Run` |
| `GET /laboratories/{lab}/assignments` | `listAssignments` | — | 200 `AssignmentPage` |
| `PUT /assignments/{id}/report-policy` | `setReportPolicy` | `ReportPolicy` | 200 `AssignmentCard` |
| `GET /laboratories/{lab}/attempts` | `listAttempts` | — | 200 `AttemptPage` |
| `GET /attempts/{id}/report` | `getStaffReport` | — | 200 `StaffReport` |
| `GET /recalculations/{id}` | `getRecalculation` | — | 200 `RecalculationPreview` |
| `GET /laboratories/{lab}/integrations` | `listIntegrations` | — | 200 `IntegrationPage` |
| `POST /integrations/{id}/teacher-codes` | `issueTeacherCode` | — | 200 `LinkCode` |
| `GET /attempts/{id}/firmware` | `downloadFirmware` | — | 200 `binary` |
| `GET /attempts/{id}` | `getStaffAttempt` | — | 200 `StaffAttempt` |
| `POST /attempts/{id}/extra-runs` | `requestExtraRun` | `Reason` | 202 `Operation` |
| `POST /attempts/{id}/manual-grades` | `setManualGrade` | `ManualGrade` | 200 `GradeRevision` |
| `POST /recalculations` | `previewRecalculation` | `Recalculation` | 202 `Operation` |
| `POST /recalculations/{id}/confirm` | `confirmRecalculation` | `Confirmation` | 202 `Operation` |
| `GET /operations/{id}` | `getOperation` | — | 200 `Operation` |

## Материалы и публикация

Сценарии, рубрики, конфигурации проверок, аппаратные профили и требования используют один жизненный цикл [C5](storage.md). Учитываются видимость материала и право редактирования. При копировании прочитать доступную версию и создать самостоятельный материал. Сохранение допускает незавершённый YAML. Проверка возвращает диагностику с кодом, уровнем и координатами от единицы, ревизию и совместимые стенды. Перед публикацией сервер повторяет проверку именно для указанной ревизии. Восстановление меняет черновик, публикации остаются неизменными. Переход задания на новую проверку требует отдельной привязки в Moodle. Условия принятых попыток сохраняются.

## Стенды и результаты

- Приборы и доступность проверяются отдельно от общего состояния стенда. Изменения профиля, обслуживание и восстановление учитывают занятую установку. Команда требует ревизию и причину.
- `launchTest` принимает `multipart/form-data`. Часть `metadata` содержит JSON с одним источником сценария (версия или пара из ID и ревизии черновика), одной целью (стенд или версия профиля), необязательной версией рубрики и описанием файла. Часть `firmware` содержит байты. Сервер сверяет размер и SHA-256, фиксирует снимок и проверяет совместимость. Тестовый запуск не создаёт студенческой попытки или оценки Moodle. Для него идентификатор операции используется как идентификатор тестового запуска.
- Файл студента читается отдельно по `download_firmware` с записью в аудит. Ответ — `application/octet-stream` с длиной и `X-Content-SHA256`. Клиент отклоняет повреждённые байты. Техническая ошибка не даёт нулевого балла. Дополнительный физический запуск требует основания и действует в рамках прежней попытки.
- Таблица попыток содержит одну текущую оценку завершённой работы. Детальная карточка даёт историю, отчёт раскрывает критерии и статус передачи. Для студента Moodle получает отдельную [проекцию K4](moodle-api.md). Режим `minimal` скрывает все критерии, `educational` допускает выбранные критерии, `extended` дополнительно разрешает выбранные детали. Сервер проверяет идентификаторы разрешённых полей по заданию. Сырые журналы и скрытые критерии не попадают в публичный ответ.
- После `202` опрашивать `getOperation` до завершения. Для предпросмотра прочитать `getRecalculation` по ID успешной операции. Сравнить старые и предлагаемые баллы. Недостаточные данные и ручное решение дают исключённые строки без ID оценивания. Подтвердить только выбранные ID из этого снимка. До записи проверить весь набор ревизий. Устаревшее подтверждение требует нового предпросмотра. Ручное решение требует причины и ожидаемой ревизии. Подтверждённые изменения образуют новые ревизии оценки для передачи через K4.

## Ошибки и проверка

Общий формат — [ErrorResponse](rest.md). При `401` перечитать сеанс. При `403 csrf_failed` обновить CSRF. При `403 forbidden` действие запрещено, при `404 not_found` объект отсутствует или скрыт. После `409 revision_conflict` сохранить локальный текст, запросить актуальную ревизию и предложить пользователю повторить изменения. Повтор обычной команды с тем же ключом и телом возвращает прежний результат. Изменённое тело с этим ключом даёт `409 idempotency_conflict`. Для исправленной команды использовать новый ключ.

[Пример данных](../examples/contracts/staff.json) проходит [проверки Pydantic, JSON Schema и OpenAPI](../tests/integration/test_contracts.py). [Тесты клиента](../apps/web/src/staff/client.test.ts) проверяют смену сеанса, запреты, повтор сохранения, конфликт ревизий, публикацию, фильтрацию, конкурирующее подтверждение, загрузку и скачивание файлов. Заглушка обслуживает переходы U1. Для передачи файлов тесты подставляют отдельные ответы транспорта. Полную серверную авторизацию и совместимость действующих обработчиков предстоит проверить при интеграции.
