# -*- coding: utf-8 -*-
"""Runtime capability probe. Never prints secret values."""
import os, sys, time, json, inspect, asyncio, subprocess, wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
def load_env():
    for line in (ROOT / '.env').read_text(encoding='utf-8', errors='ignore').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line: continue
        k, v = line.split('=', 1)
        if k.strip() not in os.environ: os.environ[k.strip()] = v.strip().strip('"\'')

load_env()
import requests
for name, url, env, model in [
    ('zhipu', 'https://open.bigmodel.cn/api/paas/v4/chat/completions', 'OPENAI_API_KEY', 'glm-5.3-flash'),
    ('deepseek', 'https://api.deepseek.com/chat/completions', 'DEEPSEEK_API_KEY', 'deepseek-v4-flash'),
]:
    key = os.environ.get(env, '')
    print('PROBE', name, 'key_len', len(key), 'model', model)
    t = time.time()
    try:
        s = requests.Session(); s.trust_env = False
        r = s.post(url, headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}, json={'model': model, 'messages': [{'role': 'user', 'content': '只回复：网络正常'}], 'max_tokens': 20, 'temperature': 0}, timeout=25)
        print('  status', r.status_code, 'elapsed', round(time.time()-t, 2), 'body', r.text[:300])
    except Exception as e:
        print('  ERROR', type(e).__name__, str(e)[:180])

print('sherpa signature:', inspect.signature(__import__('sherpa_onnx').OfflineRecognizer.from_sense_voice))
print('mic devices:')
import sounddevice as sd
for i, d in enumerate(sd.query_devices()):
    if d['max_input_channels'] > 0:
        ha = sd.query_hostapis(d['hostapi'])['name']
        if 'MME' in ha or 'WASAPI' in ha:
            print(' ', i, ha, d['name'], 'sr', d['default_samplerate'])
