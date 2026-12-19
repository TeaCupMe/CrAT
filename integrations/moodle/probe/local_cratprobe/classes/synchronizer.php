<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

use core\session\manager;

/** Apply an exact attempt revision in Moodle before acknowledging it to CrAT. */
final class synchronizer {
    private const TABLE = 'local_cratprobe_queue';

    public static function poll(): array {
        global $DB;
        $rows = $DB->get_records_select(self::TABLE, 'attemptuuid IS NOT NULL AND nexttry <= ?',
            [time()], 'nexttry, id', 'id, submissionid', 0, 10);
        $counts = [];
        foreach ($rows as $row) {
            $delay = 60;
            try {
                $action = self::sync((int)$row->submissionid);
                if (in_array($action, ['repeat', 'blocked', 'stale'], true)) {
                    $delay = 300;
                }
            } catch (\Throwable $error) {
                $action = 'deferred';
                if ($error instanceof \RuntimeException && !$error instanceof \UnexpectedValueException) {
                    $delay = min(2147483647, max($delay, (int)$error->getCode()));
                }
            }
            $DB->set_field(self::TABLE, 'nexttry', time() + $delay, ['id' => $row->id]);
            $counts[$action] = ($counts[$action] ?? 0) + 1;
        }
        return $counts;
    }

    public static function sync(int $submissionid): string {
        global $DB;
        $lock = \core\lock\lock_config::get_lock_factory('local_cratprobe')
            ->get_lock('grade_' . $submissionid, 0);
        if (!$lock) {
            return 'busy';
        }
        try {
            $row = $DB->get_record(self::TABLE, ['submissionid' => $submissionid], '*', MUST_EXIST);
            if (!$row->attemptuuid) {
                return 'unregistered';
            }
            $meta = json_decode($row->payload, true, 32, JSON_THROW_ON_ERROR)['metadata'];
            $state = json_decode($row->syncstate ?? '{}', true, 32, JSON_THROW_ON_ERROR);
            $client = lms_client::configured();
            if (isset($state['pending'])) {
                // Recover after a lost response before considering any new revision.
                self::confirm($client, $row, $state);
            }
            $attempt = $client->get($meta, $row->attemptuuid);
            $state['status'] = $attempt['status'];
            if ($attempt['status'] !== 'COMPLETED') {
                self::store($row, $state);
                return 'pending';
            }
            $action = self::record($row, $meta, $attempt, $state);
            if (isset($state['pending'])) {
                self::confirm($client, $row, $state);
            }
            return $action;
        } finally {
            $lock->release();
        }
    }

    private static function store(\stdClass $row, array $state): void {
        global $DB;
        $DB->set_field(self::TABLE, 'syncstate', json_encode($state, JSON_THROW_ON_ERROR), ['id' => $row->id]);
    }

    private static function confirm(lms_client $client, \stdClass $row, array &$state): void {
        $message = $state['pending'];
        $isconflict = isset($message['reason']);
        $route = isset($message['previous_conflict_id']) ? '/conflict-observations' : '/conflicts';
        $path = 'attempts/' . $row->attemptuuid . ($isconflict ? $route : '/acknowledgements');
        try {
            $reply = $client->post($path, $message);
        } catch (\UnexpectedValueException $error) {
            // A teacher can resolve the old conflict while a changed observation is in transit.
            // Recover only with proof of that exact newer decision. The caller then re-reads
            // the live assignment and either applies it or reports a fresh conflict.
            if ($error->getCode() !== 409 || !isset($message['previous_conflict_id'])) {
                throw $error;
            }
            $meta = json_decode($row->payload, true, 32, JSON_THROW_ON_ERROR)['metadata'];
            $now = $client->get($meta, $row->attemptuuid);
            if (($now['resolution_id'] ?? null) !== $message['previous_conflict_id'] ||
                    ($now['grade']['revision'] ?? 0) <= $message['grade']['revision']) {
                throw $error;
            }
            unset($state['pending']);
            self::store($row, $state);
            return;
        }
        $state = delivery::confirmed($row->attemptuuid, $state, $reply);
        self::store($row, $state);
    }

    private static function record(\stdClass $row, array $meta, array $attempt, array &$state): string {
        global $CFG, $DB, $USER;
        require_once $CFG->dirroot . '/mod/assign/locallib.php';
        require_once $CFG->libdir . '/gradelib.php';
        $course = get_course((int)$meta['course_id']);
        $cm = get_coursemodule_from_instance('assign', $row->assignmentid, $course->id, false, MUST_EXIST);
        $context = \context_module::instance($cm->id);
        $grader = get_complete_user_data('id', $CFG->cratprobegrader ?? $row->teacherid);
        if (!$grader || $grader->deleted || $grader->suspended || !$grader->confirmed ||
                !has_capability('mod/assign:grade', $context, $grader) ||
                (!is_siteadmin($grader) && !is_enrolled($context, $grader, '', true))) {
            throw new \RuntimeException('No authorized grader');
        }
        $original = $USER;
        manager::set_user($grader);
        try {
            $transaction = $DB->start_delegated_transaction();
            try {
                $action = self::write($row, $meta, $attempt, $state, $context, $cm, $course);
                self::store($row, $state);
                $transaction->allow_commit();
                return $action;
            } catch (\Throwable $error) {
                $transaction->rollback($error);
                throw $error;
            }
        } finally {
            manager::set_user($original);
        }
    }

