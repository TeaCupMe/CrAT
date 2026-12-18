<?php
// A failed or partial installation must not be overwritten automatically.
if (PHP_SAPI !== 'cli') {
    exit(1);
}
putenv('PGPASSWORD=' . getenv('MOODLE_DB_PASSWORD'));
$conn = pg_connect('host=moodle-db dbname=moodle user=moodle');
if (!$conn) {
    exit(1);
}
$state = pg_query($conn, "SELECT to_regclass('public.mdl_config') AS tbl");
if (pg_fetch_assoc($state)['tbl'] !== null) {
    $installed = pg_query($conn, "SELECT 1 FROM mdl_config WHERE name = 'version'");
    $admin = pg_query($conn, "SELECT 1 FROM mdl_user u JOIN mdl_config c ON c.name = 'siteadmins'
        WHERE u.id::text = ANY(string_to_array(c.value, ',')) AND u.deleted = 0 AND u.suspended = 0");
    if (!$installed || !$admin || !pg_num_rows($installed) || !pg_num_rows($admin)) {
        fwrite(STDERR, "Incomplete Moodle database. Check logs before recovery.\n");
        exit(1);
    }
    echo "Moodle already installed.\n";
    exit(0);
}
pg_close($conn);
putenv('PGPASSWORD');
$argv = [
    'admin/cli/install_database.php', '--agree-license',
    '--adminuser=admin', '--noreplyemail=noreply@crtech.space', '--adminemail=' . getenv('MOODLE_ADMIN_EMAIL'),
    '--adminpass=' . getenv('MOODLE_ADMIN_PASSWORD'), '--fullname=CrAT LMS', '--shortname=CrAT',
];
$argc = count($argv);
$_SERVER['argv'] = $argv;
$_SERVER['argc'] = $argc;
require '/var/www/html/admin/cli/install_database.php';
