<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

/** The transfer cap belongs to laboratory 1, not to the MCU's total Flash size. */
final class firmware {
    public const MAX_BYTES = 65536;

    public static function check_size(int $size): void {
        if ($size < 1 || $size > self::MAX_BYTES) {
            throw new \UnexpectedValueException('Expected 1 to ' . self::MAX_BYTES . ' firmware bytes');
        }
    }

    /** Check the immutable K4 snapshot before delivery, including after a restart. */
    public static function decode(array $item): string {
        $hex = $item['firmware_hex'] ?? null;
        $file = $item['metadata']['firmware'] ?? null;
        if (!is_string($hex) || strlen($hex) % 2 || strlen($hex) > 2 * self::MAX_BYTES ||
                !ctype_xdigit($hex)) {
            throw new \UnexpectedValueException('Invalid firmware encoding or length');
        }
        $bytes = hex2bin($hex);
        if ($bytes === false || strlen($bytes) !== ($file['size_bytes'] ?? null) ||
                hash('sha256', $bytes) !== ($file['sha256'] ?? null)) {
            throw new \UnexpectedValueException('Invalid firmware snapshot');
        }
        return $bytes;
    }
}
