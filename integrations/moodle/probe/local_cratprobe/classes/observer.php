<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

final class observer {
    public static ?array $binding = null;

    public static function submitted(\mod_assign\event\assessable_submitted $event): void {
        if (!CLI_SCRIPT || !self::$binding) {
            return;
        }
        $row = $event->get_record_snapshot('assign_submission', $event->objectid);
        if ($row->status !== ASSIGN_SUBMISSION_STATUS_SUBMITTED || $event->other['submission_editable']) {
            return;
        }
        $files = get_file_storage()->get_area_files($event->contextid, 'assignsubmission_file',
            'submission_files', $row->id, 'id', false);
        if (count($files) !== 1) {
            throw new \RuntimeException('Expected exactly one submitted firmware');
        }
        $file = reset($files);
        if ($file->get_filesize() < 1 || $file->get_filesize() > 65536 ||
                strtolower(pathinfo($file->get_filename(), PATHINFO_EXTENSION)) !== 'bin') {
            throw new \RuntimeException('Expected a BluePill .bin image up to 65536 bytes');
        }
        $bytes = $file->get_content();
        $meta = self::$binding;
        $meta['course_id'] = (string)$event->courseid;
        $meta['assignment_id'] = (string)$row->assignment;
        $meta['student_id'] = (string)$row->userid;
        $meta['external_attempt_id'] = (string)$row->id;
        $meta['attempt_number'] = (int)$row->attemptnumber;
        $meta['submitted_at'] = gmdate('Y-m-d\TH:i:s\Z', $event->timecreated);
        outbox::enqueue($meta, $bytes);
    }
}
