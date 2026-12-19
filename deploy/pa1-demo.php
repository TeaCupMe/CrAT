<?php
// Local operator CLI for one dedicated PA1 demo. Never include this file under the web root.
use core\session\manager;
use local_cratprobe\binding;
use local_cratprobe\student_report;

if (PHP_SAPI !== 'cli') {
    exit(1);
}

const PA1_LAB = 'b225b74f-fa25-4c34-8b3d-55ba8e5f5c18';
const PA1_TITLE = 'CrAT · BlackPill PA1 · физический контроль BRR136';
const PA1_SHORT = 'crat-pa1-brr136';
const PA1_IMAGE = '469193978cdb9c75dac067731577f15ce8eda3737651ab69ddf1eaf188791d16';
const PA1_FILE = 'pa1-brr136-reference.bin';
const PA1_ROLES = ['teacher' => 'editingteacher', 'student' => 'student'];
const PA1_CONFIG = 'pa1demov1';

final class pa1_error extends RuntimeException {}

function pa1_check(bool $valid, string $reason = 'Demo configuration has changed'): void {
    if (!$valid) {
        throw new pa1_error($reason);
    }
}

function pa1_request(array $args, $stream): array {
    $phase = $args[1] ?? '';
    $version = $args[2] ?? '';
    pa1_check(count($args) === 3 && in_array($phase,
        ['prepare', 'bind', 'refresh', 'submit', 'status', 'student'], true) &&
        preg_match('/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/D', $version),
        'Expected prepare|bind|refresh|submit|status|student and check version UUID');
    $body = '';
    if ($phase === 'submit') {
        $body = stream_get_contents($stream, 973);
        pa1_check(is_string($body) && strlen($body) === 972 && hash('sha256', $body) === PA1_IMAGE,
            'Expected the exact PA1 reference firmware on stdin');
    } else if ($phase === 'bind') {
        $body = stream_get_contents($stream, 1025);
        pa1_check(is_string($body) && strlen($body) <= 1024, 'Invalid code');
        $body = trim($body);
        pa1_check(!preg_match('/[\s\x00]/', $body), 'Expected one code on stdin');
    }
    return [$phase, $version, $body];
}

function pa1_option(array $items, string $version): void {
    $matches = array_values(array_filter($items, static fn($item) => ($item['version']['id'] ?? null) === $version));
    pa1_check(count($matches) === 1 && ($matches[0]['laboratory_id'] ?? null) === PA1_LAB &&
        ($matches[0]['name'] ?? null) === PA1_TITLE && ($matches[0]['target'] ?? null) === 'stm32f411ceu6',
        'Expected the exact physical PA1 check in the teacher catalog');
}

