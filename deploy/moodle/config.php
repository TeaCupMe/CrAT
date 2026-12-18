<?php
unset($CFG);
global $CFG;
$CFG = new stdClass();
$CFG->dbtype = 'pgsql';
$CFG->dblibrary = 'native';
$CFG->dbhost = 'moodle-db';
$CFG->dbname = 'moodle';
$CFG->dbuser = 'moodle';
$CFG->dbpass = getenv('MOODLE_DB_PASSWORD');
if ($CFG->dbpass === false || $CFG->dbpass === '') {
    throw new RuntimeException('MOODLE_DB_PASSWORD is required');
}
$CFG->prefix = 'mdl_';
$CFG->dboptions = ['dbpersist' => false, 'dbport' => 5432, 'dbsocket' => false];
$CFG->wwwroot = 'https://moodle.crtech.space';
$CFG->sslproxy = true;
$CFG->cookiesecure = true;
$CFG->dataroot = '/var/moodledata';
$CFG->directorypermissions = 02770;
$CFG->admin = 'admin';
require_once(__DIR__ . '/lib/setup.php');
