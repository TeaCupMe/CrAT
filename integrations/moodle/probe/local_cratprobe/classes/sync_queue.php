<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

/** @internal Bounded cron selection. Grade decisions still use the row re-read under lock. */
final class sync_queue {
    private const LIMIT = 10;
    private const RESERVED = 2;

    public static function poll(callable $sync): array {
        global $DB;
        // Only plugin-generated syncstate keys/statuses are scheduling hints. Never cast
        // the whole column to JSON: one broken row must not prevent other submissions syncing.
        // A pending acknowledgement or conflict can coexist with a previous ack or block.
        $sql = <<<'SQL'
            WITH due AS (
                SELECT id, submissionid, nexttry,
                       CASE
                           WHEN syncstate LIKE '%"pending"%' THEN 0
                           WHEN syncstate LIKE '%"ack"%' OR syncstate LIKE '%"block"%'
                             OR syncstate LIKE '%"REJECTED"%' OR syncstate LIKE '%"TECHNICAL_ERROR"%'
                             OR syncstate LIKE '%"CONFIGURATION_ERROR"%' OR syncstate LIKE '%"INCONCLUSIVE"%' THEN 3
                           WHEN nexttry = 0 THEN 1
                           ELSE 2
                       END AS lane
                  FROM {local_cratprobe_queue}
                 WHERE attemptuuid IS NOT NULL AND nexttry <= ?
            ), ranked AS (
                SELECT id, submissionid, lane,
                       ROW_NUMBER() OVER (
                           PARTITION BY lane ORDER BY CASE WHEN nexttry = 0 THEN ? ELSE nexttry END, id
                       ) AS turn
                  FROM due
            )
            SELECT id, submissionid
              FROM ranked
            ORDER BY CASE WHEN turn <= ? THEN 0 WHEN lane < 3 THEN 1 ELSE 2 END, turn, lane
            SQL;
        // Reserve two places per non-empty lane, then rotate among active lanes.
        // Periodic checks use any remaining capacity. Never select a row twice.
        $now = time();
        $rows = $DB->get_records_sql($sql, [$now, $now, self::RESERVED], 0, self::LIMIT);
        $counts = [];
        foreach ($rows as $row) {
            $delay = 60;
            try {
                $action = $sync((int)$row->submissionid);
                if (in_array($action, ['repeat', 'blocked', 'stale'], true)) {
                    $delay = 300;
                }
            } catch (\Throwable $error) {
                $action = 'deferred';
                if ($error instanceof \RuntimeException && !$error instanceof \UnexpectedValueException) {
                    $delay = min(2147483647, max($delay, (int)$error->getCode()));
                }
            }
            $DB->set_field('local_cratprobe_queue', 'nexttry', time() + $delay, ['id' => $row->id]);
            $counts[$action] = ($counts[$action] ?? 0) + 1;
        }
        return $counts;
    }
}
