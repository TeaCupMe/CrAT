<?php
// Pure CLI checks. No Moodle, HTTP, database or board.
require __DIR__ . '/../pa1-demo.php';

function must_refuse(callable $run): void {
    try {
        $run();
    } catch (pa1_error $error) {
        return;
    }
    throw new RuntimeException('Unexpected acceptance');
}

function request(string $phase, string $version, string $data = ''): array {
    $input = fopen('php://memory', 'r+');
    fwrite($input, $data);
    rewind($input);
    return pa1_request(['pa1-demo.php', $phase, $version], $input);
}

$version = '11111111-1111-4111-8111-111111111111';
$other = '22222222-2222-4222-8222-222222222222';
$valid = ['laboratory_id' => PA1_LAB, 'name' => PA1_TITLE,
    'target' => 'stm32f411ceu6', 'version' => ['id' => $version]];
pa1_option([['version' => ['id' => $other]], $valid], $version);
foreach (['laboratory_id' => $other, 'name' => 'Demo', 'target' => 'stm32f103c8t6'] as $field => $value) {
    must_refuse(fn() => pa1_option([[$field => $value] + $valid], $version));
}
must_refuse(fn() => pa1_option([$valid, $valid], $version));
must_refuse(fn() => pa1_option([$valid], $other));
must_refuse(fn() => pa1_option([], $version));
must_refuse(fn() => request('student', 'invalid'));
must_refuse(fn() => request('rebind', $version));
must_refuse(fn() => request('bind', $version, "a\nb"));
must_refuse(fn() => request('bind', $version, str_repeat('a', 1025)));
pa1_check(request('bind', $version, "code\r\n") === ['bind', $version, 'code']);
foreach ([0, 971, 972, 973, 65536] as $length) {
    must_refuse(fn() => request('submit', $version, str_repeat('a', $length)));
}
if (isset($argv[1])) {
    $bytes = file_get_contents($argv[1]);
    pa1_check(request('submit', $version, $bytes) === ['submit', $version, $bytes]);
    must_refuse(fn() => request('submit', $version, $bytes . "\n"));
}
echo "PA1 demo input and catalog checks passed\n";
