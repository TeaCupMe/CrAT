<?php
// Only the disposable CLI environment created by run.py can run this probe.
if (PHP_SAPI !== 'cli' || !getenv('CRAT_MOODLE_DATA')) {
    exit(1);
}
define('CLI_SCRIPT', true);
require $argv[1] . '/config.php';
require_once $CFG->libdir . '/testing/generator/lib.php';
require_once $CFG->dirroot . '/mod/assign/locallib.php';
require_once $CFG->libdir . '/gradelib.php';

use local_cratprobe\delivery;
use local_cratprobe\observer;
use core\session\manager;

function ensure_probe(bool $ok, string $message): void {
    if (!$ok) {
        throw new RuntimeException($message);
    }
}

$examples = dirname(__DIR__, 3) . '/examples/contracts/moodle.json';
$fixture = json_decode(file_get_contents($examples), true, 512, JSON_THROW_ON_ERROR);
$python = getenv('CRAT_PROBE_PYTHON') ?: dirname(__DIR__, 3) .
    (PHP_OS_FAMILY === 'Windows' ? '/.venv/Scripts/python.exe' : '/.venv/bin/python');
$peer = proc_open([$python, __DIR__ . '/exchange.py'], [['pipe', 'r'], ['pipe', 'w'], STDERR], $pipes);
$exchange = static function(array $message) use ($pipes): array {
    fwrite($pipes[0], json_encode($message, JSON_THROW_ON_ERROR) . "\n");
    $reply = fgets($pipes[1]);
    ensure_probe($reply !== false, 'CrAT peer stopped');
    return json_decode($reply, true, 512, JSON_THROW_ON_ERROR);
};
manager::set_user(get_admin());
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
    'course' => $course->id, 'name' => 'CrAT M2', 'grade' => 100,
    'submissiondrafts' => 1, 'attemptreopenmethod' => 'manual', 'maxattempts' => 3,
    'assignsubmission_file_enabled' => 1, 'assignsubmission_file_maxfiles' => 1,
    'assignsubmission_file_maxsizebytes' => 1048576, 'assignsubmission_onlinetext_enabled' => 0,
    'assignfeedback_comments_enabled' => 0, 'sendstudentnotifications' => 0,
]);
$cm = get_coursemodule_from_instance('assign', $module->id, $course->id, false, MUST_EXIST);
$context = context_module::instance($cm->id);
$assign = new assign($context, $cm, $course);
$uid = (int)$student->id;
$gradebook = static function() use ($course, $module, $uid) {
    $g = grade_get_grades($course->id, 'mod', 'assign', $module->id, $uid);
    return $g->items[0]->grades[$uid]->grade ?? null;
};
$write = static function(int $number, string $score, int $open = 0) use ($assign, $uid, $teacher) {
    manager::set_user($teacher);
    $assign->save_grade($uid, (object)['attemptnumber' => $number, 'grade' => $score,
        'addattempt' => $open, 'sendstudentnotifications' => 0, 'applytoall' => 0]);
};
foreach ($fixture['submissions'] as $number => $input) {
    manager::set_user($student);
    observer::$binding = $input['metadata'];
    $binding = $exchange(['action' => 'bind', 'teacher_id' => (string)$teacher->id,
        'course_id' => (string)$course->id, 'assignment_id' => (string)$module->id,
        'check_version_id' => $input['metadata']['check_version_id']]);
    observer::$binding['binding_id'] = $binding['id'];
    observer::$binding['scale']['maximum'] = (string)$assign->get_instance()->grade;
    $draft = file_get_unused_draft_itemid();
    get_file_storage()->create_file_from_string([
        'contextid' => context_user::instance($uid)->id, 'component' => 'user',
        'filearea' => 'draft', 'itemid' => $draft, 'filepath' => '/', 'filename' => 'main.bin',
    ], hex2bin($input['firmware_hex']));
    $notices = [];
    $assign->save_submission((object)['files_filemanager' => $draft], $notices);
    ensure_probe(count(observer::$queue) === $number, 'Draft triggered submission');
    $assign->submit_for_grading((object)[], $notices);
    ensure_probe(count(observer::$queue) === $number + 1, 'Missing final submission');
    if (!$number) {
        $write(0, '-1', 1);
        $opened = $gradebook();
    }
}
$queue = array_values(observer::$queue);
$responses = [];
foreach ($queue as $n => $item) {
    $response = $exchange(['action' => 'submit'] + $item);
    ensure_probe($response === $exchange(['action' => 'submit'] + $item), 'Submission replay changed');
    $responses[] = $response;
}
ensure_probe($responses[0]['id'] !== $responses[1]['id'], 'Attempts merged');
$last = [];
$actions = [];
$messages = [];
foreach ([$fixture['attempts'][0], $fixture['attempts'][1], $fixture['corrected']] as $approval) {
    $n = $approval['address']['attempt_number'];
    $messages[] = $exchange(['action' => 'approve', 'id' => $responses[$n]['id'], 'grade' => $approval['grade']]);
}
foreach ([$messages[0], $messages[1], $messages[2], $messages[0], $messages[2]] as $attempt) {
    $n = $attempt['address']['attempt_number'];
    $meta = $queue[$n]['metadata'];
    ensure_probe($meta['attempt_number'] === $n, 'Wrong attempt number');
    ensure_probe($queue[$n]['firmware_hex'] === $fixture['submissions'][$n]['firmware_hex'], 'File changed');
    ensure_probe($attempt['id'] === $responses[$n]['id'] &&
        $attempt['check_version_id'] === $meta['check_version_id'], 'Wrong attempt or check version');
    $row = $assign->get_user_grade($uid, false, $n);
    $seen = (!$row || $row->grade < 0) ? null : (string)$row->grade;
    $action = delivery::decide($meta, $attempt, $last[$n] ?? null, $seen, $meta['scale']['maximum']);
    if ($action === 'apply') {
        $write($n, $attempt['grade']['value']);
        $stored = $assign->get_user_grade($uid, false, $n);
        ensure_probe((float)$stored->grade === (float)$attempt['grade']['value'], 'Grade not persisted');
        $last[$n] = $attempt['grade'];
    }
    if (in_array($action, ['apply', 'repeat'], true)) {
        $ack = $exchange(['action' => 'ack', 'id' => $attempt['id'], 'body' => [
            'schema_version' => '1.0', 'address' => $attempt['address'], 'grade' => $attempt['grade']]]);
        ensure_probe($ack['acknowledged_revision'] === $last[$n]['revision'], 'Lost revision');
    }
    $actions[] = [$action, $n, $gradebook()];
}
ensure_probe(array_column($actions, 0) === ['apply', 'apply', 'apply', 'stale', 'repeat'], 'Unsafe replay');
ensure_probe((float)$assign->get_user_grade($uid, false, 0)->grade === 90.0, 'Wrong first grade');
ensure_probe((float)$assign->get_user_grade($uid, false, 1)->grade === 95.0, 'Wrong second grade');
ensure_probe((float)$gradebook() === 95.0, 'Earlier attempt overwrote gradebook');
ensure_probe(!$assign->get_user_grade($other->id, false), 'Second student changed');
fclose($pipes[0]);
fclose($pipes[1]);
ensure_probe(proc_close($peer) === 0, 'CrAT peer failed');
echo 'CRAT_RESULT=' . json_encode(['release' => $CFG->release, 'cm' => $cm->id, 'queue' => $queue,
    'opened' => $opened, 'actions' => $actions, 'grades' => $last], JSON_THROW_ON_ERROR) . PHP_EOL;
