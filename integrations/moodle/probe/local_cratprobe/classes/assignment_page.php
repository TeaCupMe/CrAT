<?php
namespace local_cratprobe;
defined('MOODLE_INTERNAL') || die();

final class assignment_page {
    public static function can_configure($context): bool {
        return has_capability('moodle/course:manageactivities', $context) &&
            has_capability('mod/assign:grade', $context);
    }

    public static function link($cm): ?array {
        global $CFG;
        if (!$cm || $cm->modname !== 'assign' || empty($CFG->cratprobeorigin) || empty($CFG->cratprobetoken)) {
            return null;
        }
        $context = \context_module::instance($cm->id);
        if (self::can_configure($context)) {
            return ['Настроить CrAT', new \moodle_url('/local/cratprobe/configure.php', ['id' => $cm->id])];
        }
        if (has_capability('mod/assign:submit', $context) && binding::current($cm->instance)) {
            return ['Проверка и отчёт CrAT', new \moodle_url('/local/cratprobe/report.php', ['id' => $cm->id])];
        }
        return null;
    }

    /** Works even when a theme hides the activity's secondary navigation. */
    public static function after_main(\core\hook\output\after_standard_main_region_html_generation $hook): void {
        global $PAGE;
        if ($PAGE->pagetype !== 'mod-assign-view' || !($link = self::link($PAGE->cm))) {
            return;
        }
        [$label, $url] = $link;
        $hook->add_html(\html_writer::div(\html_writer::link($url, $label,
            ['class' => 'btn btn-secondary']), 'my-3'));
    }
}
