<?php
use local_cratprobe\binding;

require_once __DIR__ . '/../../config.php';
$id = required_param('id', PARAM_INT);
[$course, $cm] = get_course_and_cm_from_cmid($id, 'assign');
require_login($course, false, $cm);
$context = context_module::instance($cm->id);
require_capability('moodle/course:manageactivities', $context);
require_capability('mod/assign:grade', $context);

$url = new moodle_url('/local/cratprobe/configure.php', ['id' => $cm->id]);
$PAGE->set_url($url);
$PAGE->set_cm($cm, $course);
$PAGE->set_title('Настроить CrAT');
$PAGE->set_heading(format_string($cm->name));
$PAGE->set_cacheable(false);

$error = '';
if ($form = data_submitted()) {
    require_sesskey();
    try {
        if (isset($form->linkcode)) {
            binding::link($cm, $form->linkcode);
        } else if (isset($form->submission)) {
            binding::approve($cm, (int)$form->submission, $form->conflict ?? '', $form->value ?? '',
                $form->action ?? 'manual');
            redirect($url, 'В течение 60 секунд подтвердите тот же балл в журнале CrAT и укажите причину.');
        } else {
            binding::bind($cm, $form->version ?? '', ($form->previous ?? '') ?: null);
        }
        redirect($url);
    } catch (\RuntimeException | \InvalidArgumentException | \JsonException $exception) {
        $error = isset($form->linkcode)
            ? 'Связь не подтверждена. Проверьте права и запросите новый одноразовый код.'
            : (isset($form->submission) ? 'Доступ не подтверждён. Проверьте конфликт и значение оценки.' :
                'Настройка не подтверждена. Обновите страницу и повторите тот же выбор.');
    }
}

echo $OUTPUT->header();
echo $OUTPUT->heading('Проверка прошивки в CrAT');
echo html_writer::tag('p', 'Используйте индивидуальную сдачу с обязательной кнопкой отправки, оценкой в баллах ' .
    'и одним файлом .bin размером до 65 536 байт.');
if ($error) {
    echo $OUTPUT->notification($error);
}
$current = binding::current($cm->instance);
echo html_writer::tag('p', $current ? 'Текущая версия проверки · ' . s($current['check_version_id']) :
    'Проверка пока не подключена.');

function local_cratprobe_form_start(moodle_url $url): string {
    return html_writer::start_tag('form', ['method' => 'post', 'action' => $url->out(false), 'class' => 'mb-4']) .
        html_writer::empty_tag('input', ['type' => 'hidden', 'name' => 'sesskey', 'value' => sesskey()]);
}

if (binding::linked()) {
    try {
        $items = binding::catalog($cm)['items'];
        echo html_writer::tag('p', 'Доступ к журналу сдач в панели CrAT подтверждён на пять минут.');
        foreach (binding::conflicts($cm) as $submission => $item) {
            $proposal = $item['proposal'];
            echo $OUTPUT->heading('Конфликт оценки · студент ' . (int)$item['student'] .
                ' · попытка №' . ($item['number'] + 1), 3);
            echo html_writer::tag('p', 'Moodle · ' . s($item['observed'] ?? 'нет оценки') .
                ' · CrAT · ' . s($proposal['value']) . ' / ' . s($proposal['scale']['maximum']));
            echo html_writer::tag('p', 'Текущий максимум Moodle · ' . s($item['scale']['maximum']) .
                '. Для автоматического восстановления укажите результат из карточки конфликта CrAT.');
            echo local_cratprobe_form_start($url);
            echo html_writer::empty_tag('input', ['type' => 'hidden', 'name' => 'submission', 'value' => $submission]);
            $choices = ['manual' => 'Задать балл вручную', 'rescale_auto' => 'Восстановить автоматический балл CrAT'];
            if ($item['observed'] !== null && $item['observed'] <= $item['scale']['maximum']) {
                $choices['accept_moodle'] = 'Принять балл Moodle';
            }
            echo html_writer::label('Способ разрешения конфликта', 'crat-action-' . $submission);
            echo html_writer::select($choices, 'action', 'manual', false, ['id' => 'crat-action-' . $submission]);
            echo html_writer::empty_tag('input', ['type' => 'hidden', 'name' => 'conflict', 'value' => $item['id']]);
            echo html_writer::label('Итоговый балл для подтверждения в CrAT', 'crat-value-' . $submission);
            echo html_writer::empty_tag('input', ['type' => 'number', 'name' => 'value', 'id' => 'crat-value-' . $submission,
                'min' => 0, 'max' => $item['scale']['maximum'], 'step' => '0.00001', 'required' => true,
                'class' => 'form-control mb-2']);
            echo html_writer::tag('button', 'Разрешить запись на 60 секунд',
                ['type' => 'submit', 'class' => 'btn btn-secondary']);
            echo html_writer::end_tag('form');
        }
        $options = [];
        foreach ($items as $option) {
            $options[$option['version']['id']] = s($option['laboratory'] . ' · ' . $option['name'] . ' v' .
                $option['version']['version'] . ' · ' . $option['target'] . ' · доступно ' .
                $option['available'] . ' из ' . $option['compatible']);
        }
        if ($options) {
            echo local_cratprobe_form_start($url);
            echo html_writer::label('Лаборатория, проверка и версия', 'crat-version');
            echo html_writer::select($options, 'version', $current['check_version_id'] ?? '',
                ['' => 'Выберите проверку'], ['id' => 'crat-version', 'required' => true, 'class' => 'form-select mb-2']);
            echo html_writer::empty_tag('input', ['name' => 'previous', 'type' => 'hidden',
                'value' => $current['id'] ?? '']);
            echo html_writer::tag('button', 'Применить к новым сдачам', ['type' => 'submit', 'class' => 'btn btn-primary']);
            echo html_writer::end_tag('form');
        } else {
            echo html_writer::tag('p', 'Нет доступных опубликованных версий.');
        }
    } catch (\RuntimeException | \InvalidArgumentException | \JsonException $exception) {
        echo $OUTPUT->notification('Каталог недоступен. Проверьте связь с CrAT и права преподавателя.');
    }
}
echo local_cratprobe_form_start($url);
echo html_writer::label('Одноразовый код преподавателя CrAT', 'crat-code');
echo html_writer::empty_tag('input', ['type' => 'password', 'id' => 'crat-code', 'name' => 'linkcode',
    'class' => 'form-control mb-2', 'autocomplete' => 'off', 'required' => true]);
echo html_writer::tag('button', binding::linked() ? 'Обновить связь' : 'Связать учётную запись',
    ['type' => 'submit', 'class' => 'btn btn-secondary']);
echo html_writer::end_tag('form');
echo html_writer::link(new moodle_url('/mod/assign/view.php', ['id' => $cm->id]), 'Вернуться к заданию');
echo $OUTPUT->footer();