    /** PostgreSQL row locks also serialize with edits made outside the plugin. No HTTP calls in this transaction. */
    private static function write(\stdClass $row, array $meta, array $attempt, array &$state,
            \context_module $context, \stdClass $cm, \stdClass $course): string {
        global $DB;
        $assignment = (int)$row->assignmentid;
        $uid = (int)$row->userid;
        $number = (int)$row->attemptnumber;
        $module = $DB->get_record_sql('SELECT * FROM {assign} WHERE id = ? AND course = ? FOR UPDATE',
            [$assignment, $course->id], MUST_EXIST);
        $submission = $DB->get_record_sql('SELECT * FROM {assign_submission} WHERE id = ? AND assignment = ?
            AND userid = ? AND attemptnumber = ? FOR UPDATE', [$row->submissionid, $assignment, $uid, $number], MUST_EXIST);
        if ($module->teamsubmission || $module->grade <= 0 || $submission->status !== ASSIGN_SUBMISSION_STATUS_SUBMITTED ||
                (string)$submission->id !== $meta['external_attempt_id'] || (string)$uid !== $meta['student_id'] ||
                (string)$assignment !== $meta['assignment_id'] || $number !== $meta['attempt_number']) {
            throw new \RuntimeException('Assignment context changed');
        }
        $assign = new \assign($context, $cm, $course);
        $maximum = delivery::decimal((string)$module->grade);
        $grade = $DB->get_record_sql('SELECT id, grade FROM {assign_grades}
            WHERE assignment = ? AND userid = ? AND attemptnumber = ? FOR UPDATE', [$assignment, $uid, $number]);
        $observed = !$grade || $grade->grade === null || $grade->grade < 0 ? null : delivery::decimal($grade->grade);
        $book = $DB->get_record_sql("SELECT g.id, g.overridden, g.finalgrade FROM {grade_grades} g
            JOIN {grade_items} i ON i.id = g.itemid WHERE i.itemtype = 'mod' AND i.itemmodule = 'assign'
            AND i.iteminstance = ? AND i.itemnumber = 0 AND g.userid = ? FOR UPDATE OF g", [$assignment, $uid]);
        $override = $book && $book->overridden && $submission->latest;
        if ($override) {
            $observed = $book->finalgrade === null ? null : delivery::decimal($book->finalgrade);
        }
        $action = delivery::decide($meta, $attempt, $state['last'] ?? null, $observed, $maximum, $state['block'] ?? null);
        if ($override && in_array($action, ['apply', 'repeat'], true)) {
            $action = 'manual_change';
        }
        $proposal = $attempt['grade'];
        $message = ['schema_version' => '1.0', 'address' => $attempt['address'], 'grade' => $proposal];
        if (in_array($action, ['manual_change', 'scale_changed'], true)) {
            $scale = ['maximum' => $maximum];
            // On a lowered maximum Moodle may still hold a value in the previous scale.
            $observedscale = $observed !== null && $observed > $maximum ? $proposal['scale'] : $scale;
            if ($observed !== null && $observed > $observedscale['maximum']) {
                throw new \RuntimeException('Observed grade outside both scales');
            }
            $state['pending'] = $message + ['reason' => $action, 'current_scale' => $scale,
                'observed' => $observed === null ? null : ['value' => $observed, 'scale' => $observedscale]];
            $block = $state['block'] ?? null;
            if ($block && ($attempt['resolution_id'] ?? null) !== $block['id']) {
                $state['pending']['previous_conflict_id'] = $block['id'];
            }
        } else if ($action === 'apply') {
            if ($assign->grading_disabled($uid)) {
                throw new \RuntimeException('Moodle grade locked');
            }
            $assign->save_grade($uid, (object)['attemptnumber' => $number, 'grade' => $proposal['value'],
                'addattempt' => 0, 'sendstudentnotifications' => 0, 'applytoall' => 0]);
            $stored = $assign->get_user_grade($uid, false, $number);
            if (!$stored || $stored->grade === null ||
                    delivery::decimal($stored->grade) !== delivery::decimal($proposal['value'])) {
                throw new \RuntimeException('Moodle grade not persisted exactly');
            }
            $state['last'] = $proposal;
            unset($state['block']);
            $state['pending'] = $message;
        } else if ($action === 'repeat' && ($state['ack'] ?? 0) < $proposal['revision']) {
            $state['pending'] = $message;
        }
        return $action;
    }
}