function pa1_create(string $version): array {
    global $DB, $CFG;
    foreach (PA1_ROLES as $key => $role) {
        $name = PA1_SHORT . '-' . $key;
        pa1_check(!$DB->record_exists('user', ['username' => $name]) &&
            !$DB->record_exists('user', ['email' => $name . '@example.invalid']), 'Technical user already exists');
    }
    pa1_check(!$DB->record_exists('course', ['shortname' => PA1_SHORT]) &&
        !$DB->record_exists('course', ['idnumber' => PA1_SHORT]), 'Course name already exists');
    $category = (int)$CFG->defaultrequestcategory;
    pa1_check($category > 0 && $DB->record_exists('course_categories', ['id' => $category]), 'No default category');
    $course = create_course((object)[
        'category' => $category, 'shortname' => PA1_SHORT, 'idnumber' => PA1_SHORT,
        'fullname' => PA1_TITLE, 'visible' => 0, 'format' => 'topics', 'newsitems' => 0,
        'enablecompletion' => 0, 'startdate' => time(), 'enddate' => 0,
    ]);
    foreach (enrol_get_instances($course->id, true) as $instance) {
        if ($instance->enrol !== 'manual') {
            enrol_get_plugin($instance->enrol)->update_status($instance, ENROL_INSTANCE_DISABLED);
        }
    }
    $manual = enrol_get_plugin('manual');
    $instance = $DB->get_record('enrol', ['courseid' => $course->id, 'enrol' => 'manual'], '*', MUST_EXIST);
    pa1_check(!$instance->status && !$instance->customint1, 'Manual enrolment without welcome mail required');
    $ids = ['version' => $version, 'course' => (int)$course->id, 'category' => $category,
        'enrol' => (int)$instance->id];
    foreach (PA1_ROLES as $key => $role) {
        $name = PA1_SHORT . '-' . $key;
        $ids[$key] = \core\user::create_user((object)[
            'username' => $name, 'email' => $name . '@example.invalid', 'idnumber' => $name,
            'firstname' => 'PA1', 'lastname' => $key, 'auth' => 'nologin', 'mnethostid' => $CFG->mnet_localhost_id,
            'confirmed' => 1, 'password' => AUTH_PASSWORD_NOT_CACHED, 'maildisplay' => 0, 'emailstop' => 1, 'autosubscribe' => 0,
        ], false);
        $roleid = $DB->get_field('role', 'id', ['shortname' => $role, 'archetype' => $role], MUST_EXIST);
        $manual->enrol_user($instance, $ids[$key], $roleid, 0, 0, ENROL_USER_ACTIVE, false);
    }
    $module = create_module((object)[
        'modulename' => 'assign', 'course' => $course->id, 'section' => 0, 'visible' => 1,
        'name' => PA1_TITLE, 'introeditor' => ['text' => '', 'format' => FORMAT_HTML, 'itemid' => 0],
        'grade' => 100, 'submissiondrafts' => 1, 'requiresubmissionstatement' => 0,
        'attemptreopenmethod' => 'manual', 'maxattempts' => 1, 'teamsubmission' => 0,
        'requireallteammemberssubmit' => 0, 'blindmarking' => 0, 'markingworkflow' => 0, 'markingallocation' => 0,
        'duedate' => 0, 'cutoffdate' => 0, 'gradingduedate' => 0, 'allowsubmissionsfromdate' => 0,
        'assignsubmission_file_enabled' => 1, 'assignsubmission_file_maxfiles' => 1,
        'assignsubmission_file_maxsizebytes' => 65536, 'assignsubmission_file_filetypes' => '.bin',
        'assignsubmission_onlinetext_enabled' => 0, 'assignfeedback_comments_enabled' => 0,
        'sendnotifications' => 0, 'sendlatenotifications' => 0, 'sendstudentnotifications' => 0,
    ]);
    $ids['cm'] = (int)$module->coursemodule;
    $ids['assignment'] = (int)$module->instance;
    return $ids;
}

function pa1_validate(array $ids, string $version): array {
    global $DB;
    pa1_check($ids['version'] === $version, 'This site is pinned to a different PA1 check version');
    $course = get_course($ids['course']);
    pa1_check(!$course->visible && $course->idnumber === PA1_SHORT && $course->shortname === PA1_SHORT &&
        $course->fullname === PA1_TITLE && (int)$course->category === $ids['category']);
    $instances = enrol_get_instances($course->id, true);
    pa1_check(count($instances) === 1 && ($instances[$ids['enrol']]->enrol ?? null) === 'manual' &&
        $DB->count_records('user_enrolments', ['enrolid' => $ids['enrol']]) === 2);
    $context = context_course::instance($course->id);
    foreach (PA1_ROLES as $key => $role) {
        $user = get_complete_user_data('id', $ids[$key]);
        $name = PA1_SHORT . '-' . $key;
        pa1_check($user && !is_siteadmin($user) && $user->username === $name && $user->idnumber === $name &&
            $user->auth === 'nologin' && $user->email === $name . '@example.invalid' && $user->emailstop &&
            !$user->suspended && !$user->deleted && $user->confirmed && is_enrolled($context, $user, '', true));
        $roles = array_values(get_user_roles($context, $ids[$key], false));
        pa1_check(count($roles) === 1 && $roles[0]->shortname === $role &&
            $DB->count_records('user_enrolments', ['userid' => $user->id]) === 1 &&
            $DB->count_records('role_assignments', ['userid' => $user->id]) === 1);
    }
    $cm = get_coursemodule_from_id('assign', $ids['cm'], $course->id, false, MUST_EXIST);
    pa1_check((int)$cm->instance === $ids['assignment'] && $cm->visible && $cm->name === PA1_TITLE);
    $assign = new assign(context_module::instance($cm->id), $cm, $course);
    $a = $assign->get_instance();
    $plugin = $assign->get_submission_plugin_by_type('file');
    pa1_check((int)$a->grade === 100 && !$a->teamsubmission && $a->submissiondrafts && (int)$a->maxattempts === 1 &&
        !$a->sendnotifications && !$a->sendlatenotifications && !$a->sendstudentnotifications &&
        !$a->markingworkflow && !$a->blindmarking && !$a->requiresubmissionstatement &&
        !$a->duedate && !$a->cutoffdate && !$a->allowsubmissionsfromdate && $a->attemptreopenmethod === 'manual' &&
        $plugin->is_enabled() && (int)$plugin->get_config('maxfilesubmissions') === 1 &&
        (int)$plugin->get_config('maxsubmissionsizebytes') === 65536 && $plugin->get_config('filetypeslist') === '.bin' &&
        !$assign->get_submission_plugin_by_type('onlinetext')->is_enabled());
    return [$cm, $assign];
}

