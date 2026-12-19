<?php
// Injected through stdin by exchange.py only on a disposable Compose installation.
use core\session\manager;
use local_cratprobe\binding;
use local_cratprobe\lms_client;
use local_cratprobe\synchronizer;

if (PHP_SAPI !== 'cli' || !defined('CRAT_TRIAL')) {
    exit(1);
}
define('CLI_SCRIPT', true);
define('CLI_MAINTENANCE', true);
require '/var/www/html/config.php';
require_once $CFG->libdir . '/testing/generator/lib.php';
require_once $CFG->dirroot . '/mod/assign/locallib.php';
require_once $CFG->libdir . '/gradelib.php';
$CFG->noemailever = true;

function check_exchange(bool $ok, string $message): void {
    if (!$ok) {
        throw new RuntimeException($message);
    }
}
function result(array $data): void {
    echo 'CRAT_TEST=' . json_encode($data, JSON_THROW_ON_ERROR) . PHP_EOL;
    exit(0);
}

function check_report_access($cm, $row, $student, int $other, int $revision, bool $extended): array {
    $meta = json_decode($row->payload, true, 32, JSON_THROW_ON_ERROR)['metadata'];
    $report = lms_client::configured()->report($meta, $row->attemptuuid, $revision);
    if ($extended) {
        check_exchange($report['mode'] === 'extended' && count($report['criteria']) === 1 &&
            $report['criteria'][0]['name'] === 'Инициализация', 'Incorrect extended report scope');
        check_exchange(count($report['details']) === 1 && $report['details'][0]['kind'] === 'timing' &&
            !empty($report['details'][0]['value']), 'Missing authorized UART timing');
    } else {
        check_exchange($report['mode'] === 'educational' && count($report['criteria']) === 2 &&
            empty($report['details']), 'Check the public criteria filter');
    }
    manager::set_user($student);
    $owned = \local_cratprobe\student_report::read($cm, (int)$row->submissionid);
    check_exchange($owned['report'] === $report, 'Owner could not read their public report');
    manager::set_user(get_complete_user_data('id', $other));
    $denied = false;
    try {
        \local_cratprobe\student_report::read($cm, (int)$row->submissionid);
    } catch (\dml_missing_record_exception $error) {
        $denied = true;
    }
    check_exchange($denied, 'Another student accessed the report');
    manager::set_user(get_admin());
    return $owned['attempt']['grade'];
}

manager::set_user(get_admin());
$input = json_decode(base64_decode(CRAT_TRIAL, true), true, 32, JSON_THROW_ON_ERROR);
if ($input['phase'] === 'configure') {
    $gen = new testing_data_generator();
    $tag = bin2hex(random_bytes(5));
    $course = $gen->create_course(['shortname' => 'crat' . $tag]);
    $teacher = $gen->create_user(['username' => 'teacher' . $tag]);
    $student = $gen->create_user(['username' => 'student' . $tag]);
    $other = $gen->create_user(['username' => 'other' . $tag]);
    $gen->enrol_user($teacher->id, $course->id, 'editingteacher');
    $gen->enrol_user($student->id, $course->id, 'student');
    $gen->enrol_user($other->id, $course->id, 'student');
    $module = $gen->create_module('assign', [
        'course' => $course->id, 'name' => 'CrAT exchange ' . $tag, 'grade' => 100,
        'submissiondrafts' => 1, 'attemptreopenmethod' => 'manual', 'maxattempts' => 3,
        'assignsubmission_file_enabled' => 1, 'assignsubmission_file_maxfiles' => 1,
        'assignsubmission_file_maxsizebytes' => 1048576, 'assignsubmission_onlinetext_enabled' => 0,
        'assignfeedback_comments_enabled' => 0, 'sendstudentnotifications' => 0,
    ]);
    $cm = get_coursemodule_from_instance('assign', $module->id, $course->id, false, MUST_EXIST);
    manager::set_user($teacher);
    binding::link($cm, $input['code']);
    $options = binding::catalog($cm)['items'];
    check_exchange(in_array($input['version'], array_column(array_column($options, 'version'), 'id'), true),
        'Published version missing from catalog');
    $bound = binding::bind($cm, $input['version'], null);
    result(['cm' => $cm->id, 'user' => $student->id, 'teacher' => $teacher->id, 'other' => $other->id,
        'binding' => $bound['id']]);
}

