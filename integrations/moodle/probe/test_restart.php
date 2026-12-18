<?php
// A separate CLI process must be able to pick up the same unconfirmed delivery.
if (PHP_SAPI !== 'cli' || !getenv('CRAT_MOODLE_DATA')) {
    exit(1);
}
define('CLI_SCRIPT', true);
require $argv[1] . '/config.php';
use local_cratprobe\outbox;

try {
    outbox::dispatch((int)$argv[2], (int)$argv[3], static function(array $item): never {
        echo hash('sha256', json_encode($item, JSON_THROW_ON_ERROR));
        throw new RuntimeException('offline');
    });
} catch (RuntimeException $error) {
    if ($error->getMessage() === 'offline') {
        exit(0);
    }
    throw $error;
}
exit(1);