function pa1_snapshot(array $ids): ?string {
    $snapshot = binding::snapshot($ids['assignment'], $ids['course']);
    if (!$snapshot) {
        return null;
    }
    [$teacher, $meta] = $snapshot;
    pa1_check($teacher === $ids['teacher'] && $meta['check_version_id'] === $ids['version'] &&
        $meta['scale']['maximum'] === '100', 'Unexpected PA1 binding');
    return $meta['binding_id'];
}

function pa1_submit(array $ids, assign $assign, #[SensitiveParameter] string $body): void {
    $uid = $ids['student'];
    $submission = $assign->get_user_submission($uid, false);
    if (!$submission) {
        $draft = file_get_unused_draft_itemid();
        get_file_storage()->create_file_from_string([
            'contextid' => context_user::instance($uid)->id, 'component' => 'user',
            'filearea' => 'draft', 'itemid' => $draft, 'filepath' => '/', 'filename' => PA1_FILE,
        ], $body);
        $notices = [];
        pa1_check($assign->save_submission((object)['files_filemanager' => $draft], $notices),
            'Moodle refused the PA1 draft');
        $submission = $assign->get_user_submission($uid, false);
    }
    pa1_check($submission && (int)$submission->attemptnumber === 0 &&
        in_array($submission->status, ['submitted', 'draft'], true), 'Unexpected submission state');
    $files = array_values(get_file_storage()->get_area_files(context_module::instance($ids['cm'])->id,
        'assignsubmission_file', 'submission_files', $submission->id, 'id', false));
    pa1_check(count($files) === 1 && $files[0]->get_filename() === PA1_FILE &&
        $files[0]->get_filesize() == 972 && $files[0]->get_content() === $body, 'Unexpected submission file');
    if ($submission->status === 'draft') {
        $notices = [];
        pa1_check($assign->submit_for_grading((object)[], $notices), 'Moodle refused final submission');
    }
}