$cm = get_coursemodule_from_id('assign', $input['cm'], 0, false, MUST_EXIST);
$course = get_course($cm->course);
$assign = new assign(context_module::instance($cm->id), $cm, $course);
$uid = (int)$input['user'];
$teacher = get_complete_user_data('id', $input['teacher']);
$student = get_complete_user_data('id', $uid);
$filter = ['assignmentid' => $cm->instance, 'userid' => $uid];
$table = 'local_cratprobe_queue';
if ($input['phase'] === 'submit') {
    foreach ($input['images'] as $number => $hex) {
        $number += $input['offset'] ?? 0;
        manager::set_user($student);
        $draft = file_get_unused_draft_itemid();
        get_file_storage()->create_file_from_string([
            'contextid' => context_user::instance($uid)->id, 'component' => 'user',
            'filearea' => 'draft', 'itemid' => $draft, 'filepath' => '/', 'filename' => 'main.bin',
        ], hex2bin($hex));
        $notices = [];
        $assign->save_submission((object)['files_filemanager' => $draft], $notices);
        check_exchange($DB->count_records($table, $filter) === $number, 'Draft delivered');
        $assign->submit_for_grading((object)[], $notices);
        check_exchange($DB->count_records($table, $filter) === $number + 1, 'Missing submission');
        if (!$number) {
            manager::set_user($teacher);
            $assign->save_grade($uid, (object)['attemptnumber' => 0, 'grade' => '-1',
                'addattempt' => 1, 'sendstudentnotifications' => 0, 'applytoall' => 0]);
        }
    }
    result(['queued' => $DB->count_records($table, $filter + ['attemptuuid' => null])]);
}

if ($input['phase'] === 'rebind') {
    require_once $CFG->dirroot . '/mod/assign/lib.php';
    manager::set_user($teacher);
    $catalog = binding::catalog($cm)['items'];
    check_exchange(in_array($input['version'], array_column(array_column($catalog, 'version'), 'id'), true),
        'Check published by the teacher missing from the catalog');
    $second = binding::bind($cm, $input['version'], $input['binding']);
    // Adapt the test assignment before the second final submission.
    $module = $DB->get_record('assign', ['id' => $cm->instance], '*', MUST_EXIST);
    $module->grade = 5;
    $module->cmidnumber = $cm->idnumber;
    $DB->set_field('assign', 'grade', $module->grade, ['id' => $module->id]);
    check_exchange(assign_grade_item_update($module) === GRADE_UPDATE_OK, 'Grade item update failed');
    result(['second' => $second['id']]);
}

