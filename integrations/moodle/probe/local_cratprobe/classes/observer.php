<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

final class observer {
    public static ?array $binding = null;

    /** Invalidate all decisions affected by a global role edit, or just the affected teacher. */
    public static function access_changed(\core\event\base $event): void {
        global $CFG, $DB;
        if (empty($CFG->cratprobeorigin) || empty($CFG->cratprobetoken) || during_initial_install()) {
            return;
        }
        $teacher = $event->relateduserid ?: null;
        if ($teacher && !$DB->record_exists('user_preferences', [
                'name' => 'local_cratprobe_link', 'userid' => $teacher])) {
            return;
        }
        try {
            lms_client::configured()->post('access-revocations', [
                'schema_version' => '1.0', 'teacher_id' => $teacher ? (string)$teacher : null,
            ]);
        } catch (\Throwable $exception) {
            // Never prevent a revocation in Moodle. Server-side expiry is independent of this notification.
            debugging('CrAT access revocation could not be confirmed.', DEBUG_DEVELOPER);
        }
    }

    public static function submitted(\mod_assign\event\assessable_submitted $event): void {
        $row = $event->get_record_snapshot('assign_submission', $event->objectid);
        if ($row->status !== ASSIGN_SUBMISSION_STATUS_SUBMITTED || $event->other['submission_editable']) {
            return;
        }
        // The isolated CLI probe injects its fixture. Web and real CLI submissions use persistent bindings.
        $snapshot = CLI_SCRIPT && self::$binding ? [0, self::$binding] :
            binding::snapshot((int)$row->assignment, (int)$event->courseid);
        if (!$snapshot) {
            return;
        }
        [$teacher, $meta] = $snapshot;
        $files = get_file_storage()->get_area_files($event->contextid, 'assignsubmission_file',
            'submission_files', $row->id, 'id', false);
        if (count($files) !== 1) {
            throw new \RuntimeException('Expected exactly one submitted firmware');
        }
        $file = reset($files);
        firmware::check_size($file->get_filesize());
        if (strtolower(pathinfo($file->get_filename(), PATHINFO_EXTENSION)) !== 'bin') {
            throw new \RuntimeException('Expected one .bin firmware image');
        }
        $bytes = $file->get_content();
        $meta['course_id'] = (string)$event->courseid;
        $meta['assignment_id'] = (string)$row->assignment;
        $meta['student_id'] = (string)$row->userid;
        $meta['external_attempt_id'] = (string)$row->id;
        $meta['attempt_number'] = (int)$row->attemptnumber;
        $meta['submitted_at'] = gmdate('Y-m-d\TH:i:s\Z', $event->timecreated);
        outbox::enqueue($meta, $bytes, $teacher);
    }
}
