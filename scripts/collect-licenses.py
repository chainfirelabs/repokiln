#!/usr/bin/env python3
"""Export license texts from release images and the installed frontend lockfile."""
import argparse
import base64
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
EXPORT = r'''
import base64, importlib.metadata, json, pathlib, subprocess
files = {}
for parent in ['/usr/share/doc', '/usr/share/common-licenses']:
 for p in pathlib.Path(parent).rglob('*'):
  if p.is_file() and (parent.endswith('common-licenses') or 'copyright' in p.name.lower()):
   files[str(p).lstrip('/')] = base64.b64encode(p.read_bytes()).decode()
packages = subprocess.check_output(['dpkg-query', '-W', '-f=${Package}\t${Version}\t${source:Package}\t${source:Version}\n'],text=True)
files['debian-packages.tsv'] = base64.b64encode(packages.encode()).decode()
try:
 for dist in importlib.metadata.distributions():
  for f in dist.files or []:
   if any(n in str(f).lower() for n in ['license','copying','notice','authors']):
    p = dist.locate_file(f)
    if p.is_file():
     key = 'python/'+dist.metadata['Name']+'/'+str(f).replace('../','_parent_/')
     files[key] = base64.b64encode(p.read_bytes()).decode()
except ImportError:
 pass
print(json.dumps(files))
'''

def export(image, destination, executable):
    payload = subprocess.check_output(['docker','run','--rm','--network=none','--entrypoint',executable,image,'-c',EXPORT])
    for name, content in json.loads(payload).items():
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(content))
    print('Exported', destination.relative_to(ROOT))

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', required=True)
    parser.add_argument('--webapp', required=True)
    args = parser.parse_args()
    export(args.worker, ROOT/'worker/licenses/dependencies', 'python3')
    export(args.webapp, ROOT/'webapp/licenses/dependencies', 'python')
    lock = json.loads((ROOT/'webapp/frontend/package-lock.json').read_text())
    pending = list(lock['packages']['']['dependencies'])
    seen = set()
    inventory = []
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        key = 'node_modules/'+name
        package = lock['packages'][key]
        source = ROOT/'webapp/frontend'/key
        target = ROOT/'webapp/licenses/frontend'/name
        target.mkdir(parents=True, exist_ok=True)
        found = False
        for p in source.iterdir():
            if p.is_file() and p.name.lower().startswith(('license','copying','notice')):
                (target/p.name).write_bytes(p.read_bytes())
                found = True
        if not found:
            raise RuntimeError('Missing license: '+name)
        inventory.append({'name':name,'version':package['version'],'license':package.get('license'),'integrity':package.get('integrity')})
        pending.extend(package.get('dependencies',{}))
    (ROOT/'webapp/licenses/frontend/packages.json').write_text(json.dumps(inventory,indent=2)+'\n')

if __name__ == '__main__':
    main()
