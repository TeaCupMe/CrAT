<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

/** Server-side K4 transport. All connection settings come exclusively from the administrator. */
final class lms_client {
    public function __construct(private readonly string $origin,
            #[\SensitiveParameter] private readonly string $token,
            private readonly ?string $cafile = null) {
        if (!preg_match('~\Ahttps://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?\z~', $origin) ||
                !preg_match('/\A[A-Za-z0-9._~-]+\z/', $token)) {
            throw new \InvalidArgumentException('Invalid CrAT connection settings');
        }
    }

    public static function configured(): self {
        global $CFG;
        return new self($CFG->cratprobeorigin ?? '', $CFG->cratprobetoken ?? '', $CFG->cratprobecafile ?? null);
    }

    public function submit(array $item): array {
        $meta = $item['metadata'];
        $bytes = firmware::decode($item);
        $boundary = 'crat-' . bin2hex(random_bytes(24));
        $body = "--$boundary\r\nContent-Disposition: form-data; name=\"metadata\"\r\n" .
            "Content-Type: application/json\r\n\r\n" . json_encode($meta, JSON_THROW_ON_ERROR) .
            "\r\n--$boundary\r\nContent-Disposition: form-data; name=\"firmware\"; filename=\"image.bin\"\r\n" .
            "Content-Type: application/octet-stream\r\n\r\n" . $bytes . "\r\n--$boundary--\r\n";
        return self::receipt($meta, ...$this->request('attempts', $body, $boundary), id: null);
    }

    private static function path(array $meta, string $id, string $suffix = ''): string {
        if (!self::uuid($id)) {
            throw new \InvalidArgumentException('Invalid attempt UUID');
        }
        $query = http_build_query([
            'course_id' => $meta['course_id'],
            'assignment_id' => $meta['assignment_id'],
            'student_id' => $meta['student_id'],
        ], '', '&', PHP_QUERY_RFC3986);
        return "attempts/$id$suffix?$query";
    }

    public function get(array $meta, string $id): array {
        return self::receipt($meta, ...$this->request(self::path($meta, $id)), id: $id);
    }

    public function report(array $meta, string $id, int $revision): array {
        $reply = self::document(...$this->request(self::path($meta, $id, '/report')));
        return self::verified_report($id, $revision, $reply);
    }

    public static function verified_report(string $id, int $revision, array $reply): array {
        $reply += ['mode' => 'educational', 'criteria' => [], 'details' => []];
        if (($reply['schema_version'] ?? null) !== '1.0' ||
                ($reply['attempt_id'] ?? null) !== $id || ($reply['revision'] ?? null) !== $revision ||
                !in_array($reply['mode'] ?? null, ['minimal', 'educational', 'extended'], true) ||
                !is_array($reply['criteria'] ?? null) || !is_array($reply['details'] ?? null) ||
                ($reply['mode'] === 'minimal' && $reply['criteria']) ||
                ($reply['mode'] !== 'extended' && $reply['details'])) {
            throw new \UnexpectedValueException('Unexpected CrAT report');
        }
        foreach ($reply['criteria'] as $criterion) {
            foreach (['name', 'earned', 'maximum'] as $key) {
                if (!is_string($criterion[$key] ?? null)) {
                    throw new \UnexpectedValueException('Invalid public criterion');
                }
            }
            foreach (['expected', 'actual', 'explanation'] as $key) {
                if (isset($criterion[$key]) && !is_string($criterion[$key])) {
                    throw new \UnexpectedValueException('Invalid public explanation');
                }
            }
        }
        foreach ($reply['details'] as $detail) {
            if (!is_string($detail['name'] ?? null) || !is_string($detail['value'] ?? null) ||
                    !in_array($detail['kind'] ?? null, ['chart', 'timing', 'measurement'], true)) {
                throw new \UnexpectedValueException('Invalid public measurement');
            }
        }
        return $reply;
    }

    public function post(string $route, #[\SensitiveParameter] array $data): array {
        if (!in_array($route, ['teacher-links', 'check-catalog', 'bindings', 'grade-approvals', 'resolution-approvals', 'access-revocations'], true) &&
                !preg_match('~\Aattempts/[0-9a-f-]{36}/(conflicts|conflict-observations|acknowledgements)\z~i', $route)) {
            throw new \InvalidArgumentException('Invalid CrAT route');
        }
        return self::document(...$this->request($route, json_encode($data, JSON_THROW_ON_ERROR)));
    }

    public static function uuid(string $id): bool {
        return (bool)preg_match('/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/Di', $id);
    }

    private function request(string $route, #[\SensitiveParameter] ?string $body = null, ?string $boundary = null): array {
        $ch = curl_init($this->origin . '/api/v1/lms/' . $route);
        if ($this->cafile) {
            curl_setopt($ch, CURLOPT_CAINFO, $this->cafile);
        }
        $request = ['Accept: application/json', 'Authorization: Bearer ' . $this->token];
        if ($body !== null) {
            $request[] = $boundary ? "Content-Type: multipart/form-data; boundary=$boundary" : 'Content-Type: application/json';
            curl_setopt($ch, CURLOPT_POSTFIELDS, $body);
        }
        $headers = [];
        $data = '';
        $ok = curl_setopt_array($ch, [
            CURLOPT_HTTPHEADER => $request,
            CURLOPT_CONNECTTIMEOUT => 5,
            CURLOPT_TIMEOUT => $route === 'access-revocations' ? 2 : 30,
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
        return [curl_getinfo($ch, CURLINFO_RESPONSE_CODE), $headers, $data];
    }

    private static function document(int $status, array $headers, string $data): array {
        $reply = self::decode($status, $headers, $data);
        if ($status !== 200 || !is_array($reply) || isset($reply['code']) || ($reply['schema_version'] ?? null) !== '1.0') {
            throw new \UnexpectedValueException("Unconfirmed CrAT operation (HTTP $status)", $status);
        }
        return $reply;
    }

    private static function decode(int $status, array $headers, string $data): mixed {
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
        return json_decode($data, true, 32, JSON_THROW_ON_ERROR);
    }

    /** Only confirmed registration conflicts can block an outbox row. */
    public static function receipt(array $meta, int $status, array $headers, string $data, ?string $id): array {
        $reply = self::decode($status, $headers, $data);
        $requestid = $headers['x-request-id'];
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
