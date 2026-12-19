<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

/** Configuration for one individual mod_assign. Only server-derived course and user IDs leave Moodle. */
final class binding {
    private const TABLE = 'local_cratprobe_binding';
    private const LINK = 'local_cratprobe_link';

    private static function access($cm): array {
        global $USER, $DB;
        $context = \context_module::instance($cm->id);
        require_capability('moodle/course:manageactivities', $context);
        require_capability('mod/assign:grade', $context);
        if (!is_siteadmin($USER) && !is_enrolled($context, $USER, '', true)) {
            throw new \RuntimeException('Active enrollment required');
        }
        if ($cm->modname !== 'assign') {
            throw new \InvalidArgumentException('Expected an assignment');
        }
        $module = $DB->get_record('assign', ['id' => $cm->instance, 'course' => $cm->course], '*', MUST_EXIST);
        if ($module->teamsubmission || !$module->submissiondrafts || $module->grade <= 0) {
            throw new \InvalidArgumentException('Expected individual final submissions and point grading');
        }
        return [
            'schema_version' => '1.0', 'teacher_id' => (string)$USER->id,
            'course_id' => (string)$cm->course, 'assignment_id' => (string)$cm->instance,
        ];
    }

    public static function linked(): bool {
        return lms_client::uuid((string)get_user_preferences(self::LINK, ''));
    }

    public static function link($cm, #[\SensitiveParameter] string $code): array {
        $teacher = self::access($cm)['teacher_id'];
        $link = lms_client::configured()->post('teacher-links', [
            'schema_version' => '1.0', 'teacher_id' => $teacher, 'code' => trim($code),
        ]);
        if (($link['teacher_id'] ?? null) !== $teacher || !lms_client::uuid($link['id'] ?? '')) {
            throw new \UnexpectedValueException('Invalid teacher link');
        }
        set_user_preference(self::LINK, $link['id']);
        return $link;
    }

    private static function request($cm): array {
        $params = self::access($cm);
        if (!self::linked()) {
            throw new \RuntimeException('Link your account first');
        }
        return $params + ['link_id' => get_user_preferences(self::LINK)];
    }

    public static function catalog($cm): array {
        $catalog = lms_client::configured()->post('check-catalog', self::request($cm));
        if (!is_array($catalog['items'] ?? null)) {
            throw new \UnexpectedValueException('Invalid catalog');
        }
        return $catalog;
    }

