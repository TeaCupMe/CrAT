<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

final class student_report {
    private const STATUS = [
        'RECEIVED' => 'Принято',
        'VALIDATING' => 'Проверка файла',
        'QUEUED' => 'В очереди',
        'RUNNING' => 'На стенде',
        'EVALUATING' => 'Оценивание',
        'COMPLETED' => 'Проверено',
        'REJECTED' => 'Отклонено',
        'TECHNICAL_ERROR' => 'Технический сбой без оценки',
        'INCONCLUSIVE' => 'Требуется решение преподавателя',
        'CONFIGURATION_ERROR' => 'Ошибка настройки',
    ];

    public static function label(?string $status): string {
        return self::STATUS[$status] ?? 'Ожидается передача в CrAT';
    }

    /** Neither the student ID nor the remote UUID is taken from the URL. */
    public static function read($cm, int $submissionid): array {
        global $DB, $USER, $CFG;
        $context = \context_module::instance($cm->id);
        require_capability('mod/assign:view', $context);
        require_capability('mod/assign:submit', $context);
        if ($cm->modname !== 'assign' || !is_enrolled($context, $USER, '', true)) {
            throw new \RuntimeException('No access to this course');
        }
        $row = $DB->get_record_sql("SELECT q.* FROM {local_cratprobe_queue} q
             JOIN {assign_submission} s ON s.id = q.submissionid AND s.assignment = q.assignmentid
                 AND s.userid = q.userid AND s.attemptnumber = q.attemptnumber
            WHERE s.status = 'submitted' AND q.assignmentid = ? AND q.userid = ? AND q.submissionid = ?",
            [$cm->instance, $USER->id, $submissionid], MUST_EXIST);
        if (!$row->attemptuuid) {
            throw new \RuntimeException('Not registered');
        }
        $meta = json_decode($row->payload, true, 32, JSON_THROW_ON_ERROR)['metadata'];
        if ($meta['student_id'] !== (string)$USER->id || $meta['course_id'] !== (string)$cm->course ||
                $meta['assignment_id'] !== (string)$cm->instance ||
                $meta['external_attempt_id'] !== (string)$submissionid) {
            throw new \RuntimeException('Attempt not available');
        }
        $client = lms_client::configured();
        $attempt = $client->get($meta, $row->attemptuuid);
        $report = null;
        if ($attempt['status'] === 'COMPLETED') {
            require_once $CFG->libdir . '/gradelib.php';
            $book = grade_get_grades($cm->course, 'mod', 'assign', $cm->instance, $USER->id);
            $item = $book->items[0] ?? null;
            $grade = $item->grades[$USER->id] ?? null;
            $state = json_decode($row->syncstate ?? '{}', true, 32, JSON_THROW_ON_ERROR);
            $actual = $DB->get_field('assign_grades', 'grade', [
                'userid' => $USER->id, 'assignment' => $cm->instance, 'attemptnumber' => $row->attemptnumber,
            ]);
            if (!$item || $item->hidden || !$grade || $grade->hidden || $grade->overridden ||
                    $actual === false || $actual === null || $actual < 0 ||
                    delivery::decimal($actual) !== delivery::decimal($attempt['grade']['value']) ||
                    isset($state['block']) || isset($state['pending']) ||
                    ($state['ack'] ?? 0) !== $attempt['grade']['revision']) {
                throw new \RuntimeException('Grade not released');
            }
            $report = $client->report($meta, $row->attemptuuid, $attempt['grade']['revision']);
        }
        return ['attempt' => $attempt, 'report' => $report];
    }
}
