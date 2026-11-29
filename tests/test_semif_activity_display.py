"""HELM-181: run isolated log projections and real UI functions, no live import."""
import ast
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from test_helm_bypriority import _load_ns

ROOT = Path(__file__).resolve().parent.parent


def history_namespace(log_path):
    namespace = _load_ns(str(log_path))
    functions = {'_alpha2_cache_get', '_alpha2_cache_put', '_scan_route_events', '_recent_activity_body'}
    constants = {'_ALPHA2_CACHE_LOCK', '_ALPHA2_CACHE', '_ALPHA2_CACHE_TTL_S', '_ALPHA2_CACHE_MAX_KEYS',
                 '_RECENT_ACTIVITY_PAGE_SIZES', '_RECENT_ACTIVITY_SORTS'}
    tree = ast.parse((ROOT/'helm-proxy-v2.py').read_text())
    nodes = [node for node in tree.body if
             (isinstance(node, ast.FunctionDef) and node.name in functions) or
             (isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id in constants for target in node.targets))]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<isolated-history>', 'exec'), namespace)
    return namespace


def test_classify_visible_in_recent_and_history_with_raw_id_and_priority():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)/'route.jsonl'
        models = ['semif_qwen3_06b', 'semif_qwen35_4b']
        events = [{'event': 'classify', 'ts': datetime.now(timezone.utc).isoformat(),
                   'model': model, 'physical_model': '/pinned/'+model, 'priority': 2,
                   'agent_id': 'semif-conversion', 'status': 200, 'latency_ms': 42,
                   'task_id': model} for model in models]
        events.append({**events[0], 'event': 'rerank', 'model': 'unrelated-reranker'})
        path.write_text(''.join(json.dumps(event)+'\n' for event in events))
        namespace = history_namespace(path)
        recent = namespace['_requests_by_priority_body'](60)
        history = namespace['_recent_activity_body']()
        assert len(recent['recent']) == history['total'] == 2
        for rows in (recent['recent'], history['rows']):
            assert {row['model'] for row in rows} == set(models)
            assert all(row['priority'] == 'P2' and row['status'] == 200 for row in rows)
        assert recent['by_priority']['P2']['recent'] == 2
        # The shared scanner preserves the physical path in its source event;
        # public row contracts retain raw registry IDs rather than display aliases.
        scanned, _ = namespace['_scan_route_events'](60, max_bytes=100000)
        assert {row['physical_model'] for row in scanned} == {'/pinned/'+model for model in models}
        assert 'rerank' not in namespace['_LIVE_EVENT_TYPES']


def test_semif_ui_labels_keep_raw_ids_and_embedding_names():
    node = shutil.which('node')
    assert node, 'Node is required to execute the actual dashboard rendering regression'
    source = (ROOT/'status/manage.html').read_text()
    # Extract only pure formatting helpers, never execute the dashboard polling,
    # fetch handlers or browser initialization in this model-free test.
    start = source.index('function modelDisplayName(')
    end = source.index('function renderActivity()', start)
    functions = source[start:end]
    escape_start = source.index('function escapeHtml(')
    escape_end = source.index('\n}', escape_start)+2
    escaping = source[escape_start:escape_end]
    script = '''const assert = require('node:assert/strict');
const CLOUD = new Set();
const dispAgent = String, dispApp = String, sBadge = String, fmtMs = String;
''' + escaping + '\n' + functions + '''
for (const [raw, label] of [['semif_qwen3_06b','SemIF (0.6B)'],['semif_qwen35_4b','SemIF (4B)']]) {
  const row = {model: raw, priority: 'P2'};
  const html = raRowHtml(row);
  assert.ok(html.includes('title="'+raw+'"'));
  assert.ok(html.includes('>'+label+'</td>'));
  assert.equal(row.model, raw); // CSV operates on the unchanged row object.
}
for (const raw of ['qwen3-embedding-0.6b-q8-ctx8k:latest','semif_qwen3_06b_other','SEMIF_QWEN3_06B']) {
  assert.equal(modelDisplayName(raw), raw);
}
const escaped = raRowHtml({model:'<img title="x">'});
assert.ok(!escaped.includes('<img'));
assert.ok(escaped.includes('&lt;img'));
'''
    subprocess.run([node, '-e', script], check=True, capture_output=True, text=True)
