<?php
defined('MOODLE_INTERNAL') || die();

function local_cratprobe_extend_settings_navigation($settings, $context): void {
    global $PAGE;
    if ($context->contextlevel !== CONTEXT_MODULE) {
        return;
    }
    $node = $settings->find('modulesettings', \core\navigation\navigation_node::TYPE_SETTING);
    if (!$node) {
        return;
    }
    if ($link = \local_cratprobe\assignment_page::link($PAGE->cm)) {
        $node->add($link[0], $link[1], \core\navigation\navigation_node::TYPE_SETTING, null, 'local_cratprobe');
    }
}
