<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

/** CLI transport for the outbox. Both settings come exclusively from the administrator. */
final class lms_client {
    public function __construct(private readonly string $origin,
            #[\SensitiveParameter] private readonly string $token) {
        if (!preg_match('~\Ahttps://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?\z~', $origin) ||
                !preg_match('/\A[A-Za-z0-9._~-]+\z/', $token)) {
            throw new \InvalidArgumentException('Invalid CrAT connection settings');
        }
    }

    public function submit(array $item): array {
        $meta = $item['metadata'];
        $hex = $item['firmware_hex'];
        if (!is_string($hex) || strlen($hex) > 131072 || strlen($hex) % 2 || !ctype_xdigit($hex)) {
            throw new \UnexpectedValueException('Invalid firmware encoding or length');
        }
        $bytes = hex2bin($hex);
        if (strlen($bytes) !== $meta['firmware']['size_bytes'] ||
                hash('sha256', $bytes) !== $meta['firmware']['sha256']) {
            throw new \UnexpectedValueException('Invalid firmware snapshot');
        }
        $boundary = 'crat-' . bin2hex(random_bytes(24));
        $body = "--$boundary\r\nContent-Disposition: form-data; name=\"metadata\"\r\n" .
            "Content-Type: application/json\r\n\r\n" . json_encode($meta, JSON_THROW_ON_ERROR) .
            "\r\n--$boundary\r\nContent-Disposition: form-data; name=\"firmware\"; filename=\"image.bin\"\r\n" .
            "Content-Type: application/octet-stream\r\n\r\n" . $bytes . "\r\n--$boundary--\r\n";
        return $this->request($meta, '', $body, $boundary);
    }

    public function get(array $meta, string $id): array {
        if (!self::uuid($id)) {
            throw new \InvalidArgumentException('Invalid attempt UUID');
        }
        $query = http_build_query([
            'course_id' => $meta['course_id'],
            'assignment_id' => $meta['assignment_id'],
            'student_id' => $meta['student_id'],
        ], '', '&', PHP_QUERY_RFC3986);
        return $this->request($meta, "/$id?$query", null, null, $id);
    }

    private static function uuid(string $id): bool {
        return (bool)preg_match('/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/Di', $id);
    }

    private function request(array $meta, string $suffix, ?string $body, ?string $boundary,
            ?string $id = null): array {
        $ch = curl_init($this->origin . '/api/v1/lms/attempts' . $suffix);
        $request = ['Accept: application/json', 'Authorization: Bearer ' . $this->token];
        if ($body !== null) {
            $request[] = "Content-Type: multipart/form-data; boundary=$boundary";
            curl_setopt($ch, CURLOPT_POSTFIELDS, $body);
        }
        $headers = [];
        $data = '';
        $ok = curl_setopt_array($ch, [
            CURLOPT_HTTPHEADER => $request,
            CURLOPT_CONNECTTIMEOUT => 5,
            CURLOPT_TIMEOUT => 30,
            CURLOPT_FOLLOWLOCATION => false,
            CURLOPT_SSL_VERIFYPEER => true,
            CURLOPT_SSL_VERIFYHOST => 2,
            CURLOPT_HEADERFUNCTION => static function($ch, string $line) use (&$headers): int {
                if (str_starts_with($line, 'HTTP/')) {
                    $headers = [];
                } else if (str_contains($line, ':')) {
                    [$key, $value] = explode(':', $line, 2);
                    $headers[strtolower($key)] = trim($value);
                }
                return strlen($line);
            },
            CURLOPT_WRITEFUNCTION => static function($ch, string $chunk) use (&$data): int {
                if (strlen($data) + strlen($chunk) > 262144) {
                    return 0;
                }
                $data .= $chunk;
                return strlen($chunk);
            },
        ]);
        if (!$ok || curl_exec($ch) !== true) {
            throw new \RuntimeException('CrAT transport failed');
        }
        return self::receipt($meta, curl_getinfo($ch, CURLINFO_RESPONSE_CODE), $headers, $data, $id);
    }

    /** Only confirmed registration conflicts can block an outbox row. */
    public static function receipt(array $meta, int $status, array $headers, string $data, ?string $id): array {
        $requestid = $headers['x-request-id'] ?? '';
        $media = explode(';', $headers['content-type'] ?? '')[0];
        if (!self::uuid($requestid) || strtolower(trim($media)) !== 'application/json' ||
                !in_array('no-store', array_map('trim', explode(',', strtolower($headers['cache-control'] ?? ''))), true)) {
            throw new \UnexpectedValueException('Invalid CrAT response headers');
        }
        if (in_array($status, [429, 503], true)) {
            $delay = $headers['retry-after'] ?? '';
            $seconds = ctype_digit($delay) ? (int)$delay : max(0, (int)strtotime($delay) - time());
            throw new \RuntimeException("Retry later (HTTP $status, request $requestid)", $seconds);
        }
        $reply = json_decode($data, true, 32, JSON_THROW_ON_ERROR);
        if (is_array($reply) && $status === 409 && $id === null && ($reply['request_id'] ?? null) === $requestid &&
                in_array($reply['code'] ?? null, ['binding_mismatch', 'submission_conflict'], true)) {
            return ['code' => $reply['code']];
        }
        if ($status !== 200 || !is_array($reply) || isset($reply['code']) ||
                !outbox::matches($meta, $reply) || ($id !== null && $reply['id'] !== $id)) {
            throw new \UnexpectedValueException("Unconfirmed attempt (HTTP $status, request $requestid)");
        }
        return $reply;
    }
}
