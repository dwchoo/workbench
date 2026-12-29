"""AR-03 web selection payload and visible runtime label (Node pure-module seam)."""
import subprocess
import unittest
from workbench.hub.web.pages.board import panel_markup


class RuntimeUiTests(unittest.TestCase):
    def test_browser_model_sends_selection_and_labels_runtime(self):
        subprocess.run(['node', '--input-type=module', '-e', '''
import assert from 'node:assert/strict';
import * as P from './src/workbench/hub/web/static/board-panel.js';
let sent;
const api = P.createApi({csrf:'token', fetch: async (url, init) => {
  sent = JSON.parse(init.body);
  return {ok:true, status:201, json:async()=>({ok:true})};
}});
await api.createAgent({engine:'pi',profile:'research'});
assert.deepEqual(sent,{engine:'pi',profile:'research'});
assert.equal(P.runtimeText({kind:'agent',name:'Research',engine:'pi',profile:'research'}),'Pi · research');
assert.equal(P.runtimeText({kind:'agent',name:'Legacy'}),'OMP');
assert.equal(P.runtimeText({kind:'shell',name:'shell-1'}),'');
'''], check=True)

    def test_agent_composition_has_engine_and_optional_profile_selects(self):
        markup = str(panel_markup())
        self.assertIn('id="board-agent-engine"', markup)
        self.assertIn('id="board-agent-profile"', markup)
        self.assertIn('value="pi"', markup)
        self.assertIn('value="omp"', markup)
