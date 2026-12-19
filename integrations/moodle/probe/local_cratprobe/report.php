<?php
use local_cratprobe\student_report;

require_once __DIR__ . '/../../config.php';
$id = required_param('id', PARAM_INT);
$selected = optional_param('submission', 0, PARAM_INT);
[$course, $cm] = get_course_and_cm_from_cmid($id, 'assign');
require_login($course, false, $cm);
$context = context_module::instance($cm->id);
require_capability('mod/assign:view', $context);
require_capability('mod/assign:submit', $context);
$PAGE->set_url('/local/cratprobe/report.php', ['id' => $id, 'submission' => $selected]);
$PAGE->set_cm($cm, $course);
$PAGE->set_title('Проверка CrAT');
$PAGE->set_heading(format_string($cm->name));
$PAGE->set_cacheable(false);

$rows = $DB->get_records_sql("SELECT q.submissionid, q.attemptnumber, q.syncstate, q.blocked, q.attemptuuid
    FROM {local_cratprobe_queue} q JOIN {assign_submission} s
      ON s.id = q.submissionid AND s.userid = q.userid AND s.assignment = q.assignmentid
     AND s.attemptnumber = q.attemptnumber
   WHERE q.assignmentid = ? AND q.userid = ? AND s.status = 'submitted'
   ORDER BY q.submittedat DESC, q.id DESC", [$cm->instance, $USER->id]);
$selected = $selected ?: array_key_first($rows);

echo $OUTPUT->header();
echo $OUTPUT->heading('Проверка прошивки в CrAT');
if (!$rows) {
    echo html_writer::tag('p', 'Нет отправленных попыток. Для сдачи нужен один файл .bin размером до 65 536 байт.');
}
foreach ($rows as $row) {
    $state = json_decode($row->syncstate ?? '{}', true, 32, JSON_THROW_ON_ERROR);
    $label = $row->blocked || isset($state['block']) ? 'Обратитесь к преподавателю' :
        student_report::label($state['status'] ?? null);
    $url = new moodle_url('/local/cratprobe/report.php', ['id' => $id, 'submission' => $row->submissionid]);
    echo html_writer::div(html_writer::link($url, 'Попытка №' . ($row->attemptnumber + 1) . ' · ' . $label), 'mb-2');
}

if (isset($rows[$selected]) && $rows[$selected]->attemptuuid) {
    echo $OUTPUT->heading('Попытка №' . ($rows[$selected]->attemptnumber + 1), 3);
    try {
        $data = student_report::read($cm, (int)$selected);
        $attempt = $data['attempt'];
        $report = $data['report'];
        echo html_writer::tag('p', student_report::label($attempt['status']));
        if (isset($attempt['current_test'])) {
            echo html_writer::tag('p', s($attempt['current_test']) .
                (isset($attempt['iteration']) ? ' · повтор ' . $attempt['iteration'] : ''));
        }
        if (isset($attempt['grade'])) {
            echo $OUTPUT->heading(s($attempt['grade']['value']) . ' / ' . s($attempt['grade']['scale']['maximum']), 4);
        }
        if (isset($attempt['feedback'])) {
            echo html_writer::tag('p', s($attempt['feedback']));
        }
        if ($report && $report['mode'] !== 'minimal') {
            foreach ($report['criteria'] as $criterion) {
                echo html_writer::tag('h4', s($criterion['name']) . ' · ' . s($criterion['earned']) .
                    ' / ' . s($criterion['maximum']));
                foreach (['expected' => 'Ожидалось', 'actual' => 'Получено', 'explanation' => 'Пояснение'] as $key => $title) {
                    if (isset($criterion[$key])) {
                        echo html_writer::tag('p', $title . ' · ' . s($criterion[$key]));
                    }
                }
            }
        }
        if ($report && $report['mode'] === 'extended') {
            foreach ($report['details'] as $detail) {
                echo html_writer::tag('p', s($detail['name']) . ' · ' . s($detail['value']));
            }
        }
    } catch (Throwable $error) {
        echo $OUTPUT->notification('Отчёт пока недоступен. Проверьте публикацию оценки или повторите позже.', 'info');
    }
}
echo html_writer::link(new moodle_url('/mod/assign/view.php', ['id' => $cm->id]), 'Вернуться к заданию');
echo $OUTPUT->footer();
