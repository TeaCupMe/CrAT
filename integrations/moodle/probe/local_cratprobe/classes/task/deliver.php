<?php
namespace local_cratprobe\task;
defined('MOODLE_INTERNAL') || die();

use local_cratprobe\lms_client;
use local_cratprobe\outbox;
use local_cratprobe\synchronizer;

final class deliver extends \core\task\scheduled_task {
    public function get_name(): string {
        return get_string('deliver', 'local_cratprobe');
    }

    public function execute(): void {
        global $CFG;
        if (empty($CFG->cratprobeorigin) && empty($CFG->cratprobetoken)) {
            return;
        }
        $client = lms_client::configured();
        $counts = outbox::drain([$client, 'submit']);
        foreach (synchronizer::poll() as $action => $number) {
            $counts['sync_' . $action] = $number;
        }
        if ($counts) {
            mtrace('CrAT ' . json_encode($counts, JSON_THROW_ON_ERROR));
        }
    }
}
