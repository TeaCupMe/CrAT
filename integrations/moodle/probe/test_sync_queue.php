<?php
// Execute the actual scheduling SQL against synthetic rows. No Moodle instance or network.
namespace local_cratprobe;

if (PHP_SAPI !== 'cli') {
    exit(1);
}
defined('MOODLE_INTERNAL') || define('MOODLE_INTERNAL', true);
require_once __DIR__ . '/local_cratprobe/classes/sync_queue.php';

function time(): int {
    return queue_db::$now;
}

function ensure_queue(bool $value, string $message): void {
    if (!$value) {
        throw new \RuntimeException($message);
    }
}

final class queue_db {
    public static int $now = 1800000000;
    private \PDO $sql;
    public array $next = [];

    public function __construct() {
        $this->sql = new \PDO('sqlite::memory:');
        $this->sql->exec('CREATE TABLE queue (id INTEGER PRIMARY KEY, submissionid INTEGER,
            nexttry INTEGER, attemptuuid TEXT, syncstate TEXT)');
    }

    public function add(int $id, ?string $state, int $nexttry, bool $registered = true): void {
        $this->sql->prepare('INSERT INTO queue VALUES (?, ?, ?, ?, ?)')
            ->execute([$id, 10000 + $id, $nexttry, $registered ? "attempt-$id" : null, $state]);
    }

    public function get_records_sql(string $sql, array $params, int $offset, int $limit): array {
        ensure_queue($offset === 0 && $limit === 10, 'Unexpected cron budget');
        $statement = $this->sql->prepare(str_replace('{local_cratprobe_queue}', 'queue', $sql) . " LIMIT $limit");
        foreach ($params as $index => $number) {
            $statement->bindValue($index + 1, $number, \PDO::PARAM_INT);
        }
        $statement->execute();
        return $statement->fetchAll(\PDO::FETCH_OBJ);
    }

    public function set_field(string $table, string $name, int $timestamp, array $where): void {
        ensure_queue($table === 'local_cratprobe_queue' && $name === 'nexttry', 'Unexpected queue mutation');
        $this->next[$where['id']] = $timestamp;
        $this->sql->prepare('UPDATE queue SET nexttry = ? WHERE id = ?')->execute([$timestamp, $where['id']]);
    }
}

global $DB;
$ack = '{"status":"COMPLETED","ack":2}';
$block = '{"status":"COMPLETED","block":{"id":"conflict"}}';
$pending = '{"status":"COMPLETED","ack":1,"pending":{"grade":{"revision":2}}}';
$unreported = '{"block":{"id":"previous"},"pending":{"reason":"scale_changed"}}';
$active = '{"status":"EVALUATING"}';
$now = time();

// 28 registered attempts. Previously all ten slots went to overdue repeat checks.
$DB = new queue_db();
foreach (range(1, 24) as $id) {
    $DB->add($id, $ack, $now - 600);
}
$DB->add(25, $active, $now);
$DB->add(26, $pending, $now);
$DB->add(27, $unreported, $now);
$DB->add(28, '{"status":"COMPLETED"}', $now);
$counts = sync_queue::poll(static fn(int $submission) => $submission <= 10024 ? 'repeat' : 'apply');
ensure_queue($counts === ['apply' => 4, 'repeat' => 6], 'Delayed the four unconfirmed results');
ensure_queue($DB->next[1] === $now + 300 && $DB->next[25] === $now + 60, 'Wrong repeat interval');

// Even when every lane has a backlog, both old grades and conflicts progress.
// Pending confirmation failures stay pending. Ten new rows arrive per minute.
$DB = new queue_db();
foreach (range(1, 28) as $id) {
    $DB->add($id, $id % 2 ? $ack : $block, $now - 1);
    $DB->add(100 + $id, $pending, $now);
    $DB->add(200 + $id, $active, $now);
}
for ($tick = 0; $tick < 14; $tick++) {
    foreach (range(1, 10) as $id) {
        $DB->add(300 + $tick * 10 + $id, '{"status":"QUEUED"}', 0);
    }
    $seen = [];
    $counts = sync_queue::poll(static function(int $submission) use (&$seen): string {
        $id = $submission - 10000;
        $seen[] = $id;
        if ($id < 100) {
            return $id % 2 ? 'repeat' : 'blocked';
        }
        if ($id < 200) {
            throw new \RuntimeException('temporarily unavailable', 180);
        }
        return $id < 300 ? 'pending' : 'busy';
    });
    ensure_queue(count(array_unique($seen)) === 10 && count($seen) === 10, 'Duplicate or missing poll');
    foreach (['deferred' => 2, 'busy' => 2, 'pending' => 2, 'repeat' => 1, 'blocked' => 1] as $action => $minimum) {
        ensure_queue(($counts[$action] ?? 0) >= $minimum, "Starvation of $action at minute $tick");
    }
    queue_db::$now += 60;
}
foreach (range(1, 28) as $id) {
    ensure_queue(isset($DB->next[$id], $DB->next[100 + $id], $DB->next[200 + $id], $DB->next[300 + $id]),
        "Unvisited row $id");
}

// One bad state must not break selection. Never poll unregistered or future work.
$DB = new queue_db();
$now = time();
$DB->add(1, null, 0, false);
$DB->add(2, $active, $now + 60);
$DB->add(3, $pending, $now - 1);
$DB->add(4, '{broken', $now);
$DB->add(5, null, $now);
$DB->add(6, $block, $now);
$DB->add(7, $ack, $now);
$counts = sync_queue::poll(static fn(int $submission) => match ($submission) {
    10003 => throw new \RuntimeException('Retry-After', 480),
    10004 => throw new \JsonException('bad state'),
    10005 => throw new \UnexpectedValueException('HTTP', 409),
    10006 => 'blocked',
    10007 => 'stale',
});
ensure_queue(array_sum($counts) === 5 && $counts['deferred'] === 3, 'Unexpected due rows');
ensure_queue($DB->next[3] === $now + 480 && $DB->next[4] === $now + 60 && $DB->next[5] === $now + 60,
    'Retry-After must be distinguished from an HTTP status');
ensure_queue($DB->next[6] === $now + 300 && $DB->next[7] === $now + 300, 'Wrong stable delay');
ensure_queue(!isset($DB->next[1]) && !isset($DB->next[2]), 'Polled an ineligible submission');
ensure_queue(sync_queue::poll(static fn(int $submission) => 'repeat') === [], 'Retried immediately');
queue_db::$now += 60;
ensure_queue(sync_queue::poll(static fn(int $submission) => 'pending') === ['pending' => 3], 'Retried too early');
// With no competing work, recurring checks may consume the whole budget.
$DB = new queue_db();
foreach (range(1, 11) as $id) {
    $DB->add($id, $ack, time());
}
ensure_queue(sync_queue::poll(static fn(int $submission) => 'repeat') === ['repeat' => 10], 'Wasted spare capacity');
ensure_queue(sync_queue::poll(static fn(int $submission) => 'repeat') === ['repeat' => 1], 'Lost the eleventh row');
echo "Moodle sync fairness passed\n";
