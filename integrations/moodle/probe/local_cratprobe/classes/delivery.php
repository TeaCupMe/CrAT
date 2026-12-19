<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

/** Select one action under the per-submission lock, using the value read from Moodle. */
final class delivery {
    public static function decimal(string $value): string {
        if (!preg_match('/^(0|[1-9][0-9]*)(\.[0-9]+)?$/D', $value)) {
            throw new \InvalidArgumentException('Invalid decimal');
        }
        return str_contains($value, '.') ? rtrim(rtrim($value, '0'), '.') : $value;
    }

    public static function confirmed(string $id, array $state, array $reply): array {
        $message = $state['pending'];
        $isconflict = isset($message['reason']);
        $revision = $message['grade']['revision'];
        $ack = $reply['acknowledged_revision'] ?? null;
        $current = $reply['current_revision'] ?? null;
        if (($reply['schema_version'] ?? null) !== '1.0' || ($reply['attempt_id'] ?? null) !== $id ||
                !is_int($ack) || !is_int($current) || $ack < 0 || $ack > $current || $current < $revision ||
                (!$isconflict && ($ack < $revision || isset($reply['conflict_id']))) ||
                ($isconflict && !lms_client::uuid($reply['conflict_id'] ?? ''))) {
            throw new \UnexpectedValueException('Invalid delivery state');
        }
        if ($isconflict) {
            $state['block'] = [
                'id' => $reply['conflict_id'],
                'proposal' => $message['grade'],
                'observed' => isset($message['observed']['value']) ? self::decimal($message['observed']['value']) : null,
                'reason' => $message['reason'],
                'current_scale' => $message['current_scale'],
            ];
        } else {
            $state['ack'] = $revision;
        }
        unset($state['pending']);
        return $state;
    }

    public static function decide(array $address, array $attempt, ?array $last,
            ?string $observed, string $maximum, ?array $block = null): string {
        foreach (['course_id', 'assignment_id', 'student_id', 'external_attempt_id', 'attempt_number'] as $field) {
            if ($address[$field] !== $attempt['address'][$field]) {
                throw new \InvalidArgumentException('Wrong submission');
            }
        }
        if ($attempt['status'] !== 'COMPLETED' || !isset($attempt['grade'])) {
            return 'pending';
        }
        $grade = $attempt['grade'];
        if ($last && $grade['revision'] < $last['revision']) {
            return 'stale';
        }
        $same = $last && $grade['revision'] === $last['revision'];
        if ($same && ($grade['value'] !== $last['value'] ||
                $grade['scale']['maximum'] !== $last['scale']['maximum'])) {
            return 'revision_conflict';
        }
        $maximum = self::decimal($maximum);
        $scalechanged = $maximum !== self::decimal($grade['scale']['maximum']);
        $actual = $observed === null ? null : self::decimal($observed);
        if ($block) {
            $recorded = $block['current_scale']['maximum'] ?? $block['proposal']['scale']['maximum'] ?? $maximum;
            $changed = $actual !== $block['observed'] || self::decimal($recorded) !== $maximum;
            if (($attempt['resolution_id'] ?? null) !== $block['id']) {
                if (!$changed && ($block['proposal']['revision'] ?? $grade['revision']) === $grade['revision']) {
                    return 'blocked';
                }
                return $scalechanged ? 'scale_changed' : 'manual_change';
            }
            if ($changed) {
                return $scalechanged ? 'scale_changed' : 'manual_change';
            }
        }
        if ($scalechanged) {
            return 'scale_changed';
        }
        if (!$block && $actual !== ($last ? self::decimal($last['value']) : null)) {
            return 'manual_change';
        }
        return $same ? 'repeat' : 'apply';
    }
}
