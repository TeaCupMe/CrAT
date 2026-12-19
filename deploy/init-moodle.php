<?php
// A failed or partial installation must not be overwritten automatically.
if (PHP_SAPI !== 'cli') {
    exit(1);
}

// Allow SQL checks to run in isolation without invoking the installer.
if (realpath($_SERVER['SCRIPT_FILENAME'] ?? '') !== __FILE__) {
    return;
}

// The installer exits the PHP process. Keep secrets out of the command line
// and let the parent verify its exit status before clearing the marker.
if (($argv[1] ?? '') === '--install') {
    $argv = [
        'admin/cli/install_database.php', '--agree-license',
        '--adminuser=admin', '--noreplyemail=noreply@crtech.space', '--adminemail=' . getenv('MOODLE_ADMIN_EMAIL'),
        '--adminpass=' . getenv('MOODLE_ADMIN_PASSWORD'), '--fullname=CrAT LMS', '--shortname=CrAT',
    ];
    $argc = count($argv);
    $_SERVER['argv'] = $argv;
    $_SERVER['argc'] = $argc;
    require '/var/www/html/admin/cli/install_database.php';
    exit(1);
}

function installation_state(\PgSql\Connection $db): string {
    $tables = pg_query($db, "SELECT tablename FROM pg_tables
        WHERE schemaname = current_schema() AND left(tablename, 4) = 'mdl_'");
    if (!$tables) {
        return 'incomplete';
    }
    $names = pg_fetch_all_columns($tables);
    if (!$names) {
        return 'empty';
    }
    if (array_diff(['mdl_config', 'mdl_user'], $names)) {
        return 'incomplete';
    }
    // Older deployments have no marker. Moodle creates version and admin
    // during core installation, before plugins, password and activation.
    $ready = pg_query($db, "SELECT 1
        FROM mdl_user u JOIN mdl_config c ON c.name = 'siteadmins'
        WHERE u.id::text = ANY(string_to_array(c.value, ','))
          AND u.deleted = 0 AND u.suspended = 0
          AND u.password <> 'adminsetuppending'
          AND EXISTS (SELECT 1 FROM mdl_config WHERE name = 'version' AND value <> '')
          AND EXISTS (SELECT 1 FROM mdl_config WHERE name = 'rolesactive' AND value = '1')
          AND NOT EXISTS (SELECT 1 FROM mdl_config WHERE name = 'upgraderunning' AND value <> '0')
        LIMIT 1");
    return $ready && pg_num_rows($ready) ? 'ready' : 'incomplete';
}

$marker = '/var/moodledata/.crat-installing';
if (file_exists($marker)) {
    fwrite(STDERR, "Interrupted Moodle installation. Check database and moodledata before recovery.\n");
    exit(1);
}

putenv('PGPASSWORD=' . getenv('MOODLE_DB_PASSWORD'));
$conn = pg_connect('host=moodle-db dbname=moodle user=moodle');
putenv('PGPASSWORD');
if (!$conn) {
    exit(1);
}
$state = installation_state($conn);
if ($state === 'ready') {
    // The old image did not include the plugin. Use Moodle's own upgrade
    // path before either Apache or cron can observe a partially upgraded site.
    pg_close($conn);
    $upgrade = proc_open([PHP_BINARY, '/var/www/html/admin/cli/upgrade.php',
        '--non-interactive'], [STDIN, STDOUT, STDERR], $pipes);
    exit($upgrade ? proc_close($upgrade) : 1);
}
if ($state !== 'empty' || !($file = fopen($marker, 'x'))) {
    fwrite(STDERR, "Incomplete Moodle database or installation already running. Check logs.\n");
    exit(1);
}
fclose($file);
$installer = proc_open([PHP_BINARY, __FILE__, '--install'], [STDIN, STDOUT, STDERR], $pipes);
if (!$installer || proc_close($installer) !== 0 || installation_state($conn) !== 'ready' || !unlink($marker)) {
    fwrite(STDERR, "Moodle installation incomplete. Check logs before recovery.\n");
    exit(1);
}
