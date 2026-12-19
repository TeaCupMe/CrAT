<?php
// Fast contract checks without installing Moodle.
if (PHP_SAPI !== 'cli') {
    exit(1);
}
define('MOODLE_INTERNAL', true);
require __DIR__ . '/local_cratprobe/classes/firmware.php';
require __DIR__ . '/local_cratprobe/classes/delivery.php';
require __DIR__ . '/local_cratprobe/classes/outbox.php';
require __DIR__ . '/local_cratprobe/classes/lms_client.php';
use local_cratprobe\lms_client;
use local_cratprobe\firmware;
use local_cratprobe\delivery;
use local_cratprobe\outbox;

function check_action(string $wanted, string $actual): void {
    if ($wanted !== $actual) {
        throw new RuntimeException("Expected $wanted, received $actual");
    }
}
$f = json_decode(file_get_contents(dirname(__DIR__, 3) . '/examples/contracts/moodle.json'),
    true, 512, JSON_THROW_ON_ERROR);
$first = $f['attempts'][0];
$meta = $f['submissions'][0]['metadata'];
if (!outbox::matches($meta, $first)) {
    throw new RuntimeException('Rejected a valid registration receipt');
}
foreach (['address' => $f['attempts'][1]['address'], 'id' => 'invalid',
        'check_version_id' => $f['attempts'][1]['check_version_id'],
        'schema_version' => '2.0', 'status' => 'UNKNOWN', 'grade' => null] as $key => $value) {
    if (outbox::matches($meta, [$key => $value] + $first)) {
        throw new RuntimeException("Accepted invalid registration field $key");
    }
}
$grade = $first['grade'];
foreach ([false, [], ['value' => 10] + $grade, ['value' => '100.000000000000000001'] + $grade,
        ['scale' => ['maximum' => '0']] + $grade, ['revision' => 0] + $grade, ['extra' => 1] + $grade] as $bad) {
    if (outbox::matches($meta, ['grade' => $bad] + $first)) {
        throw new RuntimeException('Accepted malformed grade');
    }
}
foreach ([['extra' => true], ['address' => ['extra' => '1'] + $first['address']],
        ['iteration' => 1], ['current_test' => 'unknown'], ['resolution_id' => 'invalid']] as $bad) {
    if (outbox::matches($meta, $bad + $first)) {
        throw new RuntimeException('Accepted malformed receipt');
    }
}
function reject_response(callable $operation): void {
    try {
        $operation();
    } catch (UnexpectedValueException | InvalidArgumentException | JsonException $e) {
        return;
    }
    throw new RuntimeException('Accepted invalid CrAT transport data');
}
// Both F103 and F411 are limited to 64 KiB for laboratory 1. The server
// validates vectors against the original binding, never a client MCU hint.
foreach ([0x20005000, 0x20020000] as $stack) {
    $bytes = str_pad(pack('VV', $stack, 0x08000009), 65536, "\0");
    firmware::check_size(strlen($bytes));
    $descriptor = ['size_bytes' => strlen($bytes), 'sha256' => hash('sha256', $bytes)];
    $item = ['metadata' => ['firmware' => $descriptor], 'firmware_hex' => bin2hex($bytes)];
    if (firmware::decode($item) !== $bytes) {
        throw new RuntimeException('Firmware bytes changed');
    }
    foreach (['', '0', 'gg', 'ff' . $item['firmware_hex'], str_repeat('ab', 65536)] as $bad) {
        reject_response(fn() => firmware::decode(['firmware_hex' => $bad] + $item));
    }
}
reject_response(fn() => firmware::check_size(0));
reject_response(fn() => firmware::check_size(65537));
$headers = [
    'x-request-id' => '07032dbb-3300-474f-8006-50bd62036245',
    'content-type' => 'application/json; charset=utf-8',
    'cache-control' => 'private, no-store',
];
$json = json_encode($first, JSON_THROW_ON_ERROR);
foreach ([null, $first['id']] as $id) {
    if (lms_client::receipt($meta, 200, $headers, $json, $id) !== $first) {
        throw new RuntimeException('Registration result changed');
    }
}
$conflict = json_encode(['request_id' => $headers['x-request-id'], 'code' => 'submission_conflict']);
check_action('submission_conflict', lms_client::receipt($meta, 409, $headers, $conflict, null)['code']);
foreach ([
    [409, $headers, $conflict, $first['id']],
    [409, ['x-request-id' => $first['id']] + $headers, $conflict, null],
    [302, $headers, $json, null],
    [200, $headers, $json, $f['attempts'][1]['id']],
    [200, $headers, '{"incomplete"', null],
    [200, ['cache-control' => 'public'] + $headers, $json, null],
    [200, ['content-type' => 'text/html'] + $headers, $json, null],
    [200, $headers, json_encode(['code' => 'binding_mismatch'] + $first), null],
] as $args) {
    reject_response(fn() => lms_client::receipt($meta, ...$args));
}
foreach ([503, 429] as $status) {
    try {
        lms_client::receipt($meta, $status, ['retry-after' => '60'] + $headers, $conflict, null);
        throw new LogicException('Transient response accepted');
    } catch (RuntimeException $error) {
        if ($error->getCode() !== 60) {
            throw $error;
        }
    }
}
foreach (['http://localhost', 'https://user@example.org', 'https://test/other', "https://host\n"] as $url) {
    reject_response(fn() => new lms_client($url, 'test'));
}
reject_response(fn() => new lms_client('https://localhost', "token\r\nBad: value"));
$client = new lms_client('https://localhost', 'test');
reject_response(fn() => $client->submit(['firmware_hex' => '00'] + $f['submissions'][0]));
reject_response(fn() => $client->get($meta, '../other'));
// K4 defaults can be omitted, but no report may escape its attempt, revision or visibility mode.
$report = $f['report'];
$id = $report['attempt_id'];
check_action('GPIO', lms_client::verified_report($id, 2, $report)['criteria'][0]['name']);
$detail = ['name' => 'PA5', 'kind' => 'measurement', 'value' => 'HIGH'];
$extended = ['mode' => 'extended', 'details' => [$detail]] + $report;
check_action('HIGH', lms_client::verified_report($id, 2, $extended)['details'][0]['value']);
foreach ([['mode' => 'minimal'], ['attempt_id' => $f['attempts'][1]['id']], ['revision' => 1],
        ['details' => [$detail]], ['criteria' => [[]]], ['mode' => 'extended', 'details' => [[]]]] as $bad) {
    reject_response(fn() => lms_client::verified_report($id, 2, $bad + $report));
}
reject_response(fn() => $client->post('attempts/../conflicts', []));
$pending = ['last' => $f['corrected']['grade'], 'pending' => $f['ack']];
$confirmed = delivery::confirmed($id, $pending, $f['delivery']);
if ($confirmed !== ['last' => $pending['last'], 'ack' => 2]) {
    throw new RuntimeException('Acknowledgement state changed');
}
foreach ([['attempt_id' => $f['attempts'][1]['id']], ['acknowledged_revision' => 1],
        ['acknowledged_revision' => 3], ['current_revision' => 1], ['conflict_id' => $id]] as $bad) {
    reject_response(fn() => delivery::confirmed($id, $pending, $bad + $f['delivery']));
}
$pending = ['pending' => $f['conflict']];
reject_response(fn() => delivery::confirmed($id, $pending, $f['delivery']));
$confirmed = delivery::confirmed($id, $pending, ['conflict_id' => $id] + $f['delivery']);
check_action('manual_change', $confirmed['block']['reason']);
check_action($id, $confirmed['block']['id']);
check_action('77', $confirmed['block']['observed']);
check_action($pending['pending']['grade']['value'], $confirmed['block']['proposal']['value']);
$a = $first['address'];
$new = $f['corrected'];
$last = $first['grade'];
// K8 sends the server's actual getLmsAttempt serialization for the second revision.
if (($argv[1] ?? '') === '--ack') {
    $attempt = json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR);
    check_action('apply', delivery::decide($a, $attempt, $last, $last['value'], '100'));
    echo json_encode([
        'schema_version' => '1.0',
        'address' => $a,
        'grade' => $attempt['grade'],
    ], JSON_THROW_ON_ERROR);
    exit(0);
}
check_action('apply', delivery::decide($a, $first, null, null, '100.000'));
check_action('repeat', delivery::decide($a, $first, $last, '85.00000', '100'));
check_action('apply', delivery::decide($a, $new, $last, '85', '100'));
check_action('stale', delivery::decide($a, $first, $new['grade'], '90', '100'));
check_action('manual_change', delivery::decide($a, $new, $last, '77', '100'));
check_action('manual_change', delivery::decide($a, $new, $last, null, '100'));
check_action('scale_changed', delivery::decide($a, $new, $last, '85', '5'));
$block = ['id' => 'conflict', 'observed' => '77'];
check_action('blocked', delivery::decide($a, $new, $last, '77', '100', $block));
$scale = $block + ['proposal' => $new['grade'], 'current_scale' => ['maximum' => '5']];
$scale['observed'] = '4';
check_action('blocked', delivery::decide($a, $new, $last, '4', '5', $scale));
check_action('scale_changed', delivery::decide($a, $new, $last, '3.5', '5', $scale));
check_action('scale_changed', delivery::decide($a, $new, $last, '4', '10', $scale));
check_action('manual_change', delivery::decide($a, $new, $last, '4', '100', $scale));
$resolved = $new;
$resolved['resolution_id'] = $block['id'];
$resolved['grade'] = ['revision' => 3, 'value' => '4.25', 'scale' => ['maximum' => '5']];
check_action('apply', delivery::decide($a, $resolved, $last, '4', '5', $scale));
check_action('manual_change', delivery::decide($a, $resolved, $last, '3.5', '5', $scale));
check_action('scale_changed', delivery::decide($a, $resolved, $last, '4', '10', $scale));
$new['resolution_id'] = $block['id'];
check_action('apply', delivery::decide($a, $new, $last, '77.00', '100', $block));
check_action('manual_change', delivery::decide($a, $new, $last, '78', '100', $block));
$first['grade']['value'] = '82.00';
check_action('revision_conflict', delivery::decide($a, $first, $last, '85', '100'));
try {
    delivery::decide($a, $f['attempts'][1], null, null, '100');
    throw new RuntimeException('Accepted another submission');
} catch (InvalidArgumentException $e) {
    echo "Moodle delivery contract passed\n";
}

if (extension_loaded('pdo_sqlite')) {
    require __DIR__ . '/test_sync_queue.php';
}
