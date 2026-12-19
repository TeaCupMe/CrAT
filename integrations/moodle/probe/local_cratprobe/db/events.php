<?php
defined('MOODLE_INTERNAL') || die();

$observers = [
    ['eventname' => '\mod_assign\event\assessable_submitted',
     'callback' => '\local_cratprobe\observer::submitted'],
];

foreach ([
    'role_unassigned',
    'role_assigned',
    'user_updated',
    'user_deleted',
    'user_enrolment_deleted',
    'user_enrolment_updated',
    'role_capabilities_updated',
    'capability_assigned',
    'capability_unassigned',
    'role_deleted',
] as $name) {
    $observers[] = ['eventname' => '\core\event\\' . $name, 'callback' => '\local_cratprobe\observer::access_changed'];
}
