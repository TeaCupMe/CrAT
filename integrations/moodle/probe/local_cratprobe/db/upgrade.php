<?php
defined('MOODLE_INTERNAL') || die();

function xmldb_local_cratprobe_upgrade(int $oldversion): bool {
    global $DB;
    if ($oldversion < 2026122000) {
        $manager = $DB->get_manager();
        $schema = new xmldb_file(__DIR__ . '/install.xml');
        if (!$schema->loadXMLStructure()) {
            throw new RuntimeException('Cannot read CrAT schema');
        }
        $binding = $schema->getStructure()->getTable('local_cratprobe_binding');
        if (!$manager->table_exists($binding)) {
            $manager->create_table($binding);
        }
        $queue = $schema->getStructure()->getTable('local_cratprobe_queue');
        foreach (['teacherid', 'syncstate'] as $name) {
            $field = $queue->getField($name);
            if (!$manager->field_exists($queue, $field)) {
                $manager->add_field($queue, $field);
            }
        }
        upgrade_plugin_savepoint(true, 2026122000, 'local', 'cratprobe');
    }
    return true;
}
