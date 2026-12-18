<?php
// Run by piping this file into the moodle-init service on a test installation.
if (PHP_SAPI !== 'cli') {
    exit(1);
}
require '/opt/crat-init.php';
putenv('PGPASSWORD=' . getenv('MOODLE_DB_PASSWORD'));
$db = pg_connect('host=moodle-db dbname=moodle user=moodle');
putenv('PGPASSWORD');
if (!$db || !pg_query($db, 'BEGIN')) {
    exit(1);
}
function check_state(\PgSql\Connection $db, string $sql, string $expected): void {
    if (!pg_query($db, $sql) || installation_state($db) !== $expected) {
        throw new RuntimeException("Expected $expected");
    }
}
try {
    // Resolve all unqualified relations in a new schema and roll it back.
    $schema = 'review_' . bin2hex(random_bytes(8));
    check_state($db, "CREATE SCHEMA $schema; SET LOCAL search_path TO $schema", 'empty');
    check_state($db, 'CREATE TABLE mdl_config (name text, value text)', 'incomplete');
    check_state($db, "CREATE TABLE mdl_user (id bigint, username text, password text, deleted int, suspended int);
        INSERT INTO mdl_user VALUES (2, 'admin', 'adminsetuppending', 0, 0);
        INSERT INTO mdl_config VALUES ('version','test'), ('siteadmins','2')", 'incomplete');
    check_state($db, "UPDATE mdl_user SET password = 'configured'", 'incomplete');
    check_state($db, "INSERT INTO mdl_config VALUES ('rolesactive','1')", 'ready');
    check_state($db, "UPDATE mdl_user SET username = 'operator'", 'ready');
    check_state($db, "INSERT INTO mdl_config VALUES ('upgraderunning','1')", 'incomplete');
    check_state($db, "DELETE FROM mdl_config WHERE name = 'upgraderunning';
        UPDATE mdl_user SET suspended = 1", 'incomplete');
    check_state($db, "INSERT INTO mdl_user VALUES (3, 'admin', 'configured', 0, 0)", 'incomplete');
    check_state($db, "UPDATE mdl_config SET value = '2,3' WHERE name = 'siteadmins'", 'ready');
    echo "Moodle installation state checks passed.\n";
} finally {
    pg_query($db, 'ROLLBACK');
}
