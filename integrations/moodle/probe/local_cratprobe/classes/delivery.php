<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

/** Select one action under the per-submission lock, using the value read from Moodle. */
final class delivery {
    private static function decimal(string $value): string {
        if (!preg_match('/^(0|[1-9][0-9]*)(\.[0-9]+)?$/D', $value)) {
            throw new \InvalidArgumentException('Invalid decimal');
        }
        return str_contains($value, '.') ? rtrim(rtrim($value, '0'), '.') : $value;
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
        if (self::decimal($maximum) !== self::decimal($grade['scale']['maximum'])) {
            return 'scale_changed';
        }
        $actual = $observed === null ? null : self::decimal($observed);
        if ($block) {
            if (($attempt['resolution_id'] ?? null) !== $block['id']) {
                return 'blocked';
            }
            if ($actual !== $block['observed']) {
                return 'manual_change';
            }
        } else if ($actual !== ($last ? self::decimal($last['value']) : null)) {
            return 'manual_change';
        }
        return $same ? 'repeat' : 'apply';
    }
}
