<?php
// Fast contract checks without installing Moodle.
if (PHP_SAPI !== 'cli') {
    exit(1);
}
define('MOODLE_INTERNAL', true);
require __DIR__ . '/local_cratprobe/classes/delivery.php';
require __DIR__ . '/local_cratprobe/classes/outbox.php';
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
