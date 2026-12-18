"""Run inside the worker image: native signed RPM staging and batched APT indexes."""

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, '/usr/local/bin')
import hosted_repository
import package_retention

spec = importlib.util.spec_from_file_location('worker', '/usr/local/bin/sync-repository.py')
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


def run(args, **kwargs):
    result = subprocess.run(list(map(str, args)), check=False, capture_output=True, **kwargs)
    if result.returncode:
        print(result.stdout.decode(errors='replace'), result.stderr.decode(errors='replace'), flush=True)
        result.check_returncode()
    return result.stdout.decode()


with tempfile.TemporaryDirectory(prefix='hardening-native-') as temporary:
    root = Path(temporary)
    gnupg = root/'gnupg';gnupg.mkdir(mode=0o700)
    env = {**os.environ, 'GNUPGHOME': str(gnupg)}
    run(['gpg','--batch','--passphrase','','--quick-generate-key','Native Fixture <fixture@example.invalid>','rsa2048','sign','1d'], env=env)
    fingerprint = next(line.split(':')[9] for line in run(['gpg','--with-colons','--list-keys'],env=env).splitlines() if line.startswith('fpr:'))
    public = run(['gpg','--armor','--export',fingerprint], env=env)
    upstream=root/'upstream';upstream.mkdir()
    build=root/'rpmbuild';build.mkdir()

    def rpm(name, signed):
        specfile=root/(name+'.spec')
        specfile.write_text(f'''Name: {name}
Version: 1
Release: 1
Summary: Disposable verification fixture
License: MIT
BuildArch: noarch
%description
Disposable test package; no installation scripts.
%install
mkdir -p %{{buildroot}}/usr/share/{name}
printf fixture > %{{buildroot}}/usr/share/{name}/fixture
%files
/usr/share/{name}/fixture
''')
        run(['rpmbuild','-bb','--define','_topdir '+str(build),'--define','_tmppath /tmp','--define','_dbpath '+str(root/'builddb'),specfile],env=env)
        package=next((build/'RPMS').rglob(name+'-*.rpm'))
        if signed:
            run(['rpmsign','--define','_gpg_name '+fingerprint,'--define','_gpg_path '+str(gnupg),'--define','__gpg /usr/bin/gpg','--addsign',package],env=env)
        result=upstream/package.name;result.write_bytes(package.read_bytes());return result

    def rpm_metadata():
        run(['createrepo_c',upstream])
        run(['gpg','--batch','--yes','--armor','--detach-sign','-o',upstream/'repodata/repomd.xml.asc',upstream/'repodata/repomd.xml'],env=env)

    signed=rpm('signed-fixture',True);rpm_metadata()
    target=root/'repository';target.mkdir()
    config={'type':'rpm','rpm':{'baseurl':upstream.as_uri(),'releasever':'1','signingKeys':public,'metadataGpgcheck':True}}
    worker.sync_rpm(config,target)
    assert (target/signed.name).read_bytes()==signed.read_bytes()
    assert (root/'.rpm-verified.json').is_file()
    second=rpm('second-fixture',True);rpm_metadata()
    actual=worker.run;checked=[]
    def tracking(args,**kwargs):
        if '--checksig' in map(str,args):checked.append(Path(str(list(args)[-1])).name)
        return actual(args,**kwargs)
    worker.run=tracking
    try:worker.sync_rpm(config,target)
    finally:worker.run=actual
    assert checked==[second.name],checked
    assert (target/second.name).read_bytes()==second.read_bytes()
    print('Incremental RPM sync verified only the new signed package and reused the published one',flush=True)
    published=(target/'repodata/repomd.xml').read_bytes()
    unsigned=rpm('unsigned-fixture',False);rpm_metadata()
    try:worker.sync_rpm(config,target)
    except (RuntimeError,subprocess.CalledProcessError):pass
    else:raise AssertionError('Unsigned package was accepted')
    assert not (target/unsigned.name).exists()
    assert (target/'repodata/repomd.xml').read_bytes()==published
    print('Native signed RPM and metadata verification passed; unsigned update left publication unchanged',flush=True)

    generation=root/'apt-generation';(generation/'pool').mkdir(parents=True)
    active=[]
    for name in ['batch-first','batch-second']:
        package=root/name;(package/'DEBIAN').mkdir(parents=True)
        (package/'DEBIAN/control').write_text(f'Package: {name}\nVersion: 1\nArchitecture: amd64\nMaintainer: Fixture <fixture@example.invalid>\nDescription: Disposable indexing fixture\n')
        destination=generation/'pool'/(name+'.deb')
        run(['dpkg-deb','--build',package,destination]);active.append(destination.relative_to(generation).as_posix())
    signing=root/'signing';signing.mkdir()
    actual=hosted_repository.command;calls=[]
    def tracked(args,**kwargs):
        if list(args)[:2]==['apt-ftparchive','packages']:calls.append(args)
        return actual(args,**kwargs)
    hosted_repository.command=tracked
    hosted_repository.apt_metadata({'apt':{'suites':['trixie'],'components':['main'],'architectures':['amd64']}},generation,active,env,fingerprint,signing)
    records=list(package_retention.paragraphs(generation/'dists/trixie/main/binary-amd64/Packages'))
    assert {record['Filename'] for record in records}==set(active)
    assert len(calls)==1
    print('Two real APT packages indexed in one process; filenames and signed Release verified',flush=True)