function pa1_run(string $phase, string $version, #[SensitiveParameter] string $body): array {
    global $DB;
    manager::set_user(get_admin());
    $saved = get_config('local_cratprobe', PA1_CONFIG);
    if ($saved === false) {
        pa1_check($phase === 'prepare', 'Run prepare first');
        $transaction = $DB->start_delegated_transaction();
        try {
            $ids = pa1_create($version);
            pa1_validate($ids, $version);
            pa1_check(set_config(PA1_CONFIG, json_encode($ids, JSON_THROW_ON_ERROR), 'local_cratprobe'),
                'Could not record demo ownership');
            $transaction->allow_commit();
        } catch (Throwable $e) {
            $transaction->rollback($e);
        }
    } else {
        $ids = json_decode($saved, true, 16, JSON_THROW_ON_ERROR);
    }
    [$cm, $assign] = pa1_validate($ids, $version);
    $binding = pa1_snapshot($ids);
    $pinned = get_config('local_cratprobe', PA1_CONFIG . 'binding');
    pa1_check($pinned === false || $pinned === $binding, 'The original binding is no longer active');
    if ($phase === 'bind' || $phase === 'refresh') {
        manager::set_user(get_complete_user_data('id', $ids['teacher']));
        if (!binding::linked()) {
            pa1_check(!$binding && $phase === 'bind' && $body !== '', 'Teacher code required on stdin');
            binding::link($cm, $body);
        }
        pa1_option(binding::catalog($cm)['items'], $version);
        if (!$binding) {
            pa1_check($phase === 'bind', 'Run bind first');
            binding::bind($cm, $version, null);
            $binding = pa1_snapshot($ids);
        }
    }
    if ($phase === 'prepare') {
        return $ids;
    }
    pa1_check((bool)$binding, 'Run bind first');
    if ($pinned === false) {
        pa1_check($phase === 'bind' &&
            set_config(PA1_CONFIG . 'binding', $binding, 'local_cratprobe'), 'Confirm the original binding with bind');
    }
    if (in_array($phase, ['submit', 'student'], true)) {
        manager::set_user(get_complete_user_data('id', $ids['student']));
        if ($phase === 'submit') {
            pa1_submit($ids, $assign, $body);
        }
    }
    pa1_check($DB->count_records('local_cratprobe_queue', ['assignmentid' => $ids['assignment']]) <= 1,
        'Unexpected submissions');
    $queue = $DB->get_record('local_cratprobe_queue', ['assignmentid' => $ids['assignment'],
        'userid' => $ids['student']], '*', IGNORE_MISSING);
    if ($phase === 'submit') {
        pa1_check((bool)$queue, 'The Moodle observer did not record the submission');
    }
    if ($queue) {
        $meta = json_decode($queue->payload, true, 32, JSON_THROW_ON_ERROR)['metadata'];
        pa1_check($meta['check_version_id'] === $version && $meta['binding_id'] === $binding &&
            (int)$queue->teacherid === $ids['teacher'] && $meta['firmware']['sha256'] === PA1_IMAGE &&
            $meta['attempt_number'] === 0, 'Submission does not match PA1 configuration');
    }
    if ($phase === 'student') {
        if (!$queue || !$queue->attemptuuid) {
            return ['status' => $queue ? 'AWAITING_DELIVERY' : 'NOT_SUBMITTED'];
        }
        try {
            $owned = student_report::read($cm, (int)$queue->submissionid);
        } catch (RuntimeException $error) {
            if ($error->getMessage() === 'Grade not released') {
                return ['status' => 'NOT_RELEASED'];
            }
            throw $error;
        }
        $result = ['status' => $owned['attempt']['status']];
        if ($result['status'] === 'COMPLETED' && $owned['report']) {
            $result['grade'] = $owned['attempt']['grade'];
            $result['report'] = array_intersect_key($owned['report'], array_flip(['mode', 'criteria', 'details', 'feedback']));
        }
        return $result;
    }
    return $ids + ['binding' => $binding, 'submission' => $queue->submissionid ?? null,
        'attempt' => $queue->attemptuuid ?? null, 'blocked' => isset($queue->blocked)];
}

if (realpath($_SERVER['SCRIPT_FILENAME'] ?? '') !== __FILE__) {
    return;
}

try {
    [$phase, $version, $body] = pa1_request($argv, STDIN);
    define('CLI_SCRIPT', true);
    define('CLI_MAINTENANCE', true);
    require '/var/www/html/config.php';
    $CFG->noemailever = true;
    $CFG->forced_plugin_settings['assign']['submissionreceipts'] = 0;
    $CFG->forced_plugin_settings['enrol_manual']['sendcoursewelcomemessage'] = 0;
    require_once $CFG->dirroot . '/course/lib.php';
    require_once $CFG->dirroot . '/mod/assign/locallib.php';
    require_once $CFG->libdir . '/gradelib.php';
    $factory = \core\lock\lock_config::get_lock_factory('local_cratprobe');
    $lock = $factory->get_lock('pa1_demo', 5);
    pa1_check((bool)$lock, 'Another demo command is running');
    try {
        $result = pa1_run($phase, $version, $body);
    } finally {
        $lock->release();
    }
    echo json_encode($result, JSON_THROW_ON_ERROR | JSON_UNESCAPED_UNICODE) . PHP_EOL;
} catch (Throwable $error) {
    $reason = $error instanceof pa1_error ? $error->getMessage() : get_class($error);
    fwrite(STDERR, "PA1 demo failed ($reason)" . PHP_EOL);
    exit(1);
}