    /** Only surface the current disputed grade for submissions on this assignment. */
    public static function conflicts($cm): array {
        global $DB;
        self::request($cm);
        $rows = $DB->get_records_sql("SELECT q.submissionid,q.attemptuuid,q.userid,q.syncstate,q.attemptnumber
            FROM {local_cratprobe_queue} q JOIN {assign_submission} s
              ON s.id=q.submissionid AND s.userid=q.userid AND s.assignment=q.assignmentid
             AND s.attemptnumber=q.attemptnumber
           WHERE q.assignmentid=? AND s.status='submitted' AND q.syncstate IS NOT NULL", [$cm->instance]);
        $items = [];
        foreach ($rows as $row) {
            $state = json_decode($row->syncstate, true, 32, JSON_THROW_ON_ERROR);
            $block = $state['block'] ?? null;
            $grade = $block['proposal'] ?? $state['last'] ?? null;
            if (!$block || !$grade || isset($state['pending']) || !in_array($block['reason'], ['manual_change', 'scale_changed'], true)) {
                continue;
            }
            $items[$row->submissionid] = [
                'id' => $block['id'], 'attempt' => $row->attemptuuid, 'number' => (int)$row->attemptnumber,
                'student' => $row->userid, 'observed' => $block['observed'], 'proposal' => $grade,
                'scale' => $block['current_scale'] ?? $grade['scale'], 'reason' => $block['reason'],
            ];
        }
        return $items;
    }

    public static function approve($cm, int $submission, string $conflict, string $value,
            string $action = 'manual'): void {
        $item = self::conflicts($cm)[$submission] ?? null;
        if (!$item || $item['id'] !== $conflict) {
            throw new \InvalidArgumentException('Conflict has changed');
        }
        // Re-read the exact submission, gradebook override and maximum before granting.
        if (!in_array($action, ['manual', 'accept_moodle', 'rescale_auto'], true) ||
                synchronizer::sync($submission) !== 'blocked') {
            throw new \InvalidArgumentException('Refresh the conflict before approving');
        }
        $fresh = self::conflicts($cm)[$submission] ?? null;
        if (!$fresh || $fresh !== $item) {
            throw new \InvalidArgumentException('Observation changed');
        }
        $reply = lms_client::configured()->post('resolution-approvals', [
            'schema_version' => '1.0', 'access' => self::request($cm), 'attempt_id' => $item['attempt'],
            'action' => $action, 'expected_revision' => $item['proposal']['revision'], 'conflict_id' => $item['id'],
            'grade' => ['value' => delivery::decimal(trim($value)), 'scale' => $item['scale']],
        ]);
        if (($reply['action'] ?? null) !== 'approved') {
            throw new \UnexpectedValueException('Approval not confirmed');
        }
    }

    public static function current(int $assignment): ?array {
        global $DB;
        $snapshot = $DB->get_field(self::TABLE, 'snapshot', ['assignmentid' => $assignment]);
        return $snapshot ? json_decode($snapshot, true, 32, JSON_THROW_ON_ERROR) : null;
    }

    public static function bind($cm, string $version, ?string $previous): array {
        global $DB;
        if (!lms_client::uuid($version)) {
            throw new \InvalidArgumentException('Expected a published version');
        }
        $factory = \core\lock\lock_config::get_lock_factory('local_cratprobe');
        $lock = $factory->get_lock('binding_' . $cm->instance, 5);
        if (!$lock) {
            throw new \RuntimeException('Concurrent configuration');
        }
        try {
            $request = self::request($cm) + ['check_version_id' => $version, 'previous_id' => $previous];
            $key = ['assignmentid' => $cm->instance];
            $row = $DB->get_record(self::TABLE, $key);
            if ((self::current($cm->instance)['id'] ?? null) !== $previous) {
                throw new \RuntimeException('Configuration changed');
            }
            if (!$row) {
                $row = (object)['id' => $DB->insert_record(self::TABLE, $key)];
            }
            // Persist request_id before network I/O. Only replay the exact same choice after a lost response.
            if (!empty($row->pending)) {
                $pending = json_decode($row->pending, true, 32, JSON_THROW_ON_ERROR);
                if ($pending !== $request + ['request_id' => $pending['request_id']]) {
                    throw new \RuntimeException('Retry the previous configuration first');
                }
                $request = $pending;
            } else {
                $request['request_id'] = \core\uuid::generate();
                $DB->set_field(self::TABLE, 'pending', json_encode($request, JSON_THROW_ON_ERROR), $key);
            }
            try {
                $reply = lms_client::configured()->post('bindings', $request);
            } catch (\UnexpectedValueException $error) {
                if (in_array($error->getCode(), [400, 401, 403, 404, 409, 422], true)) {
                    $DB->set_field(self::TABLE, 'pending', null, $key);
                }
                throw $error;
            }
            foreach (['course_id', 'assignment_id', 'check_version_id'] as $field) {
                if (($reply[$field] ?? null) !== $request[$field]) {
                    throw new \UnexpectedValueException('Incorrect assignment binding');
                }
            }
            if (!lms_client::uuid($reply['id'] ?? '')) {
                throw new \UnexpectedValueException('Missing binding ID');
            }
            $DB->update_record(self::TABLE, ['id' => $row->id, 'teacherid' => $request['teacher_id'],
                'snapshot' => json_encode($reply, JSON_THROW_ON_ERROR), 'pending' => null]);
            return $reply;
        } finally {
            $lock->release();
        }
    }

    /** Read both the active binding and its teacher in one query, without contacting CrAT. */
    public static function snapshot(int $assignment, int $course): ?array {
        global $DB;
        $row = $DB->get_record_sql('SELECT b.id, b.snapshot, b.teacherid, a.grade, a.teamsubmission, a.submissiondrafts
              FROM {local_cratprobe_binding} b JOIN {assign} a ON a.id = b.assignmentid
             WHERE a.id = ? AND a.course = ?', [$assignment, $course]);
        if (!$row || !$row->snapshot || $row->grade <= 0 || $row->teamsubmission || !$row->submissiondrafts) {
            return null;
        }
        $binding = json_decode($row->snapshot, true, 32, JSON_THROW_ON_ERROR);
        return [(int)$row->teacherid, [
            'schema_version' => '1.0', 'binding_id' => $binding['id'],
            'check_version_id' => $binding['check_version_id'], 'scale' => ['maximum' => (string)$row->grade],
        ]];
    }
}
