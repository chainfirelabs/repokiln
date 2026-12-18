import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'worker'))
import replication_transfer as transfer


class SnapshotClient:
    def __init__(self, snapshot): self.snapshot=snapshot; self.allowed=True; self.downloads=0
    def authorized(self, repository, generation): return self.allowed
    def get(self, url):
        self.downloads+=1
        parts=url.split('/')
        index=parts.index(self.snapshot.name)
        return io.BytesIO((self.snapshot / '/'.join(parts[index+1:])).read_bytes())


@unittest.skipUnless(shutil.which('gpg') and shutil.which('gpgv'), 'GnuPG required')
class TransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.base=Path(self.tmp.name)
        self.source=self.base/'primary';self.source.mkdir()
        self.dest=self.base/'replica';self.dest.mkdir()
        self.gpg=self.base/'gnupg';self.gpg.mkdir(mode=0o700)
        subprocess.run(['gpg','--homedir',str(self.gpg),'--batch','--passphrase','','--quick-generate-key','Replica Test <test@example.invalid>','ed25519','sign','1d'],check=True,capture_output=True)
        keys=subprocess.check_output(['gpg','--homedir',str(self.gpg),'--armor','--export'],stderr=subprocess.DEVNULL).decode()
        self.config={'type':'apt','mode':'mirror','apt':{'suites':['trixie'],'components':['main'],'architectures':['amd64'],'source':False,'signingKeys':keys}}
        self.write_repo(b'package-one')

    def tearDown(self):self.tmp.cleanup()

    def write_repo(self, data):
        root=self.source/'repository';root.mkdir(exist_ok=True)
        package=root/'pool/main/example.deb';package.parent.mkdir(parents=True,exist_ok=True);package.write_bytes(data)
        folder=root/'dists/trixie/main/binary-amd64';folder.mkdir(parents=True,exist_ok=True)
        index=(f'Package: example\nVersion: 1\nArchitecture: amd64\nFilename: pool/main/example.deb\nSize: {len(data)}\nSHA256: {hashlib.sha256(data).hexdigest()}\n\n').encode()
        (folder/'Packages').write_bytes(index)
        release=root/'dists/trixie/Release'
        release.write_text(f'Suite: trixie\nSHA256:\n {hashlib.sha256(index).hexdigest()} {len(index)} main/binary-amd64/Packages\n')
        subprocess.run(['gpg','--homedir',str(self.gpg),'--batch','--yes','--armor','--detach-sign','-o',str(release)+'.gpg',str(release)],check=True,capture_output=True)

    def test_signed_snapshot_incremental_activation_and_corrupt_download_preserves_previous(self):
        generation=str(uuid.uuid4());repo=str(uuid.uuid4())
        transfer.snapshot(self.source,generation,self.config)
        client=SnapshotClient(self.source/'.replication'/generation)
        transfer.receive(self.dest,generation,repo,self.config,client)
        self.assertEqual((self.dest/'repository/pool/main/example.deb').read_bytes(),b'package-one')
        # Snapshot bytes are independent of subsequent in-place upstream mutations.
        self.write_repo(b'package-two')
        self.assertEqual((client.snapshot/'files/pool/main/example.deb').read_bytes(),b'package-one')
        nextgen=str(uuid.uuid4());transfer.snapshot(self.source,nextgen,self.config)
        second=SnapshotClient(self.source/'.replication'/nextgen)
        (second.snapshot/'files/pool/main/example.deb').write_bytes(b'corrupt')
        with self.assertRaises(ValueError):transfer.receive(self.dest,nextgen,repo,self.config,second)
        self.assertEqual((self.dest/'repository').resolve().name,generation)
        # Unauthorized/revoked assignments cannot activate anything.
        second.allowed=False
        with self.assertRaises(ValueError):transfer.receive(self.dest,nextgen,repo,self.config,second)
        self.assertEqual((self.dest/'repository').resolve().name,generation)

    def test_incremental_snapshot_links_only_unchanged_immutable_copies(self):
        first, second, third = (str(uuid.uuid4()) for _ in range(3))
        transfer.snapshot(self.source, first, self.config)
        one = self.source/'.replication'/first/'files/pool/main/example.deb'
        live = self.source/'repository/pool/main/example.deb'
        self.assertNotEqual(one.stat().st_ino, live.stat().st_ino)
        transfer.snapshot(self.source, second, self.config)
        two = self.source/'.replication'/second/'files/pool/main/example.deb'
        self.assertEqual(one.stat().st_ino, two.stat().st_ino)
        two.write_bytes(b'corrupted immutable snapshot')
        transfer.snapshot(self.source, third, self.config)
        self.assertEqual((self.source/'.replication'/third/'files/pool/main/example.deb').read_bytes(), b'package-one')

    def test_untrusted_signature_and_path_escape_are_rejected(self):
        generation=str(uuid.uuid4());repo=str(uuid.uuid4())
        transfer.snapshot(self.source,generation,self.config)
        client=SnapshotClient(self.source/'.replication'/generation)
        path=client.snapshot/'manifest.json';manifest=json.loads(path.read_text())
        manifest['files'][0]['path']='../escape';path.write_text(json.dumps(manifest))
        with self.assertRaises(ValueError):transfer.receive(self.dest,generation,repo,self.config,client)
        self.assertFalse((self.base/'escape').exists())
        self.assertFalse((self.dest/'repository').exists())
        # Re-signing is never performed on a replica; invalid source trust must fail.
        self.config['apt']['signingKeys']='not a key'
        with self.assertRaises(Exception):transfer.snapshot(self.source,str(uuid.uuid4()),self.config)

    def test_filtered_mirror_replicates_and_replica_must_share_the_filter(self):
        root=self.source/'repository'
        index=root/'dists/trixie/main/binary-amd64/Packages'
        extra=b'Package: example-enterprise\nVersion: 1\nArchitecture: amd64\nFilename: pool/main/enterprise.deb\nSize: 3\nSHA256: ' + hashlib.sha256(b'big').hexdigest().encode() + b'\n\n'
        data=index.read_bytes()+extra;index.write_bytes(data)
        release=root/'dists/trixie/Release'
        release.write_text(f'Suite: trixie\nSHA256:\n {hashlib.sha256(data).hexdigest()} {len(data)} main/binary-amd64/Packages\n')
        subprocess.run(['gpg','--homedir',str(self.gpg),'--batch','--yes','--armor','--detach-sign','-o',str(release)+'.gpg',str(release)],check=True,capture_output=True)
        # Unfiltered, the unmirrored enterprise package counts as damage.
        with self.assertRaises(RuntimeError):transfer.snapshot(self.source,str(uuid.uuid4()),self.config)
        self.config['apt']['excludePackages']=['.*-enterprise']
        generation=str(uuid.uuid4());repo=str(uuid.uuid4())
        transfer.snapshot(self.source,generation,self.config)
        client=SnapshotClient(self.source/'.replication'/generation)
        unfiltered=json.loads(json.dumps(self.config));del unfiltered['apt']['excludePackages']
        with self.assertRaises(RuntimeError):transfer.receive(self.dest,generation,repo,unfiltered,client)
        transfer.receive(self.dest,generation,repo,self.config,client)
        self.assertEqual((self.dest/'repository/pool/main/example.deb').read_bytes(),b'package-one')
        self.assertFalse((self.dest/'repository/pool/main/enterprise.deb').exists())


class RPMSignatureStatusTests(unittest.TestCase):
    def test_unknown_key_text_cannot_pass_even_if_tool_reports_success(self):
        from unittest.mock import patch
        import validate_repository
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);(root/'repository').mkdir();(root/'repository/example.rpm').write_bytes(b'fixture')
            config={'type':'rpm','rpm':{'signingKeys':'test public key'}}
            for output,accepted in [(b'Header RSA Signature: NOKEY\n',False),(b'Header RSA Signature: NOT OK\n',False),(b'Header RSA Signature: OK\n',True)]:
                with patch.object(validate_repository,'check',return_value={'status':'references_checked'}),patch('subprocess.run',return_value=subprocess.CompletedProcess([],0,stdout=output)):
                    if accepted:transfer.verify(config,root)
                    else:
                        with self.assertRaises(ValueError):transfer.verify(config,root)
