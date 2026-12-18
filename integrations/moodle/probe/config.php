<?php
// Installed only into an unconfigured temporary CLI test checkout.
if (PHP_SAPI !== 'cli' || !getenv('CRAT_MOODLE_DATA')) {
    exit(1);
}
unset($CFG);
global $CFG;
$CFG = new stdClass();
$CFG->dbtype = 'pgsql';
$CFG->dblibrary = 'native';
$CFG->dbhost = '127.0.0.1';
$CFG->dbname = 'postgres';
$CFG->dbuser = 'crat';
$CFG->dbpass = getenv('CRAT_MOODLE_PASSWORD');
$CFG->prefix = 'mdl_';
$CFG->dboptions = ['dbport' => getenv('CRAT_MOODLE_PORT'), 'dbsocket' => false, 'dbpersist' => 0];
$CFG->wwwroot = 'http://127.0.0.1';
$CFG->dataroot = getenv('CRAT_MOODLE_DATA');
$CFG->admin = 'admin';
$CFG->noemailever = true;
$CFG->debug = E_ALL;
$CFG->debugdisplay = true;
require_once(__DIR__ . '/lib/setup.php');
