#!/usr/bin/env python3
"""Snapshot ollama residency (what's loaded) -> helm.residency_snapshots."""
import json, os, sys, urllib.request, psycopg2
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dsn import find_dsn  # HELM-413: shared with ingest.py
def pgurl():
    u=find_dsn()
    if u: return u
    raise SystemExit("no DSN: set POSTGRES_URL in env, or HELM_TELEMETRY_DSN_VAR's key (default HELM_TELEMETRY_DSN) in HELM_TELEMETRY_ENV_FILE")
d=json.load(urllib.request.urlopen("http://127.0.0.1:11434/api/ps",timeout=5))
ms=d.get("models",[])
db=psycopg2.connect(pgurl()); cur=db.cursor()
for m in ms:
    sz=m.get("size",0) or 0; vram=m.get("size_vram",0) or 0
    cur.execute("INSERT INTO helm.residency_snapshots (ts,model,size_mb,context,processor,keep_alive,raw) VALUES (now(),%s,%s,%s,%s,%s,%s::jsonb)",
      (m.get("name"), round(sz/1048576,1), m.get("context_length"),
       "GPU" if vram>=sz else ("PARTIAL" if vram>0 else "CPU"), str(m.get("expires_at","")), json.dumps(m)))
db.commit(); cur.close(); db.close()
print(f"snapshotted {len(ms)} models")