$rows = array_values($DB->get_records($table, $filter, 'attemptnumber'));
check_exchange(count($rows) === 2, 'Expected two separate attempts');
if ($input['phase'] === 'scales') {
    foreach ($rows as $i => $row) {
        $meta = json_decode($row->payload, true, 32, JSON_THROW_ON_ERROR)['metadata'];
        check_exchange($meta['binding_id'] === [$input['binding'], $input['second']][$i],
            'Wrong binding snapshot');
        check_exchange($meta['check_version_id'] === [$input['original'], $input['version']][$i],
            'Wrong check snapshot');
        check_exchange((float)$meta['scale']['maximum'] === [100.0, 5.0][$i], 'Wrong initial scale');
    }
    $first = json_decode($rows[0]->syncstate ?? '{}', true);
    $last = json_decode($rows[1]->syncstate ?? '{}', true);
    if (!isset($first['block']) || ($last['ack'] ?? null) !== 1) {
        result(['waiting' => true]);
    }
    check_exchange($first['block']['reason'] === 'scale_changed', 'Missing scale conflict');
    check_exchange((float)$assign->get_user_grade($uid, false, 0)->grade < 0, 'Grade written without consent');
    check_exchange((float)$assign->get_user_grade($uid, false, 1)->grade === 5.0, 'Second check failed');
    manager::set_user($student);
    $held = false;
    try {
        \local_cratprobe\student_report::read($cm, (int)$rows[0]->submissionid);
    } catch (\RuntimeException $error) {
        $held = $error->getMessage() === 'Grade not released';
    }
    check_exchange($held, 'Scale conflict exposed an unconfirmed grade');
    result(['attempt' => $rows[0]->attemptuuid]);
}
if ($input['phase'] === 'approve_scale') {
    manager::set_user($teacher);
    $id = (int)$rows[0]->submissionid;
    $item = binding::conflicts($cm)[$id] ?? null;
    check_exchange($item && $item['reason'] === 'scale_changed', 'Scale conflict no longer active');
    binding::approve($cm, $id, $item['id'], '4.25', 'rescale_auto');
    result(['approved' => $item['attempt']]);
}
if ($input['phase'] === 'rescaled') {
    synchronizer::sync((int)$rows[0]->submissionid);
    synchronizer::sync((int)$rows[0]->submissionid);
    $state = json_decode($DB->get_field($table, 'syncstate', ['id' => $rows[0]->id]), true);
    check_exchange(!isset($state['block']) && !isset($state['pending']), 'Scale conflict still active');
    check_exchange((float)$assign->get_user_grade($uid, false, 0)->grade === 4.25, 'Wrong converted grade');
    check_exchange((float)$assign->get_user_grade($uid, false, 1)->grade === 5.0, 'Wrong latest grade');
    $grades = grade_get_grades($course->id, 'mod', 'assign', $cm->instance, $uid);
    check_exchange((float)$grades->items[0]->grademax === 5.0, 'Incorrect maximum in gradebook');
    check_exchange((float)$grades->items[0]->grades[$uid]->grade === 5.0, 'Wrong final grade');
    foreach ($rows as $n => $row) {
        $grade = check_report_access($cm, $row, $student, $input['other'], $n ? 1 : 2, $n === 1);
        check_exchange((float)$grade['value'] === [4.25, 5.0][$n] &&
            (float)$grade['scale']['maximum'] === 5.0, 'Incorrect student grade after rescaling');
    }
    result(['ack' => $state['ack'] ?? null]);
}
if ($input['phase'] === 'refresh') {
    manager::set_user($teacher);
    binding::catalog($cm);
    result(['authorized' => true]);
}
if ($input['phase'] === 'approve') {
    manager::set_user($teacher);
    $id = (int)$rows[1]->submissionid;
    $item = binding::conflicts($cm)[$id] ?? null;
    check_exchange($item && $item['observed'] === '72', 'Missing manual conflict');
    binding::approve($cm, $id, $item['id'], '72');
    result(['approved' => $item['attempt']]);
}
if ($input['phase'] === 'recalculated') {
    synchronizer::sync((int)$rows[0]->submissionid);
    synchronizer::sync((int)$rows[0]->submissionid);
    $state = json_decode($DB->get_field($table, 'syncstate', ['id' => $rows[0]->id]), true);
    check_exchange(!isset($state['block']) && !isset($state['pending']), 'Unexpected conflict');
    check_exchange((float)$assign->get_user_grade($uid, false, 0)->grade === 75.0, 'Missing recalculation');
    check_exchange((float)$assign->get_user_grade($uid, false, 1)->grade === 72.0, 'Manual decision lost');
    $grades = grade_get_grades($course->id, 'mod', 'assign', $cm->instance, $uid);
    check_exchange((float)$grades->items[0]->grades[$uid]->grade === 72.0, 'Incorrect latest grade');
    result(['ack' => $state['ack'] ?? null]);
}
if ($input['phase'] === 'resolved') {
    synchronizer::sync((int)$rows[1]->submissionid);
    synchronizer::sync((int)$rows[1]->submissionid);
    $state = json_decode($DB->get_field($table, 'syncstate', ['id' => $rows[1]->id]), true);
    check_exchange(!isset($state['block']) && !isset($state['pending']), 'Conflict still blocked');
    check_exchange((float)$assign->get_user_grade($uid, false, 0)->grade === 100.0, 'First attempt changed');
    check_exchange((float)$assign->get_user_grade($uid, false, 1)->grade === 72.0, 'Incorrect resolution');
    $grades = grade_get_grades($course->id, 'mod', 'assign', $cm->instance, $uid);
    check_exchange((float)$grades->items[0]->grades[$uid]->grade === 72.0, 'Incorrect resolved gradebook');
    result(['ack' => $state['ack'] ?? null]);
}
if ($input['phase'] === 'conflict') {
    manager::set_user($teacher);
    $assign->save_grade($uid, (object)['attemptnumber' => 1, 'grade' => '72',
        'addattempt' => 0, 'sendstudentnotifications' => 0, 'applytoall' => 0]);
    synchronizer::sync((int)$rows[1]->submissionid);
    synchronizer::sync((int)$rows[1]->submissionid);
    $state = json_decode($DB->get_field($table, 'syncstate', ['id' => $rows[1]->id]), true);
    check_exchange(!empty($state['block']['id']), 'Conflict not confirmed');
    check_exchange((float)$assign->get_user_grade($uid, false, 1)->grade === 72.0, 'Manual edit overwritten');
    result(['manual' => 72]);
}
$states = [];
foreach ($rows as $n => $row) {
    $state = json_decode($row->syncstate ?? '{}', true, 32, JSON_THROW_ON_ERROR);
    $states[] = [$row->attemptuuid !== null, $state['status'] ?? null, $state['ack'] ?? null];
    if (($state['ack'] ?? 0) !== 1) {
        result(['waiting' => $states]);
    }
    if ($input['phase'] === 'verify') {
        synchronizer::sync((int)$row->submissionid);
        $meta = json_decode($row->payload, true, 32, JSON_THROW_ON_ERROR)['metadata'];
        check_exchange($meta['binding_id'] === $input['binding'], 'Binding changed');
        check_report_access($cm, $row, $student, $input['other'], 1, $n === 1 && !empty($input['policies']));
        check_exchange((float)$assign->get_user_grade($uid, false, $n)->grade === [100.0, 85.0][$n],
            'Incorrect grade for attempt ' . $n);
    }
}
$grades = grade_get_grades($course->id, 'mod', 'assign', $cm->instance, $uid);
check_exchange((float)$grades->items[0]->grades[$uid]->grade === 85.0, 'Earlier attempt replaced latest grade');
check_exchange($rows[0]->attemptuuid !== $rows[1]->attemptuuid, 'Attempts merged');
result(['grades' => [100, 85], 'attempts' => array_column($rows, 'attemptuuid')]);
