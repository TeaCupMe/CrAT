<?php
defined('MOODLE_INTERNAL') || die();

$observers = [
    ['eventname' => '\mod_assign\event\assessable_submitted',
     'callback' => '\local_cratprobe\observer::submitted'],
];
