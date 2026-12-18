<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

/** One Moodle instance. Registration of one student never blocks another. */
final class outbox {
    private const TABLE = 'local_cratprobe_queue';
    private const ORDER = 'submittedat, id';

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
            'submittedat' => (new \DateTimeImmutable($metadata['submitted_at']))->getTimestamp(),
            'payload' => json_encode(['metadata' => $metadata, 'firmware_hex' => bin2hex($bytes)],
                JSON_THROW_ON_ERROR),
        ]);
    }

    public static function snapshots(int $assignment, int $student): array {
        global $DB;
        $rows = $DB->get_records(self::TABLE, ['assignmentid' => $assignment, 'userid' => $student],
            self::ORDER, 'id,payload');
        return array_map(static fn($row) => json_decode($row->payload, true, 512, JSON_THROW_ON_ERROR),
            array_values($rows));
    }

    /** One head per pair per pass. A blocked or deferred head holds back its own successors only. */
    public static function drain(callable $send): array {
        global $DB;
        $sql = "SELECT q.id, q.assignmentid, q.userid
                  FROM {local_cratprobe_queue} q
                 WHERE q.attemptuuid IS NULL AND q.blocked IS NULL AND q.nexttry <= ?
                   AND NOT EXISTS (
                       SELECT 1 FROM {local_cratprobe_queue} older
                        WHERE older.assignmentid = q.assignmentid AND older.userid = q.userid
                          AND older.attemptuuid IS NULL
                          AND (older.submittedat < q.submittedat OR
                              (older.submittedat = q.submittedat AND older.id < q.id)))
              ORDER BY q.nexttry, q.submittedat, q.id";
        $counts = [];
        foreach ($DB->get_records_sql($sql, [time()], 0, 10) as $pair) {
            $status = self::dispatch((int)$pair->assignmentid, (int)$pair->userid, $send, true);
            $counts[$status] = ($counts[$status] ?? 0) + 1;
        }
        return $counts;
    }

    /**
     * One call attempts the oldest unconfirmed delivery. A transient exception or a lost reply
     * leaves it pending. A conflict requires a human decision before this pair can advance.
     */
    public static function dispatch(int $assignment, int $student, callable $send, bool $scheduled = false): string {
        global $DB;
        $factory = \core\lock\lock_config::get_lock_factory('local_cratprobe');
        $lock = $factory->get_lock("local_cratprobe_{$assignment}_{$student}", 0);
        if (!$lock) {
            return 'busy';
        }
        try {
            $rows = $DB->get_records_select(self::TABLE,
                'assignmentid = ? AND userid = ? AND attemptuuid IS NULL',
                [$assignment, $student], self::ORDER, '*', 0, 1);
            $row = reset($rows);
            if (!$row) {
                return 'empty';
            }
            if ($row->blocked !== null) {
                return 'blocked';
            }
            if ($row->nexttry > time()) {
                return 'deferred';
            }
            try {
                $reply = self::submit($row->payload, $send);
            } catch (\RuntimeException | \JsonException $error) {
                if (!$scheduled) {
                    throw $error;
                }
                // The HTTP adapter puts Retry-After (seconds) in the exception code.
                $delay = max(60, (int)$error->getCode());
                $DB->set_field(self::TABLE, 'nexttry', time() + min($delay, 2147483647), ['id' => $row->id]);
                return 'deferred';
            }
            if (isset($reply['code'])) {
                $DB->set_field(self::TABLE, 'blocked', $reply['code'], ['id' => $row->id]);
                return 'blocked';
            }
            $DB->set_field(self::TABLE, 'attemptuuid', $reply['id'], ['id' => $row->id]);
            return 'registered';
        } finally {
            $lock->release();
        }
    }

    private static function submit(string $payload, callable $send): array {
        $item = json_decode($payload, true, 512, JSON_THROW_ON_ERROR);
        $meta = $item['metadata'];
        $bytes = hex2bin($item['firmware_hex']);
        if ($bytes === false || strlen($bytes) !== $meta['firmware']['size_bytes'] ||
                hash('sha256', $bytes) !== $meta['firmware']['sha256']) {
            throw new \UnexpectedValueException('Invalid stored firmware');
        }
        $reply = $send($item);
        if (!in_array($reply['code'] ?? null, ['binding_mismatch', 'submission_conflict'], true) &&
                !self::matches($meta, $reply)) {
            throw new \UnexpectedValueException('Invalid CrAT registration receipt');
        }
        return $reply;
    }

    private static function positive_count(mixed $value): bool {
        return is_int($value) && $value > 0 && $value <= 9007199254740991;
    }

    private static function uuid(mixed $value): bool {
        return is_string($value) && preg_match('/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/Di', $value);
    }

    private static function valid_grade(mixed $grade): bool {
        if (!is_array($grade) || count($grade) !== 3 || !self::positive_count($grade['revision'] ?? null) ||
                !is_array($grade['scale'] ?? null) || count($grade['scale']) !== 1) {
            return false;
        }
        $value = $grade['value'] ?? null;
        $max = $grade['scale']['maximum'] ?? null;
        foreach ([$value, $max] as $amount) {
            if (!is_string($amount) || !preg_match('/^(0|[1-9][0-9]*)(\.[0-9]+)?$/D', $amount)) {
                return false;
            }
        }
        // Compare decimal strings without rounding through a binary float.
        [$a, $b] = array_pad(explode('.', $value), 2, '');
        [$c, $d] = array_pad(explode('.', $max), 2, '');
        $whole = (strlen($a) <=> strlen($c)) ?: strcmp($a, $c);
        return trim($max, '0.') !== '' && ($whole < 0 ||
            ($whole === 0 && strcmp(rtrim($b, '0'), rtrim($d, '0')) <= 0));
    }

    public static function matches(array $meta, array $reply): bool {
        $keys = ['schema_version', 'id', 'address', 'status', 'grade', 'check_version_id',
            'feedback', 'current_test', 'iteration', 'resolution_id'];
        if (array_diff(array_keys($reply), $keys) || !is_array($reply['address'] ?? null) ||
                count($reply['address']) !== 5 || !self::uuid($reply['id'] ?? null) ||
                (isset($reply['grade']) && !self::valid_grade($reply['grade'])) ||
                (isset($reply['resolution_id']) && (!isset($reply['grade']) || !self::uuid($reply['resolution_id']))) ||
                (isset($reply['current_test']) && ($reply['status'] ?? null) !== 'RUNNING') ||
                (isset($reply['iteration']) && (!isset($reply['current_test']) || !self::positive_count($reply['iteration'])))) {
            return false;
        }
        foreach (['feedback', 'current_test'] as $field) {
            if (isset($reply[$field]) && (!is_string($reply[$field]) || !preg_match('/\S/u', $reply[$field]))) {
                return false;
            }
        }
        $states = ['RECEIVED', 'VALIDATING', 'QUEUED', 'RUNNING', 'EVALUATING',
            'REJECTED', 'COMPLETED', 'TECHNICAL_ERROR', 'INCONCLUSIVE', 'CONFIGURATION_ERROR'];
        if (!in_array($reply['status'] ?? null, $states, true) ||
                (($reply['status'] === 'COMPLETED') !== isset($reply['grade'])) ||
                ($reply['schema_version'] ?? null) !== '1.0' ||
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
