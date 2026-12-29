"""AR-03: public registry persistence of each Board agent's selected runtime."""
import unittest
from workbench.hub.board import registry
from test_board_registry import RegistryCase


class RuntimeRegistryTests(RegistryCase):
    def test_selected_runtime_survives_save_and_passive_load(self):
        entry = registry.AgentEntry('a-123456789abc', 'agent-1', 'board-agent', 1.0,
                                    engine='pi', profile='research-v2')
        registry.save(self.state, registry.Registry(agents=[entry]))
        path = registry.path_of(self.state)
        before = path.read_bytes()
        loaded = registry.load(self.state).agents[0]
        self.assertEqual((loaded.engine, loaded.profile), ('pi', 'research-v2'))
        self.assertEqual(path.read_bytes(), before)

    def test_legacy_load_is_omp_and_does_not_rewrite_bytes(self):
        self.write_raw(self.valid())
        before = self.path.read_bytes()
        loaded = registry.load(self.state).agents[0]
        self.assertEqual((loaded.engine, loaded.profile), ('omp', None))
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_runtime_is_refused_on_read(self):
        for engine, profile in [('other', None), ('pi', '../secret'), ('pi', ''), ('pi', 1)]:
            value = self.valid()
            value['agents'][0].update(engine=engine, profile=profile)
            self.write_raw(value)
            with self.subTest(engine=engine, profile=profile), self.assertRaises(registry.RegistryInvalid):
                registry.load(self.state)
