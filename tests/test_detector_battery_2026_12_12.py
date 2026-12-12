import hashlib, json
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
BATTERY=ROOT/'reports/aee-validation/battery-2026-12-12'
def test_battery_manifest_hashes_and_lane():
    m=json.loads((BATTERY/'manifest.json').read_text())
    assert len(m['bundles'])==5
    for name,files in m['bundles'].items():
        for filename,digest in files.items():
            assert hashlib.sha256((BATTERY/name/filename).read_bytes()).hexdigest()==digest
        composed=json.loads((BATTERY/name/'composed.json').read_text())
        assert composed['metadata']['lane_states'][0]['lane_1']['outcome']=='pass'
        summary=json.loads((BATTERY/name/'summary.json').read_text())
        assert summary['engine_version']=='1.7.0' and summary['aee_exit']==1
