<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

/** One Moodle instance. Registration of one student never blocks another. */
final class outbox {
    private const TABLE = 'local_cratprobe_queue';

    public static function enqueue(array $metadata, string $bytes): void {
        global $DB;
        $key = ['submissionid' => (int)$metadata['external_attempt_id']];
        if ($DB->record_exists(self::TABLE, $key)) {
            return; // A duplicate event cannot replace the original snapshot.
        }
        $metadata['firmware'] = [
            'object_id' => \core\uuid::generate(),
            'sha256' => hash('sha256', $bytes),
            'size_bytes' => strlen($bytes),
        ];
        $DB->insert_record(self::TABLE, $key + [
            'assignmentid' => (int)$metadata['assignment_id'],
            'userid' => (int)$metadata['student_id'],
            'attemptnumber' => $metadata['attempt_number'],
            'payload' => json_encode(['metadata' => $metadata, 'firmware_hex' => bin2hex($bytes)],
                JSON_THROW_ON_ERROR),
        ]);
    }

    public static function snapshots(int $assignment, int $student): array {
        global $DB;
        $rows = $DB->get_records(self::TABLE, ['assignmentid' => $assignment, 'userid' => $student],
            'attemptnumber, id', 'id,payload');
        return array_map(static fn($row) => json_decode($row->payload, true, 512, JSON_THROW_ON_ERROR),
            array_values($rows));
    }

    /**
     * One call attempts the oldest unconfirmed delivery. A transient exception or a lost reply
     * leaves it pending. A conflict requires a human decision before this pair can advance.
     */
    public static function dispatch(int $assignment, int $student, callable $send): string {
        global $DB;
        $factory = \core\lock\lock_config::get_lock_factory('local_cratprobe');
        $lock = $factory->get_lock("local_cratprobe_{$assignment}_{$student}", 0);
        if (!$lock) {
            return 'busy';
        }
        try {
            $rows = $DB->get_records_select(self::TABLE,
                'assignmentid = ? AND userid = ? AND attemptuuid IS NULL',
                [$assignment, $student], 'attemptnumber, id', '*', 0, 1);
            $row = reset($rows);
            if (!$row) {
                return 'empty';
            }
            if ($row->blocked !== null) {
                return 'blocked';
            }
            $item = json_decode($row->payload, true, 512, JSON_THROW_ON_ERROR);
            $meta = $item['metadata'];
            $bytes = hex2bin($item['firmware_hex']);
            if ($bytes === false || strlen($bytes) !== $meta['firmware']['size_bytes'] ||
                    hash('sha256', $bytes) !== $meta['firmware']['sha256']) {
                throw new \UnexpectedValueException('Invalid stored firmware');
            }
            $reply = $send($item);
            $code = $reply['code'] ?? null;
            if (in_array($code, ['binding_mismatch', 'submission_conflict'], true)) {
                $DB->set_field(self::TABLE, 'blocked', $code, ['id' => $row->id]);
                return 'blocked';
            }
            if (!self::matches($meta, $reply)) {
                throw new \UnexpectedValueException('Invalid CrAT registration receipt');
            }
            $DB->set_field(self::TABLE, 'attemptuuid', $reply['id'], ['id' => $row->id]);
            return 'registered';
        } finally {
            $lock->release();
        }
    }

    public static function matches(array $meta, array $reply): bool {
        $states = ['RECEIVED', 'VALIDATING', 'QUEUED', 'RUNNING', 'EVALUATING',
            'REJECTED', 'COMPLETED', 'TECHNICAL_ERROR', 'INCONCLUSIVE', 'CONFIGURATION_ERROR'];
        if (!in_array($reply['status'] ?? null, $states, true) ||
                (($reply['status'] === 'COMPLETED') !== isset($reply['grade'])) ||
                ($reply['schema_version'] ?? null) !== '1.0' ||
                !is_string($reply['id'] ?? null) ||
                !preg_match('/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/Di', $reply['id']) ||
                ($reply['check_version_id'] ?? null) !== $meta['check_version_id']) {
            return false;
        }
        foreach (['course_id', 'assignment_id', 'student_id', 'external_attempt_id', 'attempt_number'] as $field) {
            if (($reply['address'][$field] ?? null) !== $meta[$field]) {
                return false;
            }
        }
        return true;
    }
}
